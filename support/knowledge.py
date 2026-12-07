"""Retrieve current scoped passages and release reviewed answers transactionally."""

import hashlib
import json
import os
import re
import time

from .knowledge_answers import FAQ_QUERIES, faq_query, render_policy_answer
from .embeddings import Embedder, EmbeddingError
from .retrieval_rank import MAX_VECTOR_CANDIDATES, fuse_ranks, rank_vectors
from .storage import CaseScope, SupportStore

RETRIEVAL_VERSION = 'fts5-blocks-v2'
ANSWER_VERSION = 'complete-quote-v1'
CACHE_SECONDS = 15 * 60
MAX_PASSAGES = 2

# An applicable revision never falls back to an older version after replacement,
# even when the replacement expires or has a narrower audience.
VISIBLE = """
    d.tenant_id=? AND d.status='published'
    AND (d.customer_id IS NULL OR d.customer_id=?)
    AND d.effective_from<=? AND (d.effective_until IS NULL OR d.effective_until>?)
    AND NOT EXISTS (
        SELECT 1 FROM knowledge_documents later
        WHERE later.tenant_id=d.tenant_id AND later.document_id=d.document_id
          AND later.status='published' AND later.version>d.version AND later.effective_from<=?
    )
"""
CHUNKS = """
    knowledge_chunks c JOIN knowledge_documents d
    ON (c.tenant_id,c.document_id,c.version)=(d.tenant_id,d.document_id,d.version)
    LEFT JOIN knowledge_chunk_details x ON x.chunk_id=c.id
"""
PASSAGE = """c.id,c.location,c.body,c.complete,d.document_id,d.version,d.title,d.topic,d.url,
             d.customer_id,d.answerable,d.rule_version,x.kind,x.confidence"""


def at_scope(scope: CaseScope, now: int) -> tuple:
    """Bind visibility parameters from server-owned case scope and current time."""
    return scope.tenant_id, scope.customer_id, now, now, now


def active_customer(db, scope: CaseScope) -> bool:
    """Recheck that the case customer still has an account in this tenant."""
    return db.execute("""SELECT 1 FROM users WHERE tenant_id=? AND id=? AND role='customer'""",
                      (scope.tenant_id, scope.customer_id)).fetchone() is not None


def catalog_window(db, tenant: str, now: int) -> tuple[int, int | None]:
    """Return current generation and earliest scheduled start or end in the tenant."""
    row = db.execute('SELECT generation FROM knowledge_catalog WHERE tenant_id=?', (tenant,)).fetchone()
    boundary = db.execute(
        """SELECT min(boundary) FROM (
                SELECT effective_from AS boundary FROM knowledge_documents WHERE tenant_id=? AND status='published'
                UNION ALL
                SELECT effective_until FROM knowledge_documents WHERE tenant_id=? AND status='published'
            ) WHERE boundary>?""", (tenant, tenant, now),
    ).fetchone()[0]
    return (row['generation'] if row else 0), boundary


def passage_view(row) -> dict:
    """Project citation data and text without exposing identities or file paths."""
    passage = {'citation': f"KB-{row['id']}", 'document_id': row['document_id'],
               'version': row['version'], 'title': row['title'], 'topic': row['topic'], 'location': row['location'],
               'url': row['url'], 'text': row['body'], 'public': row['customer_id'] is None,
               'rule_version': row['rule_version'], 'answerable': bool(row['complete'] and row['answerable'])}
    if row['kind']:
        passage['kind'] = row['kind']
        if row['confidence'] is not None:
            passage['confidence'] = row['confidence']
    return passage


def citation_view(passage: dict) -> dict:
    """Expose location and extraction method without copying the underlying passage."""
    keys = ('citation', 'document_id', 'version', 'title', 'location', 'url', 'kind', 'confidence')
    return {key: passage[key] for key in keys if key in passage}


def current_passage(db, scope: CaseScope, citation: str, now: int) -> dict | None:
    """Reopen a citation only if its exact revision is currently in scope."""
    if not re.fullmatch(r'KB-[1-9][0-9]{0,17}', citation):
        return None
    row = db.execute(f'SELECT {PASSAGE} FROM {CHUNKS} WHERE {VISIBLE} AND c.id=?',
                     (*at_scope(scope, now), int(citation[3:]))).fetchone()
    return passage_view(row) if row else None


