CREATE TABLE reg_prod_turns (
    token_hash TEXT PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL DEFAULT (CURRENT_TIMESTAMP + INTERVAL '15 minutes'),
    charged BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE INDEX idx_reg_prod_turns_expires_at ON reg_prod_turns(expires_at);
