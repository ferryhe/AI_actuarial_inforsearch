CREATE TABLE source_portal_catalog_runs (
    portal_key TEXT NOT NULL REFERENCES source_portal_cards(portal_key) ON DELETE RESTRICT,
    run_id TEXT NOT NULL,
    observed_on DATE NOT NULL,
    projected_at TIMESTAMPTZ NOT NULL,
    detail_json JSONB NOT NULL,
    PRIMARY KEY (portal_key, run_id)
);

CREATE INDEX source_portal_catalog_runs_day
    ON source_portal_catalog_runs (portal_key, observed_on DESC, run_id);