def has_private_policy(db, scope: CaseScope, now: int) -> bool:
    """Bypass shared cache if this customer has any applicable restricted policy."""
    return db.execute(f'SELECT 1 FROM knowledge_documents d WHERE {VISIBLE} AND d.customer_id IS NOT NULL LIMIT 1',
                      at_scope(scope, now)).fetchone() is not None


def current_result(db, scope: CaseScope, result: dict, now: int) -> bool:
    """Ensure that a search snapshot and every passage in it remain valid."""
    generation, _ = catalog_window(db, scope.tenant_id, now)
    boundary = result['valid_until']
    return (active_customer(db, scope) and result['generation'] == generation
            and (boundary is None or now < boundary)
            and all(current_passage(db, scope, passage['citation'], now)
                    == {key: value for key, value in passage.items() if key != 'score'}
                    for passage in result['passages']))


def return_document_matches(passage: dict, rules: dict, rule_version: str) -> bool:
    """Keep the authoritative return paragraph aligned with the executable rule."""
    rule_text = (f"Delivered, unopened items within {rules['return_window_days']} days qualify to request a return. "
                 'Human approval required.')
    return (passage['document_id'] == 'returns' and passage['topic'] == 'returns'
            and passage['public'] and passage['answerable']
            and rules['requires_unopened'] is True and rules['requires_delivered'] is True
            and passage['rule_version'] == rule_version and passage['text'] == rules['rule'] == rule_text)


def current_return_reference(db, scope: CaseScope, passage: dict, rules: dict, rule_version: str) -> bool:
    """Check the exact reviewed returns citation inside the commerce transaction."""
    current = current_passage(db, scope, passage['citation'], int(time.time()))
    return (active_customer(db, scope) and current is not None
            and current == {key: value for key, value in passage.items() if key != 'score'}
            and return_document_matches(current, rules, rule_version))


def answer_config(mode: str, prompt_version: str) -> str:
    """Scope reuse to the model mode, provider model, instructions, and retrieval strategy."""
    model = os.getenv('GEMINI_MODEL') if mode == 'gemini' else 'offline'
    return hashlib.sha256(json.dumps(
        [mode, model, prompt_version, ANSWER_VERSION, RETRIEVAL_VERSION, 'tenant-public', 'en', 'current'],
    ).encode()).hexdigest()


def lexical_rows(db, scope: CaseScope, match: str, now: int, returns: bool, limit: int) -> list:
    """Run FTS5 with local match counts so other audiences cannot influence ranking."""
    if not match:
        return []
    rows = db.execute(
        f"""WITH body_matches AS MATERIALIZED (
              SELECT rowid FROM knowledge_fts WHERE knowledge_fts MATCH ?
           ), matches AS (
              SELECT {PASSAGE}, highlight(knowledge_fts,0,char(1),char(2)) AS hit_title,
                     highlight(knowledge_fts,2,char(1),char(2)) AS hit_body
              FROM {CHUNKS} JOIN knowledge_fts ON knowledge_fts.rowid=c.id
              WHERE knowledge_fts MATCH ? AND {VISIBLE}
                AND (?=0 OR d.document_id='returns')
                AND (c.id IN (SELECT rowid FROM body_matches) OR NOT EXISTS (
                    SELECT 1 FROM knowledge_chunks other
                    WHERE (other.tenant_id,other.document_id,other.version)=(c.tenant_id,c.document_id,c.version)
                      AND other.complete=1 AND other.id IN (SELECT rowid FROM body_matches)
                ))
           )
           SELECT *, 2*(length(hit_title)-length(replace(hit_title,char(1),'')))
                     +length(hit_body)-length(replace(hit_body,char(1),'')) AS score
           FROM matches ORDER BY score DESC,id LIMIT ?""",
        (f'body : ({match})', match, *at_scope(scope, now), returns, limit),
    ).fetchall()
    return [(row, row['score']) for row in rows]


