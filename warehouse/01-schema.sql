BEGIN;
CREATE EXTENSION vector;
CREATE SCHEMA retail;

CREATE TABLE retail.coverage (
    tenant text PRIMARY KEY,
    from_day date NOT NULL,
    through_day date NOT NULL,
    CHECK (through_day >= from_day)
);

-- One delivered order per row. Includes no customer identifiers or payment data.
CREATE TABLE retail.deliveries (
    tenant text NOT NULL REFERENCES retail.coverage,
    delivery_id bigint GENERATED ALWAYS AS IDENTITY,
    category text NOT NULL,
    delivered_on date NOT NULL,
    returned_on date CHECK (returned_on >= delivered_on),
    PRIMARY KEY (tenant, delivery_id)
);
CREATE INDEX deliveries_period ON retail.deliveries (tenant, delivered_on);

CREATE TABLE retail.policy_revision (
    tenant text NOT NULL REFERENCES retail.coverage,
    source_id text NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    title text NOT NULL,
    excerpt text NOT NULL,
    effective_from date NOT NULL,
    effective_until date CHECK (effective_until > effective_from),
    PRIMARY KEY (tenant, source_id, revision)
);

CREATE TABLE retail.policy_embedding (
    tenant text NOT NULL,
    source_id text NOT NULL,
    revision integer NOT NULL,
    profile text NOT NULL,
    content_digest text NOT NULL,
    embedding public.vector NOT NULL,
    PRIMARY KEY (tenant, source_id, revision, profile),
    FOREIGN KEY (tenant, source_id, revision) REFERENCES retail.policy_revision ON DELETE CASCADE
);
CREATE INDEX policy_embedding_profile ON retail.policy_embedding (tenant, profile);

-- Demo-only credential. The app role cannot modify facts, policies, or embeddings.
CREATE ROLE retail_reader LOGIN PASSWORD 'local-reader-demo';
GRANT USAGE ON SCHEMA retail TO retail_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA retail TO retail_reader;

ALTER TABLE retail.coverage ENABLE ROW LEVEL SECURITY;
ALTER TABLE retail.deliveries ENABLE ROW LEVEL SECURITY;
ALTER TABLE retail.policy_revision ENABLE ROW LEVEL SECURITY;
ALTER TABLE retail.policy_embedding ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_coverage ON retail.coverage TO retail_reader
    USING (tenant = current_setting('retail.tenant', true));
CREATE POLICY tenant_deliveries ON retail.deliveries TO retail_reader
    USING (tenant = current_setting('retail.tenant', true));
CREATE POLICY tenant_policies ON retail.policy_revision TO retail_reader
    USING (tenant = current_setting('retail.tenant', true));
CREATE POLICY tenant_embeddings ON retail.policy_embedding TO retail_reader
    USING (tenant = current_setting('retail.tenant', true));
COMMIT;
