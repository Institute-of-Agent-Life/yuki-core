-- Reader 64. Code composition is retired (upstream #717 and 0167). Only composition used the
-- per-parent child ordinal, the engine call per feed and the one-child-per-operation uniqueness, so
-- code_children loses them; every row stays as an original fact, and so do the generic operations
-- parent/ordinal and the privacy trigger, which is recreated verbatim around the rebuild.
DROP TRIGGER erase_code_sources;
CREATE TABLE code_children_retired(handle TEXT NOT NULL REFERENCES code_parents(handle),ordinal INTEGER NOT NULL,execution TEXT NOT NULL,operation TEXT NOT NULL,
 feed_index INTEGER NOT NULL,engine_call_id TEXT NOT NULL,snapshot TEXT NOT NULL,checkpoint INTEGER NOT NULL,
 admitted_at INTEGER NOT NULL,entered_at INTEGER,entered_generation TEXT,receipt TEXT,fed_snapshot TEXT,fed_checkpoint INTEGER,fed_feed_index INTEGER,
 FOREIGN KEY(execution,operation) REFERENCES operations(namespace,operation_id));
INSERT INTO code_children_retired SELECT * FROM code_children ORDER BY rowid;
DROP TABLE code_children;
ALTER TABLE code_children_retired RENAME TO code_children;
CREATE TRIGGER erase_code_sources AFTER INSERT ON invalidated_sources BEGIN
 UPDATE code_parents SET snapshot=NULL,closed=1 WHERE execution IN(SELECT id FROM executions WHERE source=NEW.source UNION SELECT execution FROM main_dependencies WHERE event=NEW.source);
 UPDATE code_snapshots SET bytes=NULL WHERE handle IN(SELECT handle FROM code_parents WHERE execution IN(SELECT id FROM executions WHERE source=NEW.source UNION SELECT execution FROM main_dependencies WHERE event=NEW.source));
 DELETE FROM code_snapshot_chunks WHERE handle IN(SELECT handle FROM code_parents WHERE execution IN(SELECT id FROM executions WHERE source=NEW.source UNION SELECT execution FROM main_dependencies WHERE event=NEW.source));
 UPDATE code_children SET receipt=NULL WHERE handle IN(SELECT handle FROM code_parents WHERE execution IN(SELECT id FROM executions WHERE source=NEW.source UNION SELECT execution FROM main_dependencies WHERE event=NEW.source));
END;
