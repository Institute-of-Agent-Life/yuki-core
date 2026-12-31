-- What each forget took out of a message that stays: which of its mentions, by their order, and the account
-- stages whose numbers left its text. The message keeps no trace of whom they named, so a redelivery is cleaned
-- by this row and not by who holds a number when it arrives.
CREATE TABLE mention_cleanups(
 event INTEGER NOT NULL REFERENCES events(id),
 watermark INTEGER NOT NULL REFERENCES person_forgets(watermark),
 mentions TEXT NOT NULL CHECK(json_type(mentions)='array'),
 stages TEXT NOT NULL CHECK(json_type(stages)='array'),
 PRIMARY KEY(event,watermark));
CREATE INDEX mention_cleanups_watermark ON mention_cleanups(watermark,event);
-- Earlier readers left the mentions of a forgotten person as they were sent. The next start cleans them with the
-- code a new forget runs, one forget to a transaction, before anything can read them.
CREATE TABLE mention_cleanups_due(watermark INTEGER PRIMARY KEY REFERENCES person_forgets(watermark));
INSERT INTO mention_cleanups_due SELECT watermark FROM person_forgets;
DROP VIEW participation_erased_mentions;
DROP VIEW event_person_mentions;
CREATE VIEW participation_erased_mentions AS SELECT event,watermark FROM mention_cleanups;

-- When a message of Yuki's was composed: a number in it is whoever held it then, not when the platform confirmed it.
ALTER TABLE social_parts ADD COLUMN planned_at INTEGER;
CREATE TRIGGER social_part_planned AFTER INSERT ON social_parts WHEN NEW.planned_at IS NULL BEGIN
 UPDATE social_parts SET planned_at=CAST(unixepoch('subsec')*1000 AS INTEGER)
 WHERE namespace=NEW.namespace AND operation_id=NEW.operation_id AND ordinal=NEW.ordinal;
END;

-- A batch withdrawn before it was ever sent gives its other messages back to the queue. One that was sent may
-- have been paid for, so none of its messages is asked about again.
CREATE TRIGGER extraction_withdrawn AFTER UPDATE OF state ON extraction_batches
 WHEN NEW.state='invalid' AND OLD.state<>'invalid' BEGIN
 UPDATE extraction_events SET state='erased' WHERE batch=NEW.id AND state='reserved' AND (
  EXISTS(SELECT 1 FROM model_attempts a WHERE a.logical=NEW.logical)
  OR EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=extraction_events.event));
 UPDATE extraction_events SET state='queued',batch=NULL WHERE batch=NEW.id AND state='reserved';
 UPDATE extraction_sources SET subjects=NULL WHERE batch=NEW.id;
END;
DROP TRIGGER erase_extract;
CREATE TRIGGER erase_extract AFTER INSERT ON invalidated_sources BEGIN
 UPDATE extraction_events SET state='erased' WHERE event=NEW.source;
 UPDATE extraction_batches SET state='invalid',diagnostic='selected_source_erased',task='{}'
 WHERE execution IN(SELECT execution FROM main_dependencies WHERE event=NEW.source)
  OR id IN(SELECT batch FROM extraction_sources WHERE event=NEW.source);
END;
