-- One record of every command, written before it is sent. host_calls keeps its original request; this row keeps
-- where it runs (a named computer, or the environment), the Work it belongs to (none for a plain turn, whose
-- execution owns it), what becomes of it when that Work finishes, its run, and how far it is known:
--   sent     it may have left, and no run is known yet
--   bound    its run is known and goes on
--   ended    the exit is stored
--   refused  it never started
--   unknown  nothing that could tell its outcome is left, or its source was forgotten
-- settled: nothing more is expected from where it ran, the acknowledgement of its exit included.
PRAGMA defer_foreign_keys=ON;
PRAGMA legacy_alter_table=ON;
DROP TRIGGER erase_terminal_run;
CREATE TABLE turn_terminal_calls (
 handle TEXT PRIMARY KEY REFERENCES host_calls(handle), work TEXT REFERENCES work_nodes(id),
 plugin TEXT NOT NULL REFERENCES host_installations(plugin), deployment TEXT NOT NULL, tool TEXT NOT NULL,
 launch TEXT REFERENCES terminal_work_calls(handle), device TEXT REFERENCES personal_devices(id), run TEXT,
 finish TEXT CHECK(finish IN('wait','keep','close')),
 stage TEXT CHECK(stage IN('sent','bound','ended','refused','unknown')),
 ended TEXT CHECK(ended IN('succeeded','failed','cancelled')), exit_code INTEGER,
 settled INTEGER NOT NULL DEFAULT 0 CHECK(settled IN(0,1)), UNIQUE(plugin,run),
 CHECK(run IS NULL OR tool='terminal_exec'), CHECK((tool='terminal_exec')=(stage IS NOT NULL)),
 CHECK((tool='terminal_exec')=(finish IS NOT NULL)),
 CHECK(stage IS NULL OR (stage='ended')=(ended IS NOT NULL)), CHECK(ended IS NULL OR run IS NOT NULL));
-- What a command was told to do at the end is read from its original arguments, as a new one's is.
INSERT INTO turn_terminal_calls(handle,work,plugin,deployment,tool,launch,run,finish,stage,settled)
 SELECT t.handle,t.work,t.plugin,t.deployment,t.tool,t.launch,t.run,
  CASE WHEN t.tool!='terminal_exec' THEN NULL
   WHEN json_extract(c.args,'$.on_finish') IN('wait','keep','close') THEN json_extract(c.args,'$.on_finish')
   WHEN json_type(c.args,'$.tty')='true' THEN 'keep' ELSE 'wait' END,
  CASE WHEN t.tool!='terminal_exec' THEN NULL WHEN t.run IS NOT NULL THEN 'bound'
   WHEN c.state='failed' THEN 'refused'
   WHEN EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=x.source
    OR i.source IN(SELECT event FROM main_dependencies WHERE execution=x.id)
    OR i.source IN(SELECT event FROM work_sources WHERE work=t.work)) THEN 'unknown' ELSE 'sent' END,
  t.tool='terminal_exec' AND t.run IS NULL AND c.state='failed'
 FROM terminal_work_calls t JOIN host_calls c USING(handle) JOIN executions x ON x.id=c.execution;
DROP TABLE terminal_work_calls;
ALTER TABLE turn_terminal_calls RENAME TO terminal_work_calls;
PRAGMA legacy_alter_table=OFF;
CREATE TEMP TABLE validated_terminal_refs(count INTEGER CHECK(count=0));
INSERT INTO validated_terminal_refs SELECT count(*) FROM pragma_foreign_key_check;
DROP TABLE validated_terminal_refs;
PRAGMA defer_foreign_keys=OFF;
CREATE INDEX terminal_open_runs ON terminal_work_calls(work) WHERE stage IN('sent','bound');
CREATE INDEX terminal_unsettled ON terminal_work_calls(device) WHERE stage IS NOT NULL AND settled=0;
-- A forgotten source leaves neither run nor exit. What it launched may still have to be acknowledged.
CREATE TRIGGER erase_terminal_run AFTER INSERT ON invalidated_sources BEGIN
 UPDATE terminal_work_calls SET run=NULL,ended=NULL,exit_code=NULL,stage='unknown'
 WHERE stage IN('sent','bound','ended','unknown') AND
 (work IN(SELECT work FROM work_sources WHERE event=NEW.source) OR handle IN(
   SELECT h.handle FROM host_calls h JOIN executions x ON x.id=h.execution WHERE x.source=NEW.source
   OR x.id IN(SELECT execution FROM main_dependencies WHERE event=NEW.source)));
END;
