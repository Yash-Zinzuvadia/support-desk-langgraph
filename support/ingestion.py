"""Stage extracted document evidence and publish versioned policy changes."""

import hashlib
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from pydantic import BaseModel, ConfigDict, Field

from .document_blocks import PARSER_VERSION, ExtractionError, file_format, input_limit
from .extract_worker import extract_bounded, fetch_bounded
from .knowledge_answers import FAQ_QUERIES
from .storage import SupportStore

LABELED_SECRET = re.compile(r'\b(?:authorization\s*:\s*bearer|password\s*[:=]|api[_ -]?key\s*[:=])\s*\S', re.I)


class DocumentInput(BaseModel):
    """Validate operator-supplied publication metadata at the ingestion boundary."""

    model_config = ConfigDict(extra='forbid', strict=True)
    document_id: str = Field(pattern=r'^[a-z0-9][a-z0-9-]{0,39}$')
    title: str = Field(min_length=1, max_length=80)
    topic: str = Field(pattern=r'^(returns|shipping|warranty|faq|escalation)$')
    customer_id: int | None = Field(default=None, gt=0)
    url: str | None = Field(default=None, max_length=180)
    effective_from: int = Field(default=0, ge=0)
    effective_until: int | None = Field(default=None, gt=0)
    rule_version: str | None = Field(default=None, pattern=r'^[a-z0-9][a-z0-9-]{0,39}$')
    answerable: bool = False


def contains_credentials(text: str) -> bool:
    """Reject known provider secrets and labeled credentials before indexing."""
    return bool(LABELED_SECRET.search(text) or any(
        key and key in text for key in (os.getenv('GEMINI_API_KEY'), os.getenv('GOOGLE_API_KEY'))
    ))


def advance_generation(db, tenant: str, document: str, version: int | None) -> int:
    """Commit publication and a lazy refresh request for each curated FAQ together."""
    generation = db.execute(
        """INSERT INTO knowledge_catalog VALUES (?,1)
           ON CONFLICT(tenant_id) DO UPDATE SET generation=generation+1 RETURNING generation""",
        (tenant,),
    ).fetchone()[0]
    now = int(time.time())
    db.execute('INSERT INTO knowledge_publications VALUES (?,?,?,?,?)',
               (tenant, generation, document, version, now))
    db.executemany('INSERT INTO knowledge_refresh VALUES (?,?,?,NULL)',
                   [(tenant, generation, question) for question in FAQ_QUERIES])
    return generation


