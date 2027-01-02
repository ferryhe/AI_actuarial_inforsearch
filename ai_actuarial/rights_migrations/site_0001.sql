-- No review text, approval, local file path or grant travels with this private site cursor.
CREATE TABLE rights_site_events (
    revision BIGINT PRIMARY KEY,
    url TEXT,
    evidence_version TEXT,
    sha256 TEXT,
    target TEXT NOT NULL
);
CREATE INDEX rights_site_url ON rights_site_events(url, revision DESC);
