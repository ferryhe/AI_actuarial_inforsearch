CREATE TABLE report_material_members (
    version_id BIGINT PRIMARY KEY,
    url TEXT NOT NULL,
    sha256 CHAR(64) NOT NULL,
    material_id BIGINT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('introduction', 'body'))
);

CREATE INDEX report_material_members_by_url ON report_material_members (url, sha256);

CREATE TABLE report_material_aliases (
    alias_id BIGINT PRIMARY KEY,
    material_id BIGINT NOT NULL,
    CHECK (alias_id <> material_id)
);

CREATE TABLE report_attachment_evidence (
    evidence_key CHAR(64) PRIMARY KEY,
    page_version_id BIGINT NOT NULL,
    target_version_id BIGINT,
    payload JSONB NOT NULL
);

CREATE INDEX report_attachment_evidence_by_page ON report_attachment_evidence (page_version_id);
CREATE INDEX report_attachment_evidence_by_target ON report_attachment_evidence (target_version_id);

CREATE TABLE report_material_events (
    revision BIGINT PRIMARY KEY,
    payload JSONB NOT NULL
);

CREATE TABLE report_material_versions (
    url TEXT NOT NULL,
    sha256 CHAR(64) NOT NULL,
    version_id BIGINT NOT NULL,
    first_seen TEXT,
    prior_url_first_seen TEXT,
    url_time_conflicted BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (url, sha256),
    UNIQUE (version_id)
);

CREATE TABLE report_material_url_changes (
    url TEXT NOT NULL,
    previous_sha256 TEXT,
    replacement_sha256 TEXT,
    CHECK (previous_sha256 IS DISTINCT FROM replacement_sha256),
    UNIQUE NULLS NOT DISTINCT (url, previous_sha256, replacement_sha256)
);

CREATE TABLE report_material_binding_evidence (
    version_id BIGINT PRIMARY KEY,
    url TEXT NOT NULL,
    sha256 CHAR(64) NOT NULL,
    multiple_versions BOOLEAN,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'bound', 'unavailable', 'conflict')),
    observed_version TEXT,
    checked_at TIMESTAMPTZ,
    UNIQUE (url, sha256)
);

CREATE INDEX report_material_binding_retry ON report_material_binding_evidence (checked_at, version_id)
WHERE status <> 'bound';

CREATE TABLE report_chunk_versions (
    chunk_set_id TEXT PRIMARY KEY REFERENCES file_chunk_sets (chunk_set_id) ON DELETE CASCADE,
    payload JSONB NOT NULL
);
