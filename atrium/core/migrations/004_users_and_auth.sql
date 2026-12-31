-- Atrium Phase 5: multi-user identity, Passkeys (WebAuthn), hashed sessions,
-- invite-only onboarding/recovery, scoped PATs, and row-level user_id tenancy.

PRAGMA foreign_keys = OFF;

-- 1. Core identity & auth tables (zero raw tokens stored in SQLite).
CREATE TABLE IF NOT EXISTS users (
    id           TEXT PRIMARY KEY,
    slug         TEXT NOT NULL UNIQUE,
    email        TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    role         TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member')),
    active       INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL
);

INSERT OR IGNORE INTO users (id, slug, email, display_name, role, active, created_at)
VALUES (
    'usr_admin',
    'admin',
    'admin@example.com',
    'Admin',
    'admin',
    1,
    strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
);

CREATE TABLE IF NOT EXISTS passkeys (
    id              TEXT PRIMARY KEY,
    user_id         TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    credential_id   TEXT NOT NULL UNIQUE,
    public_key      BLOB NOT NULL,
    sign_count      INTEGER NOT NULL DEFAULT 0,
    transports_json TEXT,
    device_name     TEXT NOT NULL DEFAULT 'Passkey',
    aaguid          TEXT,
    created_at      TEXT NOT NULL,
    last_used_at    TEXT
);

CREATE TABLE IF NOT EXISTS webauthn_challenges (
    id          TEXT PRIMARY KEY,
    challenge   TEXT NOT NULL UNIQUE,
    purpose     TEXT NOT NULL CHECK (purpose IN ('register', 'login')),
    user_id     TEXT REFERENCES users(id) ON DELETE CASCADE,
    invite_id   TEXT,
    expires_at  TEXT NOT NULL,
    consumed_at TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id           TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash   TEXT NOT NULL UNIQUE,
    user_agent   TEXT,
    created_at   TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    revoked_at   TEXT
);

CREATE TABLE IF NOT EXISTS user_invites (
    id             TEXT PRIMARY KEY,
    token_hash     TEXT NOT NULL UNIQUE,
    email          TEXT NOT NULL,
    slug           TEXT NOT NULL,
    display_name   TEXT NOT NULL,
    role           TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member')),
    target_user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
    created_by     TEXT REFERENCES users(id) ON DELETE SET NULL,
    expires_at     TEXT NOT NULL,
    consumed_at    TEXT,
    created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_tokens (
    id           TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name         TEXT NOT NULL,
    token_prefix TEXT NOT NULL,
    token_hash   TEXT NOT NULL UNIQUE,
    scopes_json  TEXT NOT NULL,
    expires_at   TEXT,
    revoked_at   TEXT,
    last_used_at TEXT,
    created_at   TEXT NOT NULL
);

-- 2. Add user_id to existing personal tables (backfills all legacy rows to 'usr_admin').
ALTER TABLE conversations ADD COLUMN user_id TEXT NOT NULL DEFAULT 'usr_admin' REFERENCES users(id);
ALTER TABLE mail_items    ADD COLUMN user_id TEXT NOT NULL DEFAULT 'usr_admin' REFERENCES users(id);
ALTER TABLE mail_drafts   ADD COLUMN user_id TEXT NOT NULL DEFAULT 'usr_admin' REFERENCES users(id);
ALTER TABLE approvals     ADD COLUMN user_id TEXT NOT NULL DEFAULT 'usr_admin' REFERENCES users(id);
ALTER TABLE jobs          ADD COLUMN user_id TEXT NOT NULL DEFAULT 'usr_admin' REFERENCES users(id);
ALTER TABLE audit_log     ADD COLUMN user_id TEXT NOT NULL DEFAULT 'usr_admin' REFERENCES users(id);

-- 3. Rebuild mail_accounts with per-user UNIQUE(user_id, label) preserving all rows & FK links.
CREATE TABLE mail_accounts_new (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL DEFAULT 'usr_admin' REFERENCES users(id),
    label          TEXT NOT NULL,
    provider       TEXT NOT NULL CHECK (provider IN ('imap', 'ms_graph')),
    email_address  TEXT NOT NULL,
    config_json    TEXT NOT NULL DEFAULT '{}',
    secret_ref     TEXT NOT NULL,
    enabled        INTEGER NOT NULL DEFAULT 1,
    cursor_json    TEXT NOT NULL DEFAULT '{}',
    last_synced_at TEXT,
    last_error     TEXT,
    created_at     TEXT NOT NULL,
    UNIQUE (user_id, label)
);
INSERT INTO mail_accounts_new (
    id, user_id, label, provider, email_address, config_json, secret_ref,
    enabled, cursor_json, last_synced_at, last_error, created_at
)
SELECT
    id, 'usr_admin', label, provider, email_address, config_json, secret_ref,
    enabled, cursor_json, last_synced_at, last_error, created_at
FROM mail_accounts;
DROP TABLE mail_accounts;
ALTER TABLE mail_accounts_new RENAME TO mail_accounts;

-- 4. Rebuild mail_rules with per-user UNIQUE(user_id, match_type, pattern).
CREATE TABLE mail_rules_new (
    id         TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL DEFAULT 'usr_admin' REFERENCES users(id),
    match_type TEXT NOT NULL CHECK (match_type IN ('sender_email', 'sender_domain', 'subject_contains')),
    pattern    TEXT NOT NULL,
    category   TEXT NOT NULL CHECK (category IN ('needs_attention', 'security_otp', 'paper_trail', 'reading', 'noise')),
    source     TEXT NOT NULL DEFAULT 'manual',
    enabled    INTEGER NOT NULL DEFAULT 1,
    hit_count  INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (user_id, match_type, pattern)
);
INSERT INTO mail_rules_new (
    id, user_id, match_type, pattern, category, source, enabled, hit_count, created_at
)
SELECT
    id, 'usr_admin', match_type, pattern, category, source, enabled, hit_count, created_at
FROM mail_rules;
DROP TABLE mail_rules;
ALTER TABLE mail_rules_new RENAME TO mail_rules;

-- 5. Row-level tenancy indexes.
CREATE INDEX IF NOT EXISTS idx_conversations_user ON conversations(user_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_mail_accounts_user ON mail_accounts(user_id, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_mail_items_user    ON mail_items(user_id, dismissed, urgency DESC);
CREATE INDEX IF NOT EXISTS idx_mail_rules_user    ON mail_rules(user_id, match_type);
CREATE INDEX IF NOT EXISTS idx_mail_drafts_user   ON mail_drafts(user_id, item_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_approvals_user     ON approvals(user_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_user          ON jobs(user_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_user         ON audit_log(user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_passkeys_user      ON passkeys(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_user      ON sessions(user_id, revoked_at, expires_at);
CREATE INDEX IF NOT EXISTS idx_user_tokens_user   ON user_tokens(user_id, revoked_at);

PRAGMA foreign_keys = ON;
