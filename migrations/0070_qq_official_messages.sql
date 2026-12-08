-- Reader 70, from upstream 0157. A QQ official Bot's message positions (REFIDX_, the passive msg_id
-- and msg_seq, inbound anchors) are keyed by the receiving SELF stage, upstream's presence, and the
-- platform message ID, so equal IDs of two Bots never meet. Nothing is backfilled: no OneBot event
-- gains an official ID, and only an official Bot's stage may hold a row.
CREATE TABLE qq_official_messages(
 stage TEXT NOT NULL REFERENCES assignments(id) ON DELETE RESTRICT,
 message_id TEXT NOT NULL,
 chat_kind TEXT NOT NULL,
 chat_id TEXT NOT NULL,
 direction TEXT NOT NULL,
 ref_idx TEXT,
 reply_to TEXT,
 msg_seq INTEGER,
 created_at INTEGER NOT NULL,
 PRIMARY KEY(stage,message_id));
CREATE INDEX qq_official_messages_ref ON qq_official_messages(stage,ref_idx) WHERE ref_idx IS NOT NULL;
CREATE INDEX qq_official_messages_reply ON qq_official_messages(stage,reply_to,msg_seq) WHERE reply_to IS NOT NULL;
CREATE INDEX qq_official_messages_inbound ON qq_official_messages(stage,chat_kind,chat_id,created_at) WHERE direction='inbound';
CREATE TRIGGER qq_official_messages_receiver BEFORE INSERT ON qq_official_messages
WHEN NOT EXISTS(SELECT 1 FROM assignments s JOIN accounts a ON a.id=s.account_id
  WHERE s.id=NEW.stage AND s.kind='self' AND a.platform='qq_official')
BEGIN SELECT RAISE(ABORT,'an official message position needs an official Bot stage'); END;
CREATE TRIGGER qq_official_messages_receiver_moved BEFORE UPDATE OF stage ON qq_official_messages
WHEN NOT EXISTS(SELECT 1 FROM assignments s JOIN accounts a ON a.id=s.account_id
  WHERE s.id=NEW.stage AND s.kind='self' AND a.platform='qq_official')
BEGIN SELECT RAISE(ABORT,'an official message position needs an official Bot stage'); END;
