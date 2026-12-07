"""Compare retrieval strategies on a labeled, disposable fictional corpus."""

import argparse
import json
import re
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter

from dotenv import load_dotenv

from .embeddings import EmbeddingError, EmbeddingProfile, GeminiEmbedder, index_revision
from .ingestion import DocumentInput, Ingestion
from .knowledge import Knowledge
from .storage import CaseScope, SupportStore

SOURCES = {
    'shipping': ('Standard shipping', 'Standard shipping takes five business days.'),
    'tracking': ('Tracking', 'Shipment tracking is available from your order page.'),
    'warranty': ('Warranty', 'Warranty coverage applies to manufacturing defects for one year.'),
    'returns': ('Returns', 'Request a return for unopened items within thirty days.'),
    'support': ('Support', 'Message support from the Help form.'),
    'billing': ('Billing', 'Download a receipt from billing history.'),
}
QUESTIONS = (
    ('standard shipping', 'shipping'),
    ('manufacturing defects', 'warranty'),
    ('unopened items', 'returns'),
    ('billing history', 'billing'),
    ('monitor parcel', 'tracking'),
    ('send an item back', 'returns'),
    ('proof of purchase', 'billing'),
    ('talk to a representative', 'support'),
)


class FixtureEmbedder:
    """Use fixed concept vectors to test ranking offline without a learned model."""

    concepts = (
        {'standard', 'shipping', 'delivery', 'transit'}, {'shipment', 'tracking', 'monitor', 'parcel'},
        {'warranty', 'coverage', 'cover', 'defects', 'manufacturing'}, {'returns', 'return', 'unopened', 'back'},
        {'support', 'help', 'talk', 'representative'}, {'billing', 'receipt', 'purchase', 'proof'},
    )
    profile = EmbeddingProfile('fixture', 'labeled-concepts', len(concepts) + 1)

    def encode(self, texts: list[str], *, query: bool = False) -> list:
        """Map known fixture concepts to directions and use a separate unknown direction."""
        vectors = []
        for text in texts:
            words = set(re.findall(r'[a-z]+', text.lower()))
            features = [float(bool(words & concept)) for concept in self.concepts]
            vectors.append([*features, float(not any(features))])
        return vectors


class TimedEmbedder:
    """Time query calls while leaving document preparation outside latency measurements."""

    def __init__(self, provider):
        """Keep a compatible profile and per-query timing records."""
        self.provider = provider
        self.profile = provider.profile
        self.query_ms = []

    def encode(self, texts, *, query=False):
        """Collect the provider component of query latency."""
        start = perf_counter()
        result = self.provider.encode(texts, query=query)
        if query:
            self.query_ms.append((perf_counter() - start) * 1000)
        return result


def benchmark(store: SupportStore, provider, repeats: int) -> dict:
    """Index the fixture once and report relevance and wall time for each strategy."""
    store.initialize()
    with store.connect() as db:
        db.execute("INSERT INTO tenants VALUES ('evaluation')")
        user = db.execute("""INSERT INTO users (tenant_id,username,role,password_hash)
                             VALUES ('evaluation','evaluation','customer','unused')""").lastrowid
        db.execute("INSERT INTO customers VALUES ('evaluation',?)", (user,))
    ingest = Ingestion(store)
    corpus_start = perf_counter()
    for identity, (title, text) in SOURCES.items():
        version = ingest.stage('evaluation', f'{identity}.txt', text.encode(),
                               DocumentInput(document_id=identity, title=title, topic='faq', answerable=True))
        index_revision(store, 'evaluation', identity, version, provider)
        ingest.publish('evaluation', identity, version)
    index_ms = (perf_counter() - corpus_start) * 1000
    scope = CaseScope('evaluation', user)
    knowledge = Knowledge(store)
    comparison = {}
    for strategy in ('lexical', 'dense', 'hybrid'):
        measured = TimedEmbedder(provider)
        tops = []
        timings = []
        for repeat in range(repeats):
            for query, desired in QUESTIONS:
                start = perf_counter()
                result = knowledge.search(scope, query, strategy=strategy, embedder=measured)
                timings.append((perf_counter() - start) * 1000)
                if strategy != 'lexical' and result['retrieval']['method'] != strategy:
                    raise EmbeddingError(f"{strategy} evaluation fell back to lexical retrieval.")
                if repeat == 0:
                    found = [passage['document_id'] for passage in result['passages']]
                    tops.append({'query': query, 'expected': desired, 'retrieved': found})
        comparison[strategy] = {
            'hit_at_1': sum(item['expected'] in item['retrieved'][:1] for item in tops) / len(QUESTIONS),
            'recall_at_2': sum(item['expected'] in item['retrieved'] for item in tops) / len(QUESTIONS),
            'p50_ms': round(median(timings), 2),
            'p95_ms': round(quantiles(timings, n=100, method='inclusive')[94], 2),
            'provider_query_p50_ms': round(median(measured.query_ms), 2) if measured.query_ms else None,
            'queries': tops,
        }
    return {'provider': provider.profile.provider, 'model': provider.profile.model, 'dimensions': provider.profile.dimensions,
            'corpus_documents': len(SOURCES), 'timed_queries_per_strategy': len(QUESTIONS) * repeats,
            'index_ms': round(index_ms, 2), 'strategies': comparison}


def main():
    """Run the offline fixture by default and require an explicit choice for live Gemini."""
    load_dotenv(Path(__file__).resolve().parents[1] / '.env')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--provider', choices=['offline', 'gemini'], default='offline')
    parser.add_argument('--repeats', type=int, choices=range(1, 6), default=3)
    args = parser.parse_args()
    try:
        provider = GeminiEmbedder() if args.provider == 'gemini' else FixtureEmbedder()
        with TemporaryDirectory(prefix='support-retrieval-') as temp:
            result = benchmark(SupportStore(Path(temp) / 'evaluation.sqlite'), provider, args.repeats)
        print(json.dumps(result, indent=2))
    except (ValueError, OSError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
