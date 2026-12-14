"""Read retail aggregates and versioned policy evidence from PostgreSQL."""

import json
import os
import re
from datetime import timedelta

import psycopg
from psycopg.rows import dict_row

from .embeddings import BATCH_SIZE, EmbeddingError, EmbeddingProfile, GeminiEmbedder, unit_vector

ONE_DAY = timedelta(days=1)
RETURN_WINDOW_DAYS = 30


class WarehouseUnavailable(RuntimeError):
    """Report setup or connection failures without exposing the connection string."""


class RetailFixtureEmbedder:
    """Map labeled policy concepts to vectors for the reproducible local demo."""

    profile = EmbeddingProfile('fixture', 'retail-policy-concepts-v1', 4)
    concepts = (
        {'eligible', 'eligibility', 'window', 'deadline', 'qualifies'},
        {'label', 'labels', 'carrier', 'parcel', 'pickup'},
        {'warranty', 'defects', 'manufacturing'},
    )

    def encode(self, texts, *, query=False):
        vectors = []
        for text in texts:
            words = set(re.findall(r'[a-z]+', text.lower()))
            features = [float(bool(words & concept)) for concept in self.concepts]
            vectors.append([*features, float(not any(features))])
        return vectors


def policy_embedder(provider):
    return GeminiEmbedder() if provider == 'gemini' else RetailFixtureEmbedder()


def vector_literal(vector, profile):
    return json.dumps(unit_vector(vector, profile.dimensions).tolist(), separators=(',', ':'))


def connect_warehouse(setting):
    dsn = os.getenv(setting)
    if not dsn:
        raise WarehouseUnavailable(f'Set {setting} to connect to the retail warehouse.')
    return psycopg.connect(dsn, row_factory=dict_row, connect_timeout=4,
                           options='-c statement_timeout=4000 -c lock_timeout=2000 -c search_path=pg_catalog,public')


METRICS_SQL = """
WITH counts AS (
    SELECT category,
           delivered_on >= %(month)s AS current_month,
           count(*) AS delivered,
           count(*) FILTER (WHERE returned_on <= delivered_on + %(window_days)s) AS returned
    FROM retail.deliveries
    WHERE tenant = %(tenant)s AND delivered_on >= %(scan_from)s AND delivered_on < %(end)s
    GROUP BY category, current_month
), rates AS (
    SELECT *, 100.0 * returned / delivered AS rate FROM counts
)
SELECT curr.category, curr.delivered, curr.returned, round(curr.rate, 2) AS return_rate_pct,
       prev.delivered AS previous_delivered, prev.returned AS previous_returned,
       round(prev.rate, 2) AS previous_return_rate_pct,
       round(curr.rate - prev.rate, 2) AS change_pp
FROM rates curr
LEFT JOIN rates prev ON prev.category = curr.category AND NOT prev.current_month
WHERE curr.current_month
ORDER BY curr.rate DESC, curr.category
LIMIT 10
"""

POLICY_SQL = """
SELECT p.source_id, p.revision, p.title, p.excerpt, p.effective_from, p.effective_until,
       e.embedding <=> %(embedding)s::vector AS distance
FROM retail.policy_revision p
JOIN retail.policy_embedding e USING (tenant, source_id, revision)
WHERE p.tenant = %(tenant)s AND e.profile = %(profile)s
  AND e.content_digest = md5(p.title || chr(10) || p.excerpt)
  AND p.effective_from <= %(as_of)s AND (p.effective_until IS NULL OR p.effective_until > %(as_of)s)
ORDER BY distance, p.effective_from DESC, p.source_id, p.revision DESC
LIMIT 1
"""


def read_evidence(tenant, period, embedder, query):
    """Read cohort and month-end citations in a single read-only snapshot."""
    try:
        with connect_warehouse('RETAIL_WAREHOUSE_DSN') as db:
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            db.execute("SELECT set_config('retail.tenant', %s, true)", (tenant,))
            coverage = db.execute(
                'SELECT from_day, through_day FROM retail.coverage WHERE tenant = %s', (tenant,),
            ).fetchone()
            last_observation = period.end + timedelta(days=RETURN_WINDOW_DAYS - 1)
            if not coverage or period.month < coverage['from_day'] or last_observation > coverage['through_day']:
                return False, [], []
            scan_from = period.month if period.previous < coverage['from_day'] else period.previous
            rows = db.execute(METRICS_SQL, {'tenant': tenant, 'month': period.month,
                                          'end': period.end, 'scan_from': scan_from,
                                          'window_days': RETURN_WINDOW_DAYS}).fetchall()
            if not rows:
                return True, [], []
            vector = vector_literal(embedder.encode([query], query=True)[0], embedder.profile)
            citations = []
            for as_of in (period.month - ONE_DAY, period.end - ONE_DAY):
                passage = db.execute(POLICY_SQL, {'tenant': tenant, 'profile': embedder.profile.key,
                                                 'embedding': vector, 'as_of': as_of}).fetchone()
                if passage and passage.pop('distance') < 1:
                    citations.append({'as_of': as_of, **passage})
            return True, rows, citations
    except psycopg.Error:
        raise WarehouseUnavailable('Could not read the retail warehouse. Verify its connection and schema.') from None


def index_policies(embedder, *, tenants=None):
    """Build an embedding profile with the separate warehouse operator connection."""
    try:
        with connect_warehouse('RETAIL_WAREHOUSE_ADMIN_DSN') as db:
            policies = db.execute('''SELECT tenant, source_id, revision, title || chr(10) || excerpt AS body,
                                      md5(title || chr(10) || excerpt) AS digest
                                      FROM retail.policy_revision
                                      WHERE %s::text[] IS NULL OR tenant = ANY(%s::text[])
                                      ORDER BY tenant, source_id, revision''', (tenants, tenants)).fetchall()
            with db.cursor() as cursor:
                for offset in range(0, len(policies), BATCH_SIZE):
                    batch = policies[offset:offset + BATCH_SIZE]
                    vectors = embedder.encode([row['body'] for row in batch])
                    if len(vectors) != len(batch):
                        raise EmbeddingError('The provider returned an incomplete policy embedding batch.')
                    cursor.executemany('''INSERT INTO retail.policy_embedding
                        (tenant, source_id, revision, profile, content_digest, embedding)
                        VALUES (%s, %s, %s, %s, %s, %s::vector)
                        ON CONFLICT (tenant, source_id, revision, profile)
                        DO UPDATE SET content_digest = excluded.content_digest, embedding = excluded.embedding''',
                        [(row['tenant'], row['source_id'], row['revision'], embedder.profile.key,
                          row['digest'], vector_literal(vector, embedder.profile))
                         for row, vector in zip(batch, vectors, strict=True)])
        return len(policies)
    except psycopg.Error:
        raise WarehouseUnavailable('Could not index policies. Verify the warehouse operator connection and schema.') from None
