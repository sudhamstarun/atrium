-- Atrium Phase 4: attention-first buckets, sender metadata, deterministic rules, and safe reply drafts

-- 1. Extend mail_items with sender metadata, bulk signals, confidence, filing state, and IMAP UIDVALIDITY.
ALTER TABLE mail_items ADD COLUMN sender_email    TEXT;
ALTER TABLE mail_items ADD COLUMN sender_domain   TEXT;
ALTER TABLE mail_items ADD COLUMN is_bulk         INTEGER NOT NULL DEFAULT 0;
ALTER TABLE mail_items ADD COLUMN unsubscribe_url TEXT;
ALTER TABLE mail_items ADD COLUMN confidence      REAL NOT NULL DEFAULT 1.0;
ALTER TABLE mail_items ADD COLUMN rule_id         TEXT;
ALTER TABLE mail_items ADD COLUMN filing_status   TEXT NOT NULL DEFAULT 'pending';
ALTER TABLE mail_items ADD COLUMN filed_at        TEXT;
ALTER TABLE mail_items ADD COLUMN filing_error    TEXT;
ALTER TABLE mail_items ADD COLUMN uidvalidity     INTEGER;

-- 2. Remap legacy Phase 2 categories to the 5 attention-first buckets.
UPDATE mail_items SET category = 'needs_attention'
WHERE category IN ('urgent', 'action_needed', 'uncategorized');

UPDATE mail_items SET category = 'paper_trail'
WHERE category IN ('finance', 'deliveries');

UPDATE mail_items SET category = 'reading'
WHERE category = 'subscriptions';

-- 'noise' stays 'noise'.

-- 3. Backfill normalized sender_email / sender_domain from existing sender strings.
UPDATE mail_items
SET sender_email = lower(trim(
    CASE
        WHEN instr(sender, '<') > 0 AND instr(sender, '>') > instr(sender, '<')
            THEN substr(sender, instr(sender, '<') + 1, instr(sender, '>') - instr(sender, '<') - 1)
        ELSE sender
    END
))
WHERE sender_email IS NULL AND instr(sender, '@') > 0;

UPDATE mail_items
SET sender_domain = lower(trim(substr(sender_email, instr(sender_email, '@') + 1)))
WHERE sender_domain IS NULL AND sender_email IS NOT NULL AND instr(sender_email, '@') > 0;

-- 4. Deterministic pre-LLM sender/subject rules.
CREATE TABLE IF NOT EXISTS mail_rules (
    id         TEXT PRIMARY KEY,
    match_type TEXT NOT NULL CHECK (match_type IN ('sender_email', 'sender_domain', 'subject_contains')),
    pattern    TEXT NOT NULL,
    category   TEXT NOT NULL CHECK (category IN ('needs_attention', 'security_otp', 'paper_trail', 'reading', 'noise')),
    source     TEXT NOT NULL DEFAULT 'manual',
    enabled    INTEGER NOT NULL DEFAULT 1,
    hit_count  INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (match_type, pattern)
);

-- 5. Safe local-first reply drafts (pushed to Gmail/Outlook Drafts only, never sent).
CREATE TABLE IF NOT EXISTS mail_drafts (
    id                TEXT PRIMARY KEY,
    item_id           TEXT NOT NULL REFERENCES mail_items(id) ON DELETE CASCADE,
    account_id        TEXT NOT NULL REFERENCES mail_accounts(id) ON DELETE CASCADE,
    to_address        TEXT NOT NULL,
    subject           TEXT NOT NULL,
    body_text         TEXT NOT NULL,
    instructions      TEXT,
    model_used        TEXT,
    status            TEXT NOT NULL DEFAULT 'local' CHECK (status IN ('local', 'pushed', 'failed')),
    provider_draft_id TEXT,
    error             TEXT,
    created_at        TEXT NOT NULL,
    pushed_at         TEXT
);

CREATE INDEX IF NOT EXISTS idx_mail_items_filing ON mail_items(filing_status, category, received_at);
CREATE INDEX IF NOT EXISTS idx_mail_items_sender ON mail_items(sender_email, category);
CREATE INDEX IF NOT EXISTS idx_mail_drafts_item ON mail_drafts(item_id, created_at DESC);
