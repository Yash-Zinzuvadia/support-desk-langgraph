"""Verify dense ranking, embedding reuse, and the Gemini adapter without a paid API call."""

from types import SimpleNamespace

import pytest

from support import knowledge, tools
from support.embeddings import EmbeddingError, EmbeddingProfile, GeminiEmbedder, index_revision
from support.ingestion import DocumentInput, Ingestion
from support.knowledge import Knowledge
from support.models import DemoBackend
from support.retrieval_eval import FixtureEmbedder, benchmark
from support.service import SupportService
from support.storage import CaseScope, SupportStore


def document(store, text, *, identity='coverage', tenant='north', customer=None):
    """Stage clean source text under an explicit tenant and optional audience."""
    meta = DocumentInput(document_id=identity, title='Warranty notes', topic='warranty',
                         answerable=True, customer_id=customer)
    return Ingestion(store).stage(tenant, f'{identity}.txt', text.encode(), meta)


def encode_and_publish(store, text, **scope):
    """Build fixture vectors for a ready document and publish its revision."""
    version = document(store, text, **scope)
    index_revision(store, scope.get('tenant', 'north'), scope.get('identity', 'coverage'), version, FixtureEmbedder())
    Ingestion(store).publish(scope.get('tenant', 'north'), scope.get('identity', 'coverage'), version)
    return version


def test_fixture_benchmark_computes_rank_relevance_and_latency(tmp_path):
    """Run identical labeled queries through all three implemented ranking strategies."""
    measured = benchmark(SupportStore(tmp_path / 'evaluation.db'), FixtureEmbedder(), 1)
    assert measured['provider'] == 'fixture'
    assert measured['strategies']['lexical']['hit_at_1'] == 0.5
    for mode in ('dense', 'hybrid'):
        assert measured['strategies'][mode]['hit_at_1'] == 1.0
        assert measured['strategies'][mode]['recall_at_2'] == 1.0
        assert measured['strategies'][mode]['p95_ms'] > 0


def test_embedding_reuses_unchanged_and_rebuilds_changed_passages(store):
    """Keep a normalized vector across revisions and rebuild only the modified paragraph."""
    ingest = Ingestion(store)
    provider = FixtureEmbedder()
    original = document(store, 'Warranty covers manufacturing defects.\n\nTalk to support.')
    first = index_revision(store, 'north', 'coverage', original, provider)
    assert first['generated'] == 2 and first['reused'] == 0
    identical = document(store, 'Warranty covers manufacturing defects.\n\nTalk to support.')
    assert identical == original
    generation = ingest.publish('north', 'coverage', original)
    edited = document(store, 'Warranty covers  manufacturing defects.\n\nSend a receipt.')
    second = index_revision(store, 'north', 'coverage', edited, provider)
    assert second['generated'] == second['reused'] == 1
    assert ingest.status('north')['generation'] == generation
    assert ingest.publish('north', 'coverage', edited) == generation + 1
    hit = index_revision(store, 'north', 'coverage', edited, provider)
    assert hit['generated'] == 0 and hit['reused'] == 2
    assert ingest.status('north')['generation'] == generation + 1


def test_scoped_dense_visibility_and_profile_isolation(store, actors):
    """Never load vectors from another tenant, prior version, or incompatible profile."""
    provider = FixtureEmbedder()
    encode_and_publish(store, 'Warranty covers manufacturing defects in North.')
    encode_and_publish(store, 'Warranty covers battery defects in South.', tenant='south')
    north = CaseScope('north', actors['alice'].user_id)
    south = CaseScope('south', actors['carol'].user_id)
    catalog = Knowledge(store)
    for scope, expected in [(north, 'North'), (south, 'South')]:
        found = catalog.search(scope, 'manufacturing cover', strategy='dense', embedder=provider)
        assert found['retrieval']['method'] == 'dense'
        assert expected in found['passages'][0]['text']
    refreshed = document(store, 'Talk to a representative through support.')
    index_revision(store, 'north', 'coverage', refreshed, provider)
    still_live = catalog.search(north, 'warranty', strategy='dense', embedder=provider)
    assert 'manufacturing defects' in still_live['passages'][0]['text']
    Ingestion(store).publish('north', 'coverage', refreshed)
    current = catalog.search(north, 'warranty', strategy='dense', embedder=provider)
    assert current['passages'] == []
    assert catalog.search(north, 'representative', strategy='dense', embedder=provider)['passages'][0]['version'] == refreshed
    provider.profile = EmbeddingProfile('fixture', 'unrelated-model', provider.profile.dimensions)
    mismatch = catalog.search(north, 'representative', strategy='dense', embedder=provider)
    assert mismatch['retrieval']['method'] == 'lexical' and mismatch['retrieval']['status'] == 'index_empty'
    assert all(passage['version'] == refreshed for passage in mismatch['passages'])
    Ingestion(store).withdraw('north', 'coverage')
    assert catalog.search(north, 'representative', strategy='hybrid', embedder=FixtureEmbedder())['passages'] == []


