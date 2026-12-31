-- Reader 166. One paid description of each newly collected picture, bought at most once whatever platforms it came from: a
-- row leaves `queued` in the transaction that records the paid request (`logical`), and a request without an answer
-- stays `unknown`. `answered` waits for the plugin to write it down, and `result` stays for the next platform. A
-- skipped picture is never described later.
CREATE TABLE sticker_descriptions(
 digest TEXT PRIMARY KEY NOT NULL,event INTEGER,at INTEGER NOT NULL,
 state TEXT NOT NULL CHECK(state IN('queued','skipped','sent','answered','described','failed','unknown')),
 error TEXT,model TEXT,logical TEXT,result TEXT
);
CREATE INDEX sticker_descriptions_open ON sticker_descriptions(at) WHERE state IN('queued','sent','answered');
CREATE INDEX sticker_descriptions_event ON sticker_descriptions(event);
-- Forgetting a picture's last message while it waits to be looked at, or its answer to be written down, ends that. The
-- row stays without its message and its answer, so that what was paid for is not bought again. One still out keeps its
-- state until it ends (`Ended`).
CREATE TRIGGER forget_sticker_description AFTER UPDATE OF digest ON sticker_sources
 WHEN OLD.digest IS NOT NULL AND NEW.digest IS NULL BEGIN
 UPDATE sticker_descriptions SET event=NULL WHERE digest=OLD.digest AND event=OLD.event;
 UPDATE sticker_descriptions SET state='skipped',error='sticker_source_removed',result=NULL
 WHERE digest=OLD.digest AND state IN('queued','answered') AND NOT EXISTS(SELECT 1 FROM sticker_sources WHERE digest=OLD.digest);
END;
