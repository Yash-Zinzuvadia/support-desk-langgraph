"""Rank bounded vector candidates and combine their ranks with lexical matches."""

import numpy as np

from .embeddings import Embedder, EmbeddingError, normalized_text, stored_vector, unit_vector

MAX_VECTOR_CANDIDATES = 2_000
MIN_COSINE = 0.50
NEAR_BEST = 0.08
RRF_OFFSET = 60


def rank_vectors(rows: list, query: str, embedder: Embedder) -> tuple[list, int]:
    """Compute cosine similarities over compatible embeddings already filtered by scope."""
    dimensions = embedder.profile.dimensions
    valid_rows = []
    vectors = []
    for row in rows:
        try:
            vectors.append(stored_vector(row['vector'], dimensions))
            valid_rows.append(row)
        except EmbeddingError:
            continue
    if not valid_rows:
        return [], 0
    values = embedder.encode([normalized_text(query)], query=True)
    if len(values) != 1:
        raise EmbeddingError('The query embedding batch is incomplete.')
    query_vector = unit_vector(values[0], dimensions)
    scores = np.clip(np.stack(vectors) @ query_vector, -1, 1)
    threshold = max(MIN_COSINE, float(scores.max()) - NEAR_BEST)
    ranked = [(row, round(float(score), 6)) for row, score in zip(valid_rows, scores) if score >= threshold]
    return sorted(ranked, key=lambda item: (-item[1], item[0]['id'])), len(valid_rows)


def fuse_ranks(lexical: list, dense: list) -> list:
    """Apply reciprocal rank fusion so scores from unlike rankers stay comparable."""
    scores = {}
    rows = {}
    for results in (lexical, dense):
        for rank, (row, _) in enumerate(results, 1):
            identifier = row['id']
            rows[identifier] = row
            scores[identifier] = scores.get(identifier, 0) + 1 / (RRF_OFFSET + rank)
    ranked = sorted(scores, key=lambda identifier: (-scores[identifier], identifier))
    return [(rows[identifier], round(scores[identifier], 8)) for identifier in ranked]
