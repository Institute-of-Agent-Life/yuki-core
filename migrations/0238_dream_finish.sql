-- When a plugin's Dream ended, however it ended: only a published one says when it was published.
ALTER TABLE maintenance_dream_runs ADD COLUMN finished_at TEXT;
-- One that failed before ended after what was published before it.
UPDATE maintenance_dream_runs SET finished_at=coalesce(published_at,
 (SELECT max(b.published_at) FROM maintenance_dream_runs b WHERE b.rowid<maintenance_dream_runs.rowid))
 WHERE status!='running';
CREATE TRIGGER maintenance_dream_finished AFTER UPDATE OF status ON maintenance_dream_runs
 WHEN OLD.status='running' AND NEW.status!='running' BEGIN
 UPDATE maintenance_dream_runs SET finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
 WHERE plugin=NEW.plugin AND run=NEW.run;
END;
