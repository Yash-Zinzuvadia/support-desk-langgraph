"""Build provider-compatible vectors and reuse them safely across document revisions."""

import hashlib
import json
import os
import unicodedata
from dataclasses import dataclass
from typing import Protocol

import numpy as np

from .ingestion import advance_generation, contains_credentials
from .provider_usage import embedding_counts, observe_call, token_count
from .storage import SupportStore

PROCESSING = 'unicode-nfkc-whitespace-v1'
BATCH_SIZE = 8
EMBEDDING_MODELS = {'gemini-embedding-001', 'gemini-embedding-2'}
MAX_DIMENSIONS = 3072


class EmbeddingError(ValueError):
    """Report a safe provider or vector compatibility failure."""


@dataclass(frozen=True)
class EmbeddingProfile:
    """Name the exact space and preprocessing used for a stored vector."""

    provider: str
    model: str
    dimensions: int
    processing: str = PROCESSING

    @property
    def key(self) -> str:
        """Encode the full compatibility identity in index and cache keys."""
        return json.dumps([self.provider, self.model, self.dimensions, self.processing], separators=(',', ':'))


class Embedder(Protocol):
    """Describe a provider that embeds short document texts and search queries."""

    profile: EmbeddingProfile

    def encode(self, texts: list[str], *, query: bool = False) -> list:
        """Produce one vector per input using the configured retrieval task."""


def normalized_text(text: str) -> str:
    """Normalize Unicode and whitespace while preserving meaning and letter case."""
    return ' '.join(unicodedata.normalize('NFKC', text).split())


def unit_vector(values, dimensions: int) -> np.ndarray:
    """Check vector length and finiteness, then normalize for cosine similarity."""
    try:
        vector = np.asarray(values, dtype='<f4')
    except (TypeError, ValueError, OverflowError):
        raise EmbeddingError('Embedding values are invalid.') from None
    if not 1 <= dimensions <= MAX_DIMENSIONS or vector.shape != (dimensions,) or not np.isfinite(vector).all():
        raise EmbeddingError('Embedding dimensions or values are incompatible.')
    norm = np.linalg.norm(vector.astype('float64'))
    if not norm:
        raise EmbeddingError('The embedding has no usable magnitude.')
    return (vector / norm).astype('<f4')


def stored_vector(blob, dimensions: int) -> np.ndarray:
    """Decode only a correctly sized, finite little-endian float32 vector."""
    if not isinstance(blob, bytes) or len(blob) != dimensions * 4:
        raise EmbeddingError('The stored embedding is incompatible.')
    return unit_vector(np.frombuffer(blob, dtype='<f4'), dimensions)


def ready_source(db, revision: tuple):
    """Resolve the latest available public revision within the current transaction."""
    return db.execute(
        """SELECT version,status FROM knowledge_documents WHERE tenant_id=? AND document_id=?
           AND customer_id IS NULL AND answerable=1 AND status IN ('staged','published')
           AND version=? AND version=(SELECT max(version) FROM knowledge_documents
               WHERE tenant_id=? AND document_id=?)""", (*revision, *revision[:2]),
    ).fetchone()


def save_vectors(db, tenant: str, profile: EmbeddingProfile, generated: dict) -> bool:
    """Prefer a compatible concurrent write and report repairs to shared vectors."""
    repaired = False
    for digest, vector in generated.items():
        key = (tenant, digest, profile.key)
        saved = db.execute("""SELECT model,dimensions,processing,vector FROM knowledge_embeddings
                              WHERE (tenant_id,content_hash,profile)=(?,?,?)""", key).fetchone()
        if saved:
            try:
                if tuple(saved)[:3] == (profile.model, profile.dimensions, profile.processing):
                    stored_vector(saved['vector'], profile.dimensions)
                    continue
            except EmbeddingError:
                pass
            repaired = True
        db.execute(
            """INSERT INTO knowledge_embeddings VALUES (?,?,?,?,?,?,?) ON CONFLICT(tenant_id,content_hash,profile)
               DO UPDATE SET vector=excluded.vector,model=excluded.model,dimensions=excluded.dimensions,processing=excluded.processing""",
            (*key, profile.model, profile.dimensions, profile.processing, vector),
        )
    return repaired