def test_private_sources_bypass_embedding_provider(store, actors):
    """Use lexical retrieval when a customer has restricted policies and reject their indexing."""
    provider = FixtureEmbedder()
    private = document(store, 'Warranty details for a specific customer.', customer=actors['bob'].user_id)
    with pytest.raises(EmbeddingError, match='public revision'):
        index_revision(store, 'north', 'coverage', private, provider)
    Ingestion(store).publish('north', 'coverage', private)

    class MustNotEmbed(FixtureEmbedder):
        """Detect any private query reaching the embedding provider."""

        def encode(self, texts, *, query=False):
            """Fail if provider code is reached at all."""
            pytest.fail('A private lookup called an embedding provider.')

    found = Knowledge(store).search(CaseScope('north', actors['bob'].user_id), 'specific customer',
                                    strategy='hybrid', embedder=MustNotEmbed())
    assert found['retrieval']['status'] == 'private_catalog' and not found['passages'][0]['public']
    alice = Knowledge(store).search(CaseScope('north', actors['alice'].user_id), 'specific customer',
                                    strategy='hybrid', embedder=provider)
    assert alice['passages'] == []


def test_corrupt_vectors_and_provider_outage_fall_back_safely(store, actors):
    """Reject incompatible bytes and preserve lexical answers during an embedding outage."""
    version = encode_and_publish(store, 'Warranty covers manufacturing defects.')
    provider = FixtureEmbedder()
    catalog = Knowledge(store)
    scope = CaseScope('north', actors['alice'].user_id)
    with store.connect() as db:
        db.execute("UPDATE knowledge_embeddings SET vector=x'0011'")
    invalid = catalog.search(scope, 'manufacturing defects', strategy='hybrid', embedder=provider)
    assert invalid['retrieval']['status'] == 'index_empty' and invalid['passages'][0]['document_id'] == 'coverage'
    fixed = index_revision(store, 'north', 'coverage', version, provider)
    assert fixed['generated'] == 1

    class OfflineProvider(FixtureEmbedder):
        """Simulate a retryable provider outage without network access."""

        def encode(self, texts, *, query=False):
            """Fail every request through the stable provider boundary."""
            raise EmbeddingError('Provider unavailable for test.')

    outage = catalog.search(scope, 'manufacturing defects', strategy='hybrid', embedder=OfflineProvider())
    assert outage['retrieval']['method'] == 'lexical' and outage['retrieval']['status'] == 'provider_unavailable'
    assert outage['passages'][0]['document_id'] == 'coverage'


def test_dense_limit_prevents_unbounded_scan(store, actors, monkeypatch):
    """Fall back before a provider call when the authorized corpus is too large."""
    encode_and_publish(store, 'Warranty covers manufacturing defects.')
    monkeypatch.setattr(knowledge, 'MAX_VECTOR_CANDIDATES', 1)
    found = Knowledge(store).search(CaseScope('north', actors['alice'].user_id), 'manufacturing defects',
                                    strategy='hybrid', embedder=FixtureEmbedder())
    assert found['retrieval']['status'] == 'candidate_limit' and found['retrieval']['method'] == 'lexical'


