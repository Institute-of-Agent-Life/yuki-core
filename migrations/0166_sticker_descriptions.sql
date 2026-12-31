-- Reader 166. One paid description of each newly collected picture, bought at most once whatever platforms it came from: a
-- row leaves `queued` in the transaction that records the paid request (`logical`), and a request without an answer
-- stays `unknown`. `answered` waits for the plugin to write it down, and `result` stays for the next platform while a
-- message has the picture. A skipped picture is never described later.
CREATE TABLE sticker_descriptions(
 digest TEXT PRIMARY KEY,event INTEGER NOT NULL,at INTEGER NOT NULL,
 state TEXT NOT NULL CHECK(state IN('queued','skipped','sent','answered','described','failed','unknown')),
 error TEXT,model TEXT,logical TEXT,result TEXT
);
CREATE INDEX sticker_descriptions_open ON sticker_descriptions(at) WHERE state IN('queued','sent','answered');
CREATE INDEX sticker_descriptions_event ON sticker_descriptions(event);
-- With the last message that has the picture goes what was said of it. One not yet looked at is not bought; a request
-- that is out keeps its row, so that it is not bought again, and its late answer finds no message and is dropped.
CREATE TRIGGER forget_sticker_description AFTER UPDATE OF state ON sticker_sources
 WHEN NEW.state='erased' AND NEW.digest IS NOT NULL
 AND NOT EXISTS(SELECT 1 FROM sticker_sources WHERE digest=NEW.digest AND state IN('queued','collected')) BEGIN
 UPDATE sticker_descriptions SET state='skipped',error='sticker_source_removed' WHERE digest=NEW.digest AND state='queued';
 DELETE FROM sticker_descriptions WHERE digest=NEW.digest AND state IN('answered','described','failed');
END;
CREATE TRIGGER end_sticker_source AFTER UPDATE OF state ON sticker_sources
 WHEN NEW.state='erased' AND NOT NEW.release AND NEW.digest IS NOT NULL BEGIN
 UPDATE sticker_sources SET digest=NULL WHERE event=NEW.event AND slot=NEW.slot;
END;