def vector_rows(db, scope: CaseScope, now: int, embedder: Embedder) -> tuple[list, int]:
    """Read only scoped and active public chunks with the exact vector profile."""
    profile = embedder.profile
    visibility = f"{VISIBLE} AND d.customer_id IS NULL AND d.answerable=1 AND c.complete=1"
    params = at_scope(scope, now)
    eligible = db.execute(f'SELECT count(*) FROM {CHUNKS} WHERE {visibility}', params).fetchone()[0]
    if eligible > MAX_VECTOR_CANDIDATES:
        return [], eligible
    rows = db.execute(
        f"""SELECT {PASSAGE}, e.vector FROM {CHUNKS}
             JOIN knowledge_vector_links v ON v.chunk_id=c.id AND v.tenant_id=d.tenant_id
             JOIN knowledge_embeddings e ON (e.tenant_id,e.content_hash,e.profile)=(v.tenant_id,v.content_hash,v.profile)
             WHERE {visibility} AND e.profile=? AND e.model=? AND e.dimensions=? AND e.processing=?
             ORDER BY c.id LIMIT ?""",
        (*params, profile.key, profile.model, profile.dimensions, profile.processing, MAX_VECTOR_CANDIDATES + 1),
    ).fetchall()
    return rows, eligible


class Knowledge:
    """Read the current catalog and atomically publish reviewed policy answers."""

    def __init__(self, store: SupportStore):
        """Keep all freshness and publication records in the application database."""
        self.store = store

    def search(self, scope: CaseScope, query: str, *, returns=False, strategy='lexical',
               embedder: Embedder | None = None) -> dict:
        """Search scoped evidence from one SQLite snapshot and rank it outside the read transaction."""
        if strategy not in {'lexical', 'dense', 'hybrid'}:
            raise ValueError('Choose lexical, dense, or hybrid retrieval.')
        if returns:
            strategy = 'lexical'
        terms = list(dict.fromkeys(re.findall(r'[^\W_]+', query.lower())))[:12]
        match = ' AND '.join(f'"{term}"' for term in terms)
        now = int(time.time())
        with self.store.connect() as db:
            db.execute('BEGIN')
            generation, boundary = catalog_window(db, scope.tenant_id, now)
            result = {'generation': generation, 'valid_until': boundary, 'passages': [], 'overflow': False}
            if not terms or not active_customer(db, scope):
                return result
            lexical = lexical_rows(db, scope, match, now, returns, 20 if strategy == 'hybrid' else MAX_PASSAGES + 1)
            status = 'provider_unavailable'
            candidates, eligible = [], 0
            if strategy != 'lexical' and has_private_policy(db, scope, now):
                status = 'private_catalog'
            elif strategy != 'lexical' and embedder is not None:
                candidates, eligible = vector_rows(db, scope, now, embedder)
                status = 'candidate_limit' if eligible > MAX_VECTOR_CANDIDATES else 'index_empty'

        ranked, method, indexed = lexical, 'lexical', 0
        if candidates:
            try:
                dense, indexed = rank_vectors(candidates, query, embedder)
                if indexed:
                    status = 'ready' if indexed == eligible else 'partial_index'
                    ranked = dense if strategy == 'dense' else fuse_ranks(lexical, dense)
                    method = strategy
            except EmbeddingError:
                status = 'provider_unavailable'
        if strategy != 'lexical':
            result['retrieval'] = {'requested': strategy, 'method': method, 'status': status,
                                   'indexed': indexed, 'eligible': eligible}
        result['overflow'] = len(ranked) > MAX_PASSAGES or (method == 'hybrid' and len(lexical) > MAX_PASSAGES)
        result['passages'] = [{**passage_view(row), 'score': score} for row, score in ranked[:MAX_PASSAGES]]
        return result

    def use_cached(self, thread: str, scope: CaseScope, question: str, config: str) -> dict | None:
        """Check generation, expiry, case binding, source visibility, and answer before serving a hit."""
        key = faq_query(question)
        if key not in FAQ_QUERIES:
            return None
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            now = int(time.time())
            generation, boundary = catalog_window(db, scope.tenant_id, now)
            row = db.execute(
                """SELECT * FROM knowledge_answers WHERE tenant_id=? AND generation=? AND question=?
                   AND config=? AND expires_at>?""", (scope.tenant_id, generation, key, config, now),
            ).fetchone()
            if row is None or not active_customer(db, scope) or has_private_policy(db, scope, now):
                return None
            passage = current_passage(db, scope, f"KB-{row['chunk_id']}", now)
            if not passage or not passage['public'] or not passage['answerable'] or row['answer'] != render_policy_answer(passage):
                return None
            self._record_release(db, thread, scope, generation, boundary, passage, row['answer'])
            return {'answer': row['answer'], 'passage': passage, 'generation': generation}

    def publish_answer(self, thread: str, scope: CaseScope, question: str, config: str,
                       result: dict, passage: dict) -> dict | None:
        """Persist only the reviewed current snapshot and replace a cache entry under the same lock."""
        key = faq_query(question)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            now = int(time.time())
            if (result['overflow'] or not passage['answerable'] or passage not in result['passages']
                    or not current_result(db, scope, result, now)):
                return None
            answer = render_policy_answer(passage)
            generation, boundary = catalog_window(db, scope.tenant_id, now)
            self._record_release(db, thread, scope, generation, boundary, passage, answer)
            if (key in FAQ_QUERIES and all(item['public'] for item in result['passages'])
                    and not has_private_policy(db, scope, now)):
                expires = min(now + CACHE_SECONDS, boundary) if boundary is not None else now + CACHE_SECONDS
                db.execute(
                    """INSERT INTO knowledge_answers VALUES (?,?,?,?,?,?,?)
                       ON CONFLICT(tenant_id,generation,question,config) DO UPDATE SET
                       expires_at=excluded.expires_at,chunk_id=excluded.chunk_id,answer=excluded.answer""",
                    (scope.tenant_id, generation, key, config, expires, int(passage['citation'][3:]), answer),
                )
                db.execute("""UPDATE knowledge_refresh SET refreshed_at=?
                              WHERE tenant_id=? AND generation=? AND question=?""",
                           (now, scope.tenant_id, generation, key))
            return {'answer': answer, 'passage': passage, 'generation': generation}

    @staticmethod
    def _record_release(db, thread: str, scope: CaseScope, generation: int, boundary: int | None,
                        passage: dict, answer: str):
        """Tie the publication to the verified case, with no model call in the write lock."""
        row = db.execute('SELECT 1 FROM cases WHERE thread_id=? AND tenant_id=? AND customer_id=?',
                         (thread, scope.tenant_id, scope.customer_id)).fetchone()
        if row is None:
            raise ValueError('The release does not match a scoped case.')
        db.execute(
            """INSERT INTO knowledge_releases VALUES (?,?,?,?,?)
               ON CONFLICT(thread_id) DO UPDATE SET generation=excluded.generation,
                   valid_until=excluded.valid_until,chunk_id=excluded.chunk_id,answer=excluded.answer""",
            (thread, generation, boundary, int(passage['citation'][3:]), answer),
        )

    def read_release(self, thread: str, scope: CaseScope, answer: str, *, allow_private=True) -> dict | None:
        """Recheck each case read so a saved checkpoint cannot serve a superseded answer."""
        with self.store.connect() as db:
            db.execute('BEGIN')
            now = int(time.time())
            row = db.execute("""SELECT r.* FROM knowledge_releases r JOIN cases c USING(thread_id)
                                WHERE r.thread_id=? AND c.tenant_id=? AND c.customer_id=?""",
                             (thread, scope.tenant_id, scope.customer_id)).fetchone()
            if row is None or row['answer'] != answer:
                return None
            generation, _ = catalog_window(db, scope.tenant_id, now)
            if (row['generation'] != generation or not active_customer(db, scope)
                    or (row['valid_until'] is not None and now >= row['valid_until'])):
                return None
            passage = current_passage(db, scope, f"KB-{row['chunk_id']}", now)
            if passage and passage['answerable'] and (allow_private or passage['public']) and answer == render_policy_answer(passage):
                return citation_view(passage)
            return None
