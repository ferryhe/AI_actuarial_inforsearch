CREATE TABLE original_date_events (
    revision BIGINT PRIMARY KEY,
    version_id BIGINT NOT NULL,
    url TEXT NOT NULL,
    sha256 CHAR(64) NOT NULL,
    payload JSONB NOT NULL,
    verification TEXT,
    hub_multiple_versions BOOLEAN,
    legacy_first_seen TEXT,
    checked_at TIMESTAMPTZ
);

CREATE INDEX original_date_events_by_version ON original_date_events (version_id, revision DESC);
CREATE INDEX original_date_events_by_original ON original_date_events (url, sha256, revision DESC);

CREATE TABLE weekly_legacy_member_dates (
    snapshot_id TEXT NOT NULL,
    file_url TEXT NOT NULL,
    timing TEXT NOT NULL CHECK (timing IN ('new', 'backfill', 'other')),
    published_time TEXT,
    source_sha256 TEXT,
    PRIMARY KEY (snapshot_id, file_url),
    FOREIGN KEY (snapshot_id, file_url) REFERENCES weekly_snapshot_members (snapshot_id, file_url) ON DELETE CASCADE
);

CREATE INDEX idx_weekly_snapshot_members_url ON weekly_snapshot_members (file_url, snapshot_id);
