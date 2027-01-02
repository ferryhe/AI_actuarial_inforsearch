-- Exact registered entries and stable scopes are independent of catalog pagination identity.
CREATE TABLE rights_entries (
    url TEXT PRIMARY KEY,
    entry JSONB NOT NULL
);
CREATE TABLE rights_evidence (
    revision BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    evidence_version TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL REFERENCES rights_entries(url),
    sha256 TEXT NOT NULL,
    payload JSONB NOT NULL
);
CREATE INDEX rights_exact ON rights_evidence(url, sha256, revision DESC);
CREATE TABLE rights_controls (
    revision BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    subject TEXT NOT NULL,
    scope JSONB NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('withdrawal','explicit_deny','manual_hold','recheck','release')),
    basis_ref TEXT NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    release_of BIGINT UNIQUE REFERENCES rights_controls(revision),
    reviewer_ref TEXT,
    authority_ref TEXT,
    CHECK ((kind = 'release') = (release_of IS NOT NULL))
);
CREATE INDEX rights_subject ON rights_controls(subject);
CREATE TABLE rights_decisions (
    decision_ref TEXT PRIMARY KEY,
    evidence_version TEXT NOT NULL REFERENCES rights_evidence(evidence_version),
    request JSONB NOT NULL,
    period BIGINT NOT NULL,
    payload JSONB NOT NULL,
    supersedes TEXT UNIQUE REFERENCES rights_decisions(decision_ref)
);
CREATE INDEX rights_current ON rights_decisions(evidence_version, period);
CREATE TABLE rights_tasks (
    task_ref TEXT PRIMARY KEY,
    request JSONB NOT NULL,
    input_components JSONB NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE rights_events (
    revision BIGINT PRIMARY KEY,
    url TEXT NOT NULL,
    evidence_version TEXT,
    sha256 TEXT,
    target TEXT
);
CREATE INDEX rights_events_url ON rights_events(url, revision DESC);
