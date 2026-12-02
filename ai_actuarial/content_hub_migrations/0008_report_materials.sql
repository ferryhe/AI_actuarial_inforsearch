CREATE TABLE report_material_members (
    version_id BIGINT PRIMARY KEY REFERENCES content_versions(content_version_id),
    material_id BIGINT NOT NULL REFERENCES content_versions(content_version_id),
    role TEXT NOT NULL CHECK (role IN ('introduction', 'body'))
);

CREATE TABLE report_material_aliases (
    alias_id BIGINT PRIMARY KEY REFERENCES content_versions(content_version_id),
    material_id BIGINT NOT NULL REFERENCES content_versions(content_version_id),
    CHECK (alias_id <> material_id)
);

CREATE TABLE report_attachment_evidence (
    evidence_key CHAR(64) PRIMARY KEY,
    page_version_id BIGINT NOT NULL REFERENCES content_versions(content_version_id),
    target_version_id BIGINT REFERENCES content_versions(content_version_id),
    anchor_position INTEGER NOT NULL,
    payload JSONB NOT NULL
);

CREATE INDEX report_attachment_evidence_by_page
ON report_attachment_evidence (page_version_id, anchor_position);

CREATE TABLE report_material_events (
    revision BIGINT PRIMARY KEY,
    payload JSONB NOT NULL
);
