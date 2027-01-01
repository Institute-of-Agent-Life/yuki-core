-- Earlier receipts have no reliable timestamp. Leave those unknown.
ALTER TABLE work_activities ADD COLUMN occurred_at TEXT;
DROP TRIGGER retain_work_receipt;
CREATE TRIGGER retain_work_receipt AFTER UPDATE OF state ON operations
WHEN NEW.state!=OLD.state AND NEW.state!='intent' BEGIN
 INSERT OR IGNORE INTO work_activities(work,execution,kind,ref,occurred_at)
 SELECT r.work,NEW.namespace,NEW.state,NEW.operation_id,strftime('%Y-%m-%dT%H:%M:%fZ','now')
 FROM work_runs r WHERE r.execution=NEW.namespace;
END;
CREATE INDEX work_activity_time ON work_activities(work,occurred_at DESC);
