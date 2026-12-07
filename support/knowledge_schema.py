"""SQLite tables for document revisions, publication history, and reviewed answers."""

KNOWLEDGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS knowledge_catalog (
    tenant_id TEXT PRIMARY KEY REFERENCES tenants(id),
    generation INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS knowledge_documents (
    tenant_id TEXT NOT NULL REFERENCES tenants(id),
    document_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    title TEXT NOT NULL,
    filename TEXT NOT NULL,
    topic TEXT NOT NULL,
    url TEXT,
    customer_id INTEGER,
    answerable INTEGER NOT NULL CHECK(answerable IN (0,1)),
    rule_version TEXT,
    effective_from INTEGER NOT NULL,
    effective_until INTEGER,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('staging','staged','published','failed','withdrawn')),
    error TEXT,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id,document_id,version),
    FOREIGN KEY (tenant_id,customer_id) REFERENCES customers(tenant_id,user_id)
);
CREATE TABLE IF NOT EXISTS knowledge_chunks (
    id INTEGER PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    location TEXT NOT NULL,
    complete INTEGER NOT NULL CHECK(complete IN (0,1)),
    body TEXT NOT NULL,
    FOREIGN KEY (tenant_id,document_id,version)
        REFERENCES knowledge_documents(tenant_id,document_id,version)
);
CREATE INDEX IF NOT EXISTS knowledge_chunk_revision
    ON knowledge_chunks(tenant_id,document_id,version);
CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(title, location, body, tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS knowledge_publications (
    tenant_id TEXT NOT NULL REFERENCES tenants(id),
    generation INTEGER NOT NULL,
    document_id TEXT NOT NULL,
    version INTEGER,
    published_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id,generation)
);
CREATE TABLE IF NOT EXISTS knowledge_refresh (
    tenant_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    question TEXT NOT NULL,
    refreshed_at INTEGER,
    PRIMARY KEY (tenant_id,generation,question),
    FOREIGN KEY (tenant_id,generation) REFERENCES knowledge_publications(tenant_id,generation)
);
CREATE TABLE IF NOT EXISTS knowledge_answers (
    tenant_id TEXT NOT NULL REFERENCES tenants(id),
    generation INTEGER NOT NULL,
    question TEXT NOT NULL,
    config TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    chunk_id INTEGER NOT NULL REFERENCES knowledge_chunks(id),
    answer TEXT NOT NULL,
    PRIMARY KEY (tenant_id,generation,question,config)
);
CREATE TABLE IF NOT EXISTS knowledge_releases (
    thread_id TEXT PRIMARY KEY REFERENCES cases(thread_id),
    generation INTEGER NOT NULL,
    valid_until INTEGER,
    chunk_id INTEGER NOT NULL REFERENCES knowledge_chunks(id),
    answer TEXT NOT NULL
);
PRAGMA user_version = 4;
"""

RICH_KNOWLEDGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS knowledge_ingestion (
    tenant_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    format TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('parsing','ready','needs_review','failed')),
    processing TEXT NOT NULL,
    warnings TEXT NOT NULL,
    error_code TEXT,
    accepted_partial INTEGER NOT NULL DEFAULT 0 CHECK(accepted_partial IN (0,1)),
    PRIMARY KEY (tenant_id,document_id,version),
    FOREIGN KEY (tenant_id,document_id,version)
        REFERENCES knowledge_documents(tenant_id,document_id,version)
);
CREATE TABLE IF NOT EXISTS knowledge_chunk_details (
    chunk_id INTEGER PRIMARY KEY REFERENCES knowledge_chunks(id),
    kind TEXT NOT NULL,
    issue TEXT,
    confidence REAL
);
CREATE TABLE IF NOT EXISTS knowledge_embeddings (
    tenant_id TEXT NOT NULL REFERENCES tenants(id),
    content_hash TEXT NOT NULL,
    profile TEXT NOT NULL,
    model TEXT NOT NULL,
    dimensions INTEGER NOT NULL,
    processing TEXT NOT NULL,
    vector BLOB NOT NULL,
    PRIMARY KEY (tenant_id,content_hash,profile)
);
CREATE TABLE IF NOT EXISTS knowledge_vector_links (
    chunk_id INTEGER NOT NULL REFERENCES knowledge_chunks(id),
    tenant_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    profile TEXT NOT NULL,
    PRIMARY KEY (chunk_id,profile),
    FOREIGN KEY (tenant_id,content_hash,profile)
        REFERENCES knowledge_embeddings(tenant_id,content_hash,profile)
);
PRAGMA user_version = 5;
"""