def test_late_embedding_job_cannot_reactivate_withdrawn_source(store):
    """Withdraw a staged document during provider work and reject its late index write."""
    version = document(store, 'Warranty covers manufacturing defects.')

    class WithdrawingProvider(FixtureEmbedder):
        """Change source state while the indexing transaction is released."""

        def encode(self, texts, *, query=False):
            """Withdraw before returning otherwise valid vectors."""
            Ingestion(store).withdraw('north', 'coverage')
            return super().encode(texts, query=query)

    with pytest.raises(EmbeddingError, match='changed'):
        index_revision(store, 'north', 'coverage', version, WithdrawingProvider())
    with store.connect() as db:
        assert db.execute('SELECT count(*) FROM knowledge_vector_links').fetchone()[0] == 0


def test_real_toolnode_selects_hybrid_only_for_live_noncurated_policy(store, actors, tmp_path, monkeypatch):
    """Observe the same search tool and case citation with a stubbed live embedding adapter."""
    encode_and_publish(store, 'Warranty coverage applies to manufacturing defects.')
    monkeypatch.setenv('SUPPORT_KB_RETRIEVAL', 'hybrid')
    monkeypatch.setattr(tools, 'GeminiEmbedder', lambda **_options: FixtureEmbedder())
    desk = SupportService(store, tmp_path / 'checkpoints.sqlite', lambda mode: DemoBackend())
    offline = desk.start(actors['alice'], 'Warranty cover?')
    assert offline['status'] == 'escalated'
    hybrid = desk.start(actors['alice'], 'Warranty cover?', 'gemini')
    assert hybrid['status'] == 'completed' and hybrid['citations'][0]['document_id'] == 'coverage'
    view = desk.inspect(actors['supervisor'], hybrid['thread_id'])
    assert view['evidence'][0]['result']['retrieval']['method'] == 'hybrid'
    curated = desk.start(actors['alice'], 'What is the warranty period?', 'gemini')
    scoped = desk.inspect(actors['supervisor'], curated['thread_id'])
    assert 'retrieval' not in scoped['evidence'][0]['result']


@pytest.mark.parametrize('model', ['gemini-embedding-001', 'gemini-embedding-2'])
def test_gemini_adapter_task_configuration_without_network(monkeypatch, model):
    """Verify exact input framing, task parameters, and requested dimensions at the SDK boundary."""
    monkeypatch.setenv('GEMINI_EMBEDDING_MODEL', model)
    monkeypatch.setenv('GEMINI_EMBEDDING_DIMENSIONS', '768')
    calls = []

    class Models:
        """Capture requests and provide one vector for every independent input."""

        def embed_content(self, **request):
            """Return SDK-like embeddings without making a real request."""
            calls.append(request)
            return SimpleNamespace(embeddings=[SimpleNamespace(values=[1.0] * 768) for _ in request['contents']])

    adapter = GeminiEmbedder(client=SimpleNamespace(models=Models()))
    assert len(adapter.encode(['Doc A', 'Doc B'])) == 2
    assert len(adapter.encode(['Search phrase'], query=True)) == 1
    docs, query = calls
    assert docs['config'].output_dimensionality == 768 and query['model'] == model
    if model.endswith('001'):
        assert docs['config'].task_type == 'RETRIEVAL_DOCUMENT' and query['config'].task_type == 'RETRIEVAL_QUERY'
    else:
        assert docs['config'].task_type is None and query['config'].task_type is None
        assert docs['contents'][0].parts[0].text == 'title: none | text: Doc A'
        assert query['contents'][0].parts[0].text == 'task: search result | query: Search phrase'


def test_generation_invalidates_cached_answer_after_vector_backfill(store, actors, tmp_path):
    """Publish a live index change and invalidate old answers at the catalog boundary."""
    desk = SupportService(store, tmp_path / 'checkpoints.sqlite')
    answer = desk.start(actors['alice'], 'How long does standard shipping take?')
    assert answer['status'] == 'completed'
    before = Ingestion(store).status('north')['generation']
    index_revision(store, 'north', 'shipping', answer['citations'][0]['version'], FixtureEmbedder())
    assert Ingestion(store).status('north')['generation'] == before + 1
    assert desk.inspect(actors['alice'], answer['thread_id'])['status'] == 'requires_restart'
