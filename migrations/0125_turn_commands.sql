-- A command needs no Work: without one it belongs to its original execution. The launch keeps what becomes of
-- the run when its Work finishes, and the exit the Manager reported.
PRAGMA defer_foreign_keys=ON;
PRAGMA legacy_alter_table=ON;
DROP TRIGGER erase_terminal_run;
CREATE TABLE turn_terminal_calls (
 handle TEXT PRIMARY KEY REFERENCES host_calls(handle), work TEXT REFERENCES work_nodes(id),
 plugin TEXT NOT NULL REFERENCES host_installations(plugin), deployment TEXT NOT NULL, tool TEXT NOT NULL,
 launch TEXT REFERENCES terminal_work_calls(handle), run TEXT,
 finish TEXT CHECK(finish IN('wait','keep','close')),
 ended TEXT CHECK(ended IN('succeeded','failed','cancelled')), exit_code INTEGER, UNIQUE(plugin,run),
 CHECK(run IS NULL OR tool='terminal_exec'), CHECK(ended IS NULL OR run IS NOT NULL));
INSERT INTO turn_terminal_calls(handle,work,plugin,deployment,tool,launch,run)
 SELECT handle,work,plugin,deployment,tool,launch,run FROM terminal_work_calls;
DROP TABLE terminal_work_calls;
ALTER TABLE turn_terminal_calls RENAME TO terminal_work_calls;
PRAGMA legacy_alter_table=OFF;
CREATE TEMP TABLE validated_terminal_refs(count INTEGER CHECK(count=0));
INSERT INTO validated_terminal_refs SELECT count(*) FROM pragma_foreign_key_check;
DROP TABLE validated_terminal_refs;
PRAGMA defer_foreign_keys=OFF;
CREATE INDEX terminal_open_runs ON terminal_work_calls(work) WHERE tool='terminal_exec' AND ended IS NULL;
CREATE TRIGGER erase_terminal_run AFTER INSERT ON invalidated_sources BEGIN
 UPDATE terminal_work_calls SET run=NULL,ended=NULL,exit_code=NULL WHERE run IS NOT NULL AND
 (work IN(SELECT work FROM work_sources WHERE event=NEW.source) OR handle IN(
   SELECT h.handle FROM host_calls h JOIN executions x ON x.id=h.execution WHERE x.source=NEW.source
   OR x.id IN(SELECT execution FROM main_dependencies WHERE event=NEW.source)));
END;
