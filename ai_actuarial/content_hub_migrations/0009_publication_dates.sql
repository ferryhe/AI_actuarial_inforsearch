CREATE TABLE original_date_events (
    revision BIGINT PRIMARY KEY,
    version_id BIGINT NOT NULL REFERENCES content_versions(content_version_id),
    payload JSONB NOT NULL
);

CREATE INDEX original_date_events_by_version ON original_date_events (version_id, revision DESC);
