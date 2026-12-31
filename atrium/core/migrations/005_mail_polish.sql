-- Atrium Phase 4/5 Mail Polish: full body storage, Reply-To/To/Cc/attachments/web_link,
-- per-account filing_mode override, and per-user reply style guide.

ALTER TABLE mail_items ADD COLUMN body_text        TEXT NOT NULL DEFAULT '';
ALTER TABLE mail_items ADD COLUMN reply_to         TEXT;
ALTER TABLE mail_items ADD COLUMN to_addresses     TEXT;
ALTER TABLE mail_items ADD COLUMN cc_addresses     TEXT;
ALTER TABLE mail_items ADD COLUMN web_link         TEXT;
ALTER TABLE mail_items ADD COLUMN has_attachments  INTEGER NOT NULL DEFAULT 0;
ALTER TABLE mail_items ADD COLUMN attachments_json TEXT;

ALTER TABLE mail_accounts ADD COLUMN filing_mode TEXT
    CHECK (filing_mode IS NULL OR filing_mode IN ('shadow', 'label_only', 'auto_file'));

ALTER TABLE users ADD COLUMN mail_style_md TEXT;
