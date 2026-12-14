"""Test live evaluation metering and failure handling without paid calls."""

from types import SimpleNamespace

from support import analytics_eval
from support.embeddings import GeminiEmbedder


def test_embedding_metering_uses_response_and_model_tokenizer(monkeypatch):
    monkeypatch.setenv('GEMINI_EMBEDDING_MODEL', 'gemini-embedding-2')
    monkeypatch.setenv('SUPPORT_EMBED_INPUT_USD_PER_MILLION', '0.20')
    metered = []
    events = []

    class Models:
        def embed_content(self, *, model, contents, config):
            assert model == 'gemini-embedding-2'
            vectors = [SimpleNamespace(values=[1.0], statistics=None) for _ in contents]
            metadata = SimpleNamespace(prompt_token_count=20) if len(contents) == 1 else None
            return SimpleNamespace(embeddings=vectors, usage_metadata=metadata)

        def count_tokens(self, *, model, contents):
            metered.append(contents.parts[0].text)
            return SimpleNamespace(total_tokens=10)

    embedder = GeminiEmbedder(SimpleNamespace(models=Models()), events.append, meter_missing_tokens=True)
    embedder.encode(['Where can I return this?'], query=True)
    embedder.encode(['Policy one', 'Policy two'])
    assert metered == ['title: none | text: Policy one', 'title: none | text: Policy two']
    assert [event['operation'] for event in events] == ['embedding_query', 'embedding_index']
    assert [event['input_token_source'] for event in events] == ['response', 'count_tokens']
    assert analytics_eval.usage(events)['total_estimated_usd'] == 0.000008


def test_provider_failure_is_scored_and_unpriced(monkeypatch):
    class Unavailable:
        def embed_content(self, **kwargs):
            raise TimeoutError('Provider detail should stay private')

    def make_adapter(**kwargs):
        return GeminiEmbedder(SimpleNamespace(models=Unavailable()), **kwargs)

    def report(tenant, question, *, today, embedder):
        embedder.encode(['Return policy'], query=True)

    monkeypatch.setenv('GEMINI_EMBEDDING_MODEL', 'gemini-embedding-001')
    monkeypatch.setattr(analytics_eval, 'GeminiEmbedder', make_adapter)
    monkeypatch.setattr(analytics_eval, 'run_report', report)
    case, events = analytics_eval.evaluate_case(analytics_eval.SCENARIOS[0], 'gemini', 1)
    assert case['outcome'] == 'embedding_error'
    assert case['checks']['policy_citations'] is False
    assert case['provider_usage']['failed_calls'] == 1
    assert case['provider_usage']['total_estimated_usd'] is None
    assert 'Provider detail' not in repr(events)


def test_tokenizer_failure_keeps_embedding_usable_and_cost_unknown(monkeypatch):
    class Models:
        def embed_content(self, **kwargs):
            return SimpleNamespace(embeddings=[SimpleNamespace(values=[1.0], statistics=None)])

        def count_tokens(self, **kwargs):
            raise ValueError('Token counting unavailable')

    monkeypatch.setenv('GEMINI_EMBEDDING_MODEL', 'gemini-embedding-001')
    monkeypatch.setenv('SUPPORT_EMBED_INPUT_USD_PER_MILLION', '0.15')
    events = []
    embedder = GeminiEmbedder(SimpleNamespace(models=Models()), events.append, meter_missing_tokens=True)
    assert embedder.encode(['Return policy'], query=True) == [[1.0]]
    assert analytics_eval.usage(events)['total_estimated_usd'] is None
    assert analytics_eval.usage(events)['failed_calls'] == 0