class Ingestion:
    """Manage the catalog under a trusted local operator's database access."""

    def __init__(self, store: SupportStore):
        """Reuse the application database shared with the case worker."""
        self.store = store

    def stage_file(self, tenant: str, path: Path, metadata: DocumentInput) -> int:
        """Read at most the input size limit from a local document."""
        with path.open('rb') as file:
            return self.stage(tenant, path.name, file.read(input_limit(file_format(path.name)) + 1), metadata)

    def stage_url(self, tenant: str, url: str, metadata: DocumentInput) -> int:
        """Fetch an operator-allowlisted page and stage its final URL and exact bytes."""
        hosts = {host.strip().lower() for host in os.getenv('SUPPORT_KB_ALLOWED_HOSTS', '').split(',') if host.strip()}
        final, content = fetch_bounded(url, hosts)
        return self.stage(tenant, 'web-policy.html', content, metadata.model_copy(update={'url': final}))

    def stage(self, tenant: str, filename: str, content: bytes, metadata: DocumentInput, *, only_new=False) -> int | None:
        """Record the desired revision, parse outside the write lock, then index it."""
        filename = Path(filename).name
        format_name = file_format(filename)
        if len(content) > input_limit(format_name):
            raise ExtractionError('file_limit', 'The document exceeds the byte limit for its format.')
        if not metadata.title.strip() or any(ord(char) < 32 for char in metadata.title):
            raise ValueError('Use a nonempty, single-line title.')
        labels = f'{metadata.title}\n{metadata.url or ""}'
        if contains_credentials(labels):
            raise ValueError('Remove credentials from the source metadata before staging it.')
        if metadata.url:
            url = urlsplit(metadata.url)
            credential_query = any(key.lower() in {'token', 'access_token', 'key', 'api_key', 'password', 'signature'}
                                   for key, _ in parse_qsl(url.query))
            if (url.scheme not in {'http', 'https'} or not url.hostname or url.username is not None
                    or url.password is not None or credential_query):
                raise ValueError('Use an HTTP or HTTPS source URL without credentials.')
        if metadata.effective_until is not None and metadata.effective_from >= metadata.effective_until:
            raise ValueError('The end date must follow the start date.')
        if metadata.rule_version and (metadata.document_id != 'returns' or metadata.topic != 'returns'
                                      or metadata.customer_id is not None or not metadata.answerable):
            raise ValueError('The executable rule version belongs to the public, answerable returns source.')
        source = (tenant, metadata.document_id)
        checksum = hashlib.sha256(content).hexdigest()
        now = int(time.time())
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM tenants WHERE id=?', (tenant,)).fetchone():
                raise ValueError('The tenant does not exist.')
            if metadata.customer_id is not None and not db.execute(
                """SELECT 1 FROM users JOIN customers ON users.id=customers.user_id
                   AND users.tenant_id=customers.tenant_id
                   WHERE users.tenant_id=? AND users.id=? AND users.role='customer'""", (tenant, metadata.customer_id),
            ).fetchone():
                raise ValueError('The restricted customer must belong to this tenant.')
            latest = db.execute("""SELECT d.*,i.processing FROM knowledge_documents d LEFT JOIN knowledge_ingestion i
                                   USING(tenant_id,document_id,version) WHERE d.tenant_id=? AND d.document_id=?
                                   ORDER BY d.version DESC LIMIT 1""", source).fetchone()
            if only_new and latest is not None:
                return None
            if (latest and latest['status'] in {'staged', 'published'} and latest['sha256'] == checksum
                    and latest['filename'] == filename and latest['processing']
                    and json.loads(latest['processing']).get('parser') == PARSER_VERSION
                    and format_name in {'text', 'markdown', 'csv', 'html'}
                    and all(latest[key] == value for key, value in metadata.model_dump().items())):
                return latest['version']
            revision = (*source, (latest['version'] if latest else 0) + 1)
            db.execute(
                """INSERT INTO knowledge_documents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'staging',NULL,?)""",
                (*revision, metadata.title, filename, metadata.topic, metadata.url, metadata.customer_id,
                 metadata.answerable, metadata.rule_version, metadata.effective_from, metadata.effective_until,
                 checksum, now),
            )
            db.execute("""INSERT INTO knowledge_ingestion
                          (tenant_id,document_id,version,format,state,processing,warnings)
                          VALUES (?,?,?,?,'parsing','{}','[]')""", (*revision, format_name))
        try:
            extraction = extract_bounded(content, format_name)
            if any(contains_credentials(block.text) for block in extraction.blocks) or (
                    format_name in {'text', 'markdown', 'html', 'csv'}
                    and contains_credentials(content.decode('utf-8', errors='replace'))):
                raise ExtractionError('credentials', 'Remove credentials from the document before staging it.')
            with self.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                status = db.execute("""SELECT status FROM knowledge_documents
                                       WHERE (tenant_id,document_id,version)=(?,?,?)""", revision).fetchone()[0]
                if status != 'staging':
                    raise ValueError('The revision was withdrawn while parsing.')
                for block in extraction.blocks:
                    chunk = db.execute(
                        """INSERT INTO knowledge_chunks(tenant_id,document_id,version,location,complete,body)
                           VALUES (?,?,?,?,?,?)""", (*revision, block.location, block.complete, block.text),
                    )
                    db.execute('INSERT INTO knowledge_fts(rowid,title,location,body) VALUES (?,?,?,?)',
                               (chunk.lastrowid, metadata.title, block.location, block.text))
                    if format_name not in {'text', 'markdown'}:
                        db.execute('INSERT INTO knowledge_chunk_details VALUES (?,?,?,?)',
                                   (chunk.lastrowid, block.kind, block.issue, block.confidence))
                warnings = extraction.warnings
                if metadata.answerable and not any(block.complete for block in extraction.blocks):
                    warnings = sorted({*warnings, 'no_complete_passage'})
                db.execute("""UPDATE knowledge_ingestion SET state=?,processing=?,warnings=?
                              WHERE (tenant_id,document_id,version)=(?,?,?)""",
                           ('needs_review' if warnings else 'ready', json.dumps(extraction.processing),
                            json.dumps(warnings), *revision))
                db.execute("UPDATE knowledge_documents SET status='staged' WHERE (tenant_id,document_id,version)=(?,?,?)",
                           revision)
        except ValueError as error:
            with self.store.connect() as db:
                changed = db.execute("""UPDATE knowledge_documents SET status='failed',error=?
                              WHERE (tenant_id,document_id,version)=(?,?,?) AND status='staging'""",
                           (str(error), *revision))
                if changed.rowcount:
                    db.execute("""UPDATE knowledge_ingestion SET state='failed',error_code=?
                                  WHERE (tenant_id,document_id,version)=(?,?,?)""",
                               (getattr(error, 'code', 'extraction_failed'), *revision))
            raise
        return revision[2]

    def publish(self, tenant: str, document: str, version: int, *, accept_partial=False) -> int:
        """Activate only the newest staged revision and advance the tenant generation."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            latest = db.execute("""SELECT * FROM knowledge_documents WHERE tenant_id=? AND document_id=?
                                   ORDER BY version DESC LIMIT 1""", (tenant, document)).fetchone()
            if latest is None or latest['version'] != version:
                raise ValueError('Only the latest staged version can be published.')
            if latest['status'] == 'published':
                return db.execute('SELECT generation FROM knowledge_catalog WHERE tenant_id=?', (tenant,)).fetchone()[0]
            if latest['status'] != 'staged':
                raise ValueError('The selected version has no completed stage.')
            revision = (tenant, document, version)
            stage = db.execute("""SELECT state FROM knowledge_ingestion
                                  WHERE (tenant_id,document_id,version)=(?,?,?)""", revision).fetchone()
            if stage and stage['state'] == 'needs_review':
                if not accept_partial:
                    raise ValueError('Review the extraction before publishing. Use kb-inspect to see the flagged passages.')
                if latest['answerable'] and not db.execute("""SELECT 1 FROM knowledge_chunks
                        WHERE (tenant_id,document_id,version)=(?,?,?) AND complete=1""", revision).fetchone():
                    raise ValueError('Correct the source and stage it again. No complete passage can support answers.')
                db.execute("""UPDATE knowledge_ingestion SET accepted_partial=1
                              WHERE (tenant_id,document_id,version)=(?,?,?)""", revision)
            last_start = db.execute("""SELECT max(effective_from) FROM knowledge_documents
                                       WHERE tenant_id=? AND document_id=? AND status='published'""",
                                    (tenant, document)).fetchone()[0]
            if last_start is not None and latest['effective_from'] < last_start:
                raise ValueError('Use a start time at least as recent as the last publication, or withdraw the source.')
            db.execute("""UPDATE knowledge_documents SET status='published'
                          WHERE (tenant_id,document_id,version)=(?,?,?)""", (tenant, document, version))
            return advance_generation(db, tenant, document, version)

    def withdraw(self, tenant: str, document: str) -> int:
        """Revoke published and staged versions even when no replacement is ready."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            changed = db.execute("""UPDATE knowledge_documents SET status='withdrawn'
                                    WHERE tenant_id=? AND document_id=? AND status IN ('published','staged','staging')""",
                                 (tenant, document))
            if not changed.rowcount:
                raise ValueError('This source has no published or staged version to withdraw.')
            return advance_generation(db, tenant, document, None)

    def status(self, tenant: str) -> dict:
        """List revision metadata and current lazy-refresh progress for a local operator."""
        with self.store.connect() as db:
            db.execute('BEGIN')
            catalog = db.execute('SELECT generation FROM knowledge_catalog WHERE tenant_id=?', (tenant,)).fetchone()
            generation = catalog['generation'] if catalog else 0
            documents = db.execute("""SELECT d.document_id,d.version,d.title,d.status,d.sha256,d.effective_from,
                                              d.effective_until,d.error,i.format,i.state AS extraction_state,i.error_code,
                                              i.warnings,i.processing,i.accepted_partial
                                      FROM knowledge_documents d LEFT JOIN knowledge_ingestion i USING(tenant_id,document_id,version)
                                      WHERE d.tenant_id=? ORDER BY d.document_id,d.version""",
                                   (tenant,)).fetchall()
            refresh = db.execute("""SELECT question,refreshed_at FROM knowledge_refresh
                                    WHERE tenant_id=? AND generation=? ORDER BY question""",
                                 (tenant, generation)).fetchall()
            return {'generation': generation, 'documents': [self._status_view(row) for row in documents],
                    'lazy_refresh': [dict(row) for row in refresh]}

    def inspect(self, tenant: str, document: str, version: int) -> dict:
        """Show one staged revision and its passages to a trusted local operator."""
        with self.store.connect() as db:
            db.execute('BEGIN')
            row = db.execute("""SELECT d.*,i.format,i.state AS extraction_state,i.error_code,i.warnings,
                                       i.processing,i.accepted_partial
                                FROM knowledge_documents d LEFT JOIN knowledge_ingestion i USING(tenant_id,document_id,version)
                                WHERE (tenant_id,document_id,version)=(?,?,?)""", (tenant, document, version)).fetchone()
            if row is None:
                raise ValueError('No such document revision in this tenant.')
            chunks = db.execute("""SELECT c.id,c.location,c.complete,c.body,x.kind,x.issue,x.confidence,
                                           (SELECT count(*) FROM knowledge_vector_links v WHERE v.chunk_id=c.id) AS embedding_profiles
                                    FROM knowledge_chunks c LEFT JOIN knowledge_chunk_details x ON x.chunk_id=c.id
                                    WHERE (c.tenant_id,c.document_id,c.version)=(?,?,?) ORDER BY c.id""",
                                (tenant, document, version)).fetchall()
            return {'revision': self._status_view(row), 'chunks': [dict(chunk) for chunk in chunks]}

    @staticmethod
    def _status_view(row) -> dict:
        """Decode extraction metadata for readable CLI output."""
        result = dict(row)
        for name in ('warnings', 'processing'):
            if result[name] is not None:
                result[name] = json.loads(result[name])
        return result
