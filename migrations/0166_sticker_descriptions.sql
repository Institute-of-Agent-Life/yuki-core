-- Reader 166. One paid description of each newly collected sticker, bought at most once: a row leaves `queued` before
-- its request leaves, and a request without an answer stays `unknown`. `answered` is paid for and waits for the plugin
-- to write it down. A skipped sticker is never described later.
CREATE TABLE sticker_descriptions(
 platform TEXT NOT NULL,digest TEXT NOT NULL,event INTEGER NOT NULL,at INTEGER NOT NULL,
 state TEXT NOT NULL CHECK(state IN('queued','skipped','sent','answered','described','failed','unknown')),
 error TEXT,model TEXT,usage TEXT,result TEXT,PRIMARY KEY(platform,digest)
);
CREATE INDEX sticker_descriptions_open ON sticker_descriptions(at) WHERE state IN('queued','sent','answered');
CREATE INDEX sticker_descriptions_event ON sticker_descriptions(event);
-- A message forgotten before its sticker was looked at takes the request with it.
CREATE TRIGGER forget_sticker_description AFTER INSERT ON invalidated_sources BEGIN
 UPDATE sticker_descriptions SET state='skipped',error='sticker_source_removed' WHERE event=NEW.source AND state='queued';
END;
