-- One record of every command, written before it is sent. host_calls keeps its original request; this row keeps
-- where it runs (a named computer, or the environment), the Work it belongs to (none for a plain turn, whose
-- execution owns it), what becomes of it when that Work finishes, its run, and how far it is known:
--   sent     it may have left, and no run is known yet
--   bound    its run is known and goes on
--   ended    the exit is stored
--   refused  it never started
--   unknown  nothing that could tell its outcome is left, or its source was forgotten
-- settled: nothing more is expected from where it ran, the acknowledgement of its exit included. A command that
-- a plugin carries to a computer over its own connection is settled from the start: nobody reports its end.
-- manager: the durable id of the Manager's store the command was handed to. Only that one can say that it never
-- had it, or that its exit is acknowledged.
-- doubt, doubted: why nobody can say how the command stands, and since when: whoever answers does not know (untold),
-- or nobody answers (away). Kept here so that a restart begins no new wait.
PRAGMA defer_foreign_keys=ON;
PRAGMA legacy_alter_table=ON;
DROP TRIGGER erase_terminal_run;
CREATE TABLE turn_terminal_calls (
 handle TEXT PRIMARY KEY REFERENCES host_calls(handle), work TEXT REFERENCES work_nodes(id),
 plugin TEXT NOT NULL REFERENCES host_installations(plugin), deployment TEXT NOT NULL, tool TEXT NOT NULL,
 launch TEXT REFERENCES terminal_work_calls(handle), device TEXT REFERENCES personal_devices(id), run TEXT,
 manager TEXT, finish TEXT CHECK(finish IN('wait','keep','close')),
 stage TEXT CHECK(stage IN('sent','bound','ended','refused','unknown')),
 ended TEXT CHECK(ended IN('succeeded','failed','cancelled')), exit_code INTEGER,
 settled INTEGER NOT NULL DEFAULT 0 CHECK(settled IN(0,1)), doubt TEXT CHECK(doubt IN('untold','away')), doubted INTEGER,
 UNIQUE(plugin,run), CHECK((doubt IS NULL)=(doubted IS NULL)),
 CHECK(run IS NULL OR tool='terminal_exec'), CHECK((tool='terminal_exec')=(stage IS NOT NULL)),
 CHECK((tool='terminal_exec')=(finish IS NOT NULL)),
 CHECK(stage IS NULL OR (stage='ended')=(ended IS NOT NULL)), CHECK(ended IS NULL OR run IS NOT NULL));
-- What a command was told to do at the end is read from its original arguments, as a new one's is.
-- Its end is read from the answers stored for it: the launch's own, or one of a later look or control.
CREATE TEMP TABLE told_terminal_ends AS SELECT launch,status,code FROM (
 SELECT t.handle AS launch,json_extract(a.result,'$.data.status') AS status,json_extract(a.result,'$.data.exit_code') AS code,
  row_number() OVER (PARTITION BY t.handle ORDER BY a.rowid DESC) AS n
 FROM terminal_work_calls t JOIN terminal_work_calls r ON r.handle=t.handle OR r.launch=t.handle
 JOIN host_calls a ON a.handle=r.handle WHERE t.tool='terminal_exec' AND t.run IS NOT NULL
 AND a.state IN('confirmed','failed') AND json_valid(a.result) AND json_extract(a.result,'$.data.run_id')=t.run
 AND json_type(a.result,'$.data.pending')='false' AND coalesce(json_type(a.result,'$.data.admitted'),'')!='false'
 AND json_extract(a.result,'$.data.status') IN('succeeded','failed','cancelled')) WHERE n=1;
INSERT INTO turn_terminal_calls(handle,work,plugin,deployment,tool,launch,run,finish,stage,ended,exit_code,settled)
 SELECT t.handle,t.work,t.plugin,t.deployment,t.tool,t.launch,t.run,
  CASE WHEN t.tool!='terminal_exec' THEN NULL
   WHEN json_extract(c.args,'$.on_finish') IN('wait','keep','close') THEN json_extract(c.args,'$.on_finish')
   WHEN json_type(c.args,'$.tty')='true' THEN 'keep' ELSE 'wait' END,
  CASE WHEN t.tool!='terminal_exec' THEN NULL WHEN e.launch IS NOT NULL THEN 'ended' WHEN t.run IS NOT NULL THEN 'bound'
   WHEN c.state='failed' AND json_type(c.result,'$.data.run_id') IS NOT 'text' THEN 'refused'
   WHEN EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=x.source
    OR i.source IN(SELECT event FROM main_dependencies WHERE execution=x.id)
    OR i.source IN(SELECT event FROM work_sources WHERE work=t.work)) THEN 'unknown' ELSE 'sent' END,
  e.status,CASE WHEN typeof(e.code)='integer' THEN e.code END,
  t.tool='terminal_exec' AND t.run IS NULL AND c.state='failed' AND json_type(c.result,'$.data.run_id') IS NOT 'text'
 FROM terminal_work_calls t JOIN host_calls c USING(handle) JOIN executions x ON x.id=c.execution
 LEFT JOIN told_terminal_ends e ON e.launch=t.handle;
DROP TABLE told_terminal_ends;
-- A command the Host itself ran on a computer, which names its run after its call, had no record. It gets one where
-- the Work it ran in is proven; any other stays readable by its stored answer.
INSERT INTO turn_terminal_calls(handle,work,plugin,deployment,tool,device,run,finish,stage,ended,exit_code,settled)
 SELECT a.request_id,r.work,c.plugin,coalesce((SELECT json_extract(value,'$.deployment') FROM core_meta
   WHERE key='plugin-approval:'||c.plugin),''),'terminal_exec',a.device,a.run,
  CASE WHEN json_extract(c.args,'$.on_finish') IN('wait','keep','close') THEN json_extract(c.args,'$.on_finish')
   WHEN json_type(c.args,'$.tty')='true' THEN 'keep' ELSE 'wait' END,
  CASE WHEN o.status IS NULL THEN 'bound' ELSE 'ended' END,o.status,
  CASE WHEN o.status IS NOT NULL AND json_type(c.result,'$.data.exit_code')='integer'
   THEN json_extract(c.result,'$.data.exit_code') END,o.status IS NOT NULL
 FROM agent_runs a JOIN host_calls c ON c.handle=a.request_id AND a.run=a.request_id
 JOIN personal_devices d ON d.id=a.device JOIN executions x ON x.id=a.execution
 JOIN work_runs r ON r.execution=x.id AND r.work=x.work_id
 LEFT JOIN (SELECT handle,json_extract(result,'$.data.status') AS status FROM host_calls WHERE json_valid(result)
   AND json_type(result,'$.data.pending')='false'
   AND json_extract(result,'$.data.status') IN('succeeded','failed','cancelled')) o ON o.handle=c.handle
 WHERE NOT EXISTS(SELECT 1 FROM turn_terminal_calls t WHERE t.handle=a.request_id)
  AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=x.source
   OR i.source IN(SELECT event FROM main_dependencies WHERE execution=x.id)
   OR i.source IN(SELECT event FROM work_sources WHERE work=r.work));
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