class GeminiEmbedder:
    """Call Gemini's embeddings API with explicit task, output size, and timeout."""

    def __init__(self, client=None, observer=None, *, meter_missing_tokens=False):
        """Use local configuration and create the network client only when needed."""
        model = os.getenv('GEMINI_EMBEDDING_MODEL', 'gemini-embedding-001')
        if model not in EMBEDDING_MODELS:
            raise EmbeddingError('Choose gemini-embedding-001 or gemini-embedding-2.')
        try:
            dimensions = int(os.getenv('GEMINI_EMBEDDING_DIMENSIONS', '768'))
        except ValueError:
            dimensions = 0
        if dimensions not in {768, 1536, 3072}:
            raise EmbeddingError('Choose 768, 1536, or 3072 embedding dimensions.')
        self.profile = EmbeddingProfile('gemini', model, dimensions)
        self.client = client
        self.observer = observer
        self.meter_missing_tokens = meter_missing_tokens

    def count_input(self, client, contents):
        """Ask the embedding model's tokenizer when usage is absent from the response."""
        total = 0
        try:
            for content in contents:
                result = client.models.count_tokens(model=self.profile.model, contents=content)
                count = token_count(result.total_tokens)
                if count is None:
                    return None
                total += count
        except Exception:
            # A metering failure leaves cost unknown and keeps the embedding result usable.
            return None
        return total

    def encode(self, texts: list[str], *, query: bool = False) -> list:
        """Generate a bounded batch using the provider's model-specific retrieval task."""
        from google import genai
        from google.genai import types

        if not 1 <= len(texts) <= BATCH_SIZE or any(contains_credentials(text) for text in texts):
            raise EmbeddingError('The embedding input exceeds batch limits or contains credentials.')
        key = os.getenv('GEMINI_API_KEY')
        if self.client is None and not key:
            raise EmbeddingError('Set GEMINI_API_KEY to generate live embeddings.')
        config = types.EmbedContentConfig(output_dimensionality=self.profile.dimensions)
        if self.profile.model == 'gemini-embedding-001':
            config.task_type = 'RETRIEVAL_QUERY' if query else 'RETRIEVAL_DOCUMENT'
        else:
            prefix = 'task: search result | query: ' if query else 'title: none | text: '
            texts = [prefix + text for text in texts]
        contents = [types.Content(parts=[types.Part.from_text(text=text)]) for text in texts]
        client = self.client or genai.Client(
            api_key=key, vertexai=False,
            http_options=types.HttpOptions(timeout=6_000, retry_options=types.HttpRetryOptions(attempts=1)),
        )
        try:
            result = observe_call(
                self.observer, 'embedding_query' if query else 'embedding_index', self.profile.model,
                lambda: client.models.embed_content(model=self.profile.model, contents=contents, config=config),
                embedding_counts,
                count_missing_input=(lambda: self.count_input(client, contents)) if self.meter_missing_tokens else None,
            )
            vectors = [item.values for item in (result.embeddings or [])]
            if len(vectors) != len(texts):
                raise EmbeddingError('Gemini returned an incomplete embedding batch.')
            return vectors
        except EmbeddingError:
            raise
        except Exception:
            raise EmbeddingError('Gemini embeddings are temporarily unavailable.') from None
        finally:
            if self.client is None:
                client.close()


def index_revision(store: SupportStore, tenant: str, document: str, version: int, embedder: Embedder) -> dict:
    """Link compatible vectors to complete public chunks without holding a lock across API calls."""
    revision = (tenant, document, version)
    profile = embedder.profile
    with store.connect() as db:
        db.execute('BEGIN')
        if ready_source(db, revision) is None:
            raise EmbeddingError('Embed only the latest staged or published public revision approved for answers.')
        chunks = db.execute("""SELECT id,body FROM knowledge_chunks
                               WHERE (tenant_id,document_id,version)=(?,?,?) AND complete=1 ORDER BY id""",
                            revision).fetchall()
        if not chunks:
            raise EmbeddingError('There are no complete passages to embed.')
        inputs = {}
        links = []
        for chunk in chunks:
            text = normalized_text(chunk['body'])
            if contains_credentials(text):
                raise EmbeddingError('Remove credentials from the source before embedding.')
            digest = hashlib.sha256(text.encode()).hexdigest()
            inputs[digest] = text
            links.append((chunk['id'], tenant, digest, profile.key))
        reusable = {}
        for digest in inputs:
            saved = db.execute("""SELECT vector FROM knowledge_embeddings WHERE tenant_id=? AND content_hash=?
                                  AND profile=? AND model=? AND dimensions=? AND processing=?""",
                               (tenant, digest, profile.key, profile.model, profile.dimensions, profile.processing)).fetchone()
            if saved:
                try:
                    stored_vector(saved['vector'], profile.dimensions)
                    reusable[digest] = saved['vector']
                except EmbeddingError:
                    continue
    missing = list(inputs.keys() - reusable.keys())
    missing.sort()
    generated = {}
    for offset in range(0, len(missing), BATCH_SIZE):
        batch = missing[offset:offset + BATCH_SIZE]
        values = embedder.encode([inputs[digest] for digest in batch])
        if len(values) != len(batch):
            raise EmbeddingError('Embedding provider returned an incomplete batch.')
        generated.update((digest, unit_vector(vector, profile.dimensions).tobytes())
                         for digest, vector in zip(batch, values))
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current = ready_source(db, revision)
        if not current:
            raise EmbeddingError('The document changed while embeddings were being built.')
        repaired = save_vectors(db, tenant, profile, generated)
        changed = db.executemany('INSERT INTO knowledge_vector_links VALUES (?,?,?,?) ON CONFLICT DO NOTHING', links).rowcount
        if repaired or (current['status'] == 'published' and changed):
            advance_generation(db, tenant, document, version)
    return {'chunks': len(chunks), 'generated': len(generated), 'reused': len(reusable),
            'model': profile.model, 'dimensions': profile.dimensions, 'processing': profile.processing}
