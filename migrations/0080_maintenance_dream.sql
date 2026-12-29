-- Reader 80. Publish against a write-order watermark, not an episode date
-- or the fact number (which never advances for a correction or retraction).
CREATE TABLE memory_fact_state_events(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 fact TEXT NOT NULL REFERENCES memory_facts(id),
 revision INTEGER NOT NULL,
 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
INSERT INTO memory_fact_state_events(fact,revision,created_at)
 SELECT fact,revision,created_at FROM memory_versions ORDER BY julianday(created_at),rowid;
CREATE TRIGGER dream_fact_created AFTER INSERT ON memory_facts BEGIN
 INSERT INTO memory_fact_state_events(fact,revision) VALUES(NEW.id,NEW.revision);
END;
CREATE TRIGGER dream_fact_changed AFTER UPDATE OF revision,status ON memory_facts
 WHEN OLD.revision<>NEW.revision OR OLD.status<>NEW.status BEGIN
 INSERT INTO memory_fact_state_events(fact,revision) VALUES(NEW.id,NEW.revision);
END;

ALTER TABLE memory_dream_runs ADD COLUMN published_state_event_id INTEGER;
ALTER TABLE memory_dream_runs ADD COLUMN published_at TEXT;
UPDATE memory_dream_runs SET published_at=completed_at,published_state_event_id=(
 SELECT coalesce(max(id),0) FROM memory_fact_state_events
 WHERE julianday(created_at)<=julianday(memory_dream_runs.completed_at))
 WHERE id=(SELECT id FROM memory_dream_runs WHERE status IN ('completed','partial_failed')
 AND completed_at IS NOT NULL ORDER BY completed_at DESC,id DESC LIMIT 1);
CREATE INDEX ix_memory_dream_runs_published_state_event_id ON memory_dream_runs(published_state_event_id);
CREATE INDEX ix_memory_dream_runs_published_at ON memory_dream_runs(published_at);
CREATE TRIGGER dream_operator_published AFTER UPDATE OF status ON memory_dream_runs
 WHEN OLD.status='running' AND NEW.status IN ('completed','partial_failed') BEGIN
 UPDATE memory_dream_runs SET published_at=NEW.completed_at,
 published_state_event_id=(SELECT coalesce(max(id),0) FROM memory_fact_state_events)
 WHERE id=NEW.id;
END;

-- A plugin cannot advance the operator's all-audiences watermark.
CREATE TABLE maintenance_dream_runs(
 plugin TEXT NOT NULL, revision TEXT NOT NULL, scope TEXT NOT NULL, run TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'running' CHECK(status IN ('running','completed','partial_failed','failed')),
 operations TEXT NOT NULL DEFAULT '[]',
 published_state_event_id INTEGER, published_at TEXT,
 rolled_back INTEGER NOT NULL DEFAULT 0 CHECK(rolled_back IN (0,1)),
 PRIMARY KEY(plugin,run),
 FOREIGN KEY(plugin,revision) REFERENCES host_maintenance(plugin,revision)
);
CREATE UNIQUE INDEX maintenance_dream_running ON maintenance_dream_runs(plugin,revision,scope)
 WHERE status='running';
CREATE TRIGGER maintenance_dream_published AFTER UPDATE OF status ON maintenance_dream_runs
 WHEN OLD.status='running' AND NEW.status IN ('completed','partial_failed') BEGIN
 UPDATE maintenance_dream_runs SET published_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),
 published_state_event_id=(SELECT coalesce(max(id),0) FROM memory_fact_state_events)
 WHERE plugin=NEW.plugin AND run=NEW.run;
END;
CREATE TABLE maintenance_dream_operations(
 plugin TEXT NOT NULL, run TEXT NOT NULL, operation TEXT NOT NULL,
 rolled_back INTEGER NOT NULL DEFAULT 0 CHECK(rolled_back IN (0,1)),
 PRIMARY KEY(plugin,operation),
 FOREIGN KEY(plugin,run) REFERENCES maintenance_dream_runs(plugin,run),
 FOREIGN KEY(plugin,operation) REFERENCES maintenance_apply(plugin,operation)
);
CREATE TABLE maintenance_dream_facts(
 plugin TEXT NOT NULL, operation TEXT NOT NULL,
 fact TEXT PRIMARY KEY NOT NULL REFERENCES memory_facts(id), proof TEXT NOT NULL,
 FOREIGN KEY(plugin,operation) REFERENCES maintenance_dream_operations(plugin,operation)
);
