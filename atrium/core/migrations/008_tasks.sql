-- Atrium Pillar #2: Provider-agnostic Tasks accounts, projects, and cached items.

CREATE TABLE IF NOT EXISTS task_accounts (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL DEFAULT 'usr_admin' REFERENCES users(id),
    label          TEXT NOT NULL,
    provider       TEXT NOT NULL CHECK (length(trim(provider)) > 0),
    secret_ref     TEXT NOT NULL,
    config_json    TEXT NOT NULL DEFAULT '{}',
    enabled        INTEGER NOT NULL DEFAULT 1,
    last_synced_at TEXT,
    last_error     TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    UNIQUE (user_id, label)
);

CREATE INDEX IF NOT EXISTS idx_task_accounts_user ON task_accounts(user_id, enabled);

CREATE TABLE IF NOT EXISTS task_projects (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL DEFAULT 'usr_admin' REFERENCES users(id),
    account_id  TEXT NOT NULL REFERENCES task_accounts(id) ON DELETE CASCADE,
    external_id TEXT NOT NULL,
    name        TEXT NOT NULL,
    color       TEXT,
    closed      INTEGER NOT NULL DEFAULT 0,
    sort_order  INTEGER NOT NULL DEFAULT 0,
    synced_at   TEXT NOT NULL,
    UNIQUE (account_id, external_id)
);

CREATE INDEX IF NOT EXISTS idx_task_projects_user ON task_projects(user_id, account_id, sort_order);

CREATE TABLE IF NOT EXISTS task_items (
    id                  TEXT PRIMARY KEY,
    user_id             TEXT NOT NULL DEFAULT 'usr_admin' REFERENCES users(id),
    account_id          TEXT NOT NULL REFERENCES task_accounts(id) ON DELETE CASCADE,
    project_id          TEXT REFERENCES task_projects(id) ON DELETE SET NULL,
    external_id         TEXT NOT NULL,
    external_project_id TEXT NOT NULL,
    title               TEXT NOT NULL,
    content             TEXT NOT NULL DEFAULT '',
    priority            TEXT NOT NULL DEFAULT 'low' CHECK (priority IN ('high', 'medium', 'low')),
    raw_priority        INTEGER NOT NULL DEFAULT 0,
    status              TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'completed')),
    due_at              TEXT,
    start_at            TEXT,
    is_all_day          INTEGER NOT NULL DEFAULT 0,
    timezone            TEXT,
    tags_json           TEXT NOT NULL DEFAULT '[]',
    items_json          TEXT NOT NULL DEFAULT '[]',
    sort_order          INTEGER NOT NULL DEFAULT 0,
    completed_at        TEXT,
    synced_at           TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (account_id, external_id)
);

CREATE INDEX IF NOT EXISTS idx_task_items_user_status_due ON task_items(user_id, status, due_at);
CREATE INDEX IF NOT EXISTS idx_task_items_account_status ON task_items(account_id, status);
