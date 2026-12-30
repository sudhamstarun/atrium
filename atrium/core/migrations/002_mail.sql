-- Atrium Phase 2: strictly read-only multi-provider mail accounts and triaged items

CREATE TABLE IF NOT EXISTS mail_accounts (
    id             TEXT PRIMARY KEY,
    label          TEXT NOT NULL UNIQUE,
    provider       TEXT NOT NULL CHECK (provider IN ('imap', 'ms_graph')),
    email_address  TEXT NOT NULL,
    config_json    TEXT NOT NULL DEFAULT '{}',
    secret_ref     TEXT NOT NULL,
    enabled        INTEGER NOT NULL DEFAULT 1,
    cursor_json    TEXT NOT NULL DEFAULT '{}',
    last_synced_at TEXT,
    last_error     TEXT,
    created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mail_items (
    id              TEXT PRIMARY KEY,
    account_id      TEXT NOT NULL REFERENCES mail_accounts(id) ON DELETE CASCADE,
    external_id     TEXT NOT NULL,
    internet_msg_id TEXT,
    sender          TEXT NOT NULL,
    subject         TEXT NOT NULL,
    received_at     TEXT,
    snippet         TEXT NOT NULL DEFAULT '',
    category        TEXT NOT NULL DEFAULT 'uncategorized',
    urgency         INTEGER NOT NULL DEFAULT 1 CHECK (urgency BETWEEN 1 AND 5),
    summary         TEXT NOT NULL DEFAULT '',
    action_hint     TEXT,
    dismissed       INTEGER NOT NULL DEFAULT 0,
    model_used      TEXT,
    raw_llm_json    TEXT,
    triaged_at      TEXT NOT NULL,
    UNIQUE (account_id, external_id)
);

CREATE INDEX IF NOT EXISTS idx_mail_items_received ON mail_items(dismissed, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_mail_items_category ON mail_items(category, dismissed, urgency DESC);
