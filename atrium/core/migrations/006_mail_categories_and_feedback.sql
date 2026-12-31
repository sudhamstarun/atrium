-- Atrium Mail Tagging & Auto-Learn Polish:
-- 1. Expand mail_rules categories to include finance, deliveries, jobs (preserving legacy paper_trail).
-- 2. Track filed_label on mail_items to detect user drag-and-drop moves in Apple Mail & Outlook.

PRAGMA foreign_keys = OFF;

ALTER TABLE mail_items ADD COLUMN filed_label TEXT;

CREATE TABLE mail_rules_v6 (
    id         TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL DEFAULT 'usr_admin' REFERENCES users(id),
    match_type TEXT NOT NULL CHECK (match_type IN ('sender_email', 'sender_domain', 'subject_contains')),
    pattern    TEXT NOT NULL,
    category   TEXT NOT NULL CHECK (
        category IN (
            'needs_attention',
            'security_otp',
            'finance',
            'deliveries',
            'jobs',
            'reading',
            'noise',
            'paper_trail'
        )
    ),
    source     TEXT NOT NULL DEFAULT 'manual',
    enabled    INTEGER NOT NULL DEFAULT 1,
    hit_count  INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (user_id, match_type, pattern)
);

INSERT INTO mail_rules_v6 (
    id, user_id, match_type, pattern, category, source, enabled, hit_count, created_at
)
SELECT
    id, user_id, match_type, pattern, category, source, enabled, hit_count, created_at
FROM mail_rules;

DROP TABLE mail_rules;
ALTER TABLE mail_rules_v6 RENAME TO mail_rules;

CREATE INDEX IF NOT EXISTS idx_mail_rules_user ON mail_rules(user_id, match_type);

PRAGMA foreign_keys = ON;
