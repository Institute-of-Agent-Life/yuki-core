-- Reader 191. A drawing goes with what asked for it whichever way that was forgotten: a message, a mention, a plugin
-- session or a memory (privacy::source::execution_erased). What another execution was told of it goes too.
DROP TRIGGER erase_drawing_source;
DROP TRIGGER doom_drawing_files;
DROP TRIGGER doom_mentioned_drawing_files;
DROP TRIGGER doom_session_drawing_files;
CREATE VIEW forgotten_drawings AS SELECT execution FROM drawings WHERE 0;
CREATE TRIGGER forget_drawings INSTEAD OF INSERT ON forgotten_drawings BEGIN
 UPDATE drawings SET result=json_object('error','source_unavailable','message','') WHERE state!='running' AND execution=NEW.execution;
 UPDATE drawing_files SET doomed=1 WHERE run IN(SELECT id FROM drawings WHERE execution=NEW.execution);
 UPDATE media_versions SET digest=NULL,filename='erased',mime='application/octet-stream'
  WHERE id IN(SELECT i.version FROM drawing_images i JOIN drawings d ON d.id=i.run WHERE d.execution=NEW.execution);
 UPDATE operations SET result='{"erased":true}' WHERE result IS NOT NULL
  AND (namespace,operation_id) IN(SELECT v.execution,v.operation FROM drawing_views v JOIN drawings d ON d.id=v.run WHERE d.execution=NEW.execution);
 UPDATE model_tool_intents SET paired_receipt='{"erased":true}' WHERE paired_receipt IS NOT NULL
  AND (execution,operation_id) IN(SELECT v.execution,v.operation FROM drawing_views v JOIN drawings d ON d.id=v.run WHERE d.execution=NEW.execution);
END;
CREATE TRIGGER forget_drawing_source AFTER INSERT ON invalidated_sources BEGIN
 INSERT INTO forgotten_drawings SELECT d.execution FROM drawings d JOIN executions x ON x.id=d.execution WHERE x.source=NEW.source
  UNION SELECT d.execution FROM drawings d JOIN main_dependencies m ON m.execution=d.execution WHERE m.event=NEW.source;
END;
CREATE TRIGGER forget_drawing_mention AFTER INSERT ON participation_mention_redactions BEGIN
 INSERT INTO forgotten_drawings VALUES(NEW.execution);
END;
CREATE TRIGGER forget_drawing_session AFTER INSERT ON plugin_session_redactions BEGIN
 INSERT INTO forgotten_drawings VALUES(NEW.execution);
END;
CREATE TRIGGER forget_drawing_memory AFTER INSERT ON memory_read_redactions BEGIN
 INSERT INTO forgotten_drawings VALUES(NEW.execution);
END;
-- `drawing_files` names the one file each picture really has, and, with a leading dot, the file it is written to first.
DROP INDEX drawing_files_doomed;
CREATE INDEX drawing_files_leaving ON drawing_files(run,name) WHERE doomed OR substr(name,1,1)='.';

-- What a sender and a group had described within the last minute, by a number that is theirs only while the Host runs.
-- It names no person, message or picture, and forgetting does not give the money back.
CREATE TABLE sticker_description_limits(at INTEGER NOT NULL,sender TEXT NOT NULL,place TEXT);
-- Which time the picture waits, so that the end of an earlier one settles nothing of this one, and whether this time was
-- counted in the limits already: looking again for a picture that could not be reached is still the same request.
ALTER TABLE sticker_descriptions ADD COLUMN round INTEGER NOT NULL DEFAULT 1;
ALTER TABLE sticker_descriptions ADD COLUMN allowed INTEGER NOT NULL DEFAULT 0 CHECK(allowed IN(0,1));
-- A picture's last message was forgotten while its request was out: that answer is for nobody, whoever sends the
-- picture next (`Ended`).
DROP TRIGGER forget_sticker_description;
CREATE TRIGGER forget_sticker_description AFTER UPDATE OF digest ON sticker_sources
 WHEN OLD.digest IS NOT NULL AND NEW.digest IS NULL BEGIN
 UPDATE sticker_descriptions SET event=NULL WHERE digest=OLD.digest AND event=OLD.event;
 UPDATE sticker_descriptions SET state=CASE state WHEN 'sent' THEN 'sent' ELSE 'skipped' END,error='sticker_source_removed',result=NULL
 WHERE digest=OLD.digest AND state IN('queued','sent','answered') AND NOT EXISTS(SELECT 1 FROM sticker_sources WHERE digest=OLD.digest);
END;
