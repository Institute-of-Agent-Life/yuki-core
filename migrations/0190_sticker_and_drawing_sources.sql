-- Reader 190. What a late receipt and a late forgetting still have to reach.
-- The outcome of a sticker's own send is the sticker's, also when its receipt comes after it was given up as unknown.
CREATE TRIGGER settle_sticker_image AFTER UPDATE OF state ON operations WHEN NEW.state IN('confirmed','failed') BEGIN
 UPDATE operations SET state=NEW.state,result=json_object('error',NULL,'operation_id',NEW.operation_id) WHERE namespace=NEW.namespace AND state='unknown'
  AND operation_id IN(SELECT child FROM social_images WHERE namespace=NEW.namespace AND delivery=NEW.operation_id AND state='unknown');
 UPDATE social_images SET state=NEW.state,error=NULL WHERE namespace=NEW.namespace AND delivery=NEW.operation_id AND state='unknown';
END;
-- The names a drawing may have in the workspace, noted before anything is written there, with the digest of what is
-- written. A forgotten source dooms them, whether the drawing ended, was cut off, or is still being kept. The Host
-- removes a doomed file while it is still the drawing, and then its row.
CREATE TABLE drawing_files(
 run TEXT NOT NULL REFERENCES drawings(id),name TEXT NOT NULL,digest TEXT NOT NULL,doomed INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(run,name)
);
CREATE INDEX drawing_files_doomed ON drawing_files(run) WHERE doomed;
CREATE TRIGGER doom_drawing_files AFTER INSERT ON invalidated_sources BEGIN
 UPDATE drawing_files SET doomed=1 WHERE run IN(SELECT id FROM drawings WHERE execution IN(
  SELECT id FROM executions WHERE source=NEW.source UNION SELECT execution FROM main_dependencies WHERE event=NEW.source));
END;
CREATE TRIGGER doom_mentioned_drawing_files AFTER INSERT ON participation_mention_redactions BEGIN
 UPDATE drawing_files SET doomed=1 WHERE run IN(SELECT id FROM drawings WHERE execution=NEW.execution);
END;
CREATE TRIGGER doom_session_drawing_files AFTER INSERT ON plugin_session_redactions BEGIN
 UPDATE drawing_files SET doomed=1 WHERE run IN(SELECT id FROM drawings WHERE execution=NEW.execution);
END;
