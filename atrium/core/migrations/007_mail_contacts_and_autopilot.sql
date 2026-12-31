-- Atrium Phase 6: Sent-mail contact memory, thread root tracking, auto-drafting flag, and retention support.

CREATE TABLE IF NOT EXISTS mail_contacts (
    id           TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL DEFAULT 'usr_admin' REFERENCES users(id),
    account_id   TEXT NOT NULL REFERENCES mail_accounts(id) ON DELETE CASCADE,
    email        TEXT NOT NULL,
    display_name TEXT,
    sent_count   INTEGER NOT NULL DEFAULT 1,
    last_sent_at TEXT NOT NULL,
    UNIQUE (user_id, account_id, email)
);

CREATE INDEX IF NOT EXISTS idx_mail_contacts_user_email ON mail_contacts(user_id, email);

CREATE TABLE IF NOT EXISTS mail_sent_msgids (
    user_id         TEXT NOT NULL DEFAULT 'usr_admin' REFERENCES users(id),
    account_id      TEXT NOT NULL REFERENCES mail_accounts(id) ON DELETE CASCADE,
    internet_msg_id TEXT NOT NULL,
    sent_at         TEXT NOT NULL,
    PRIMARY KEY (account_id, internet_msg_id)
);

CREATE INDEX IF NOT EXISTS idx_mail_sent_msgids_user ON mail_sent_msgids(user_id, internet_msg_id);

ALTER TABLE mail_items ADD COLUMN thread_root_id TEXT;
ALTER TABLE mail_items ADD COLUMN auto_drafted INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS idx_mail_items_thread_root ON mail_items(account_id, thread_root_id);

ALTER TABLE mail_accounts ADD COLUMN contacts_synced_at TEXT;
