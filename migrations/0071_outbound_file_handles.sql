-- Reader 71. A QQ group file upload returns no message ID; the file_id it returns stays on the
-- original outbound record, which a later quote of that file names.
ALTER TABLE social_outbound ADD COLUMN file_id TEXT;
