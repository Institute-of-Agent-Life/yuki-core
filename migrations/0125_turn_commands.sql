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
-- way: who carries a command to a computer, this Host or the plugin. Decided once, before it is sent.
-- losses: how often it was lost, the number of the notice of each. stops: how many orders to stop it were refused.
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
 way TEXT CHECK(way IN('host','plugin')), losses INTEGER NOT NULL DEFAULT 0, stops INTEGER NOT NULL DEFAULT 0,
 CHECK((device IS NULL)=(way IS NULL)), UNIQUE(plugin,run), CHECK((doubt IS NULL)=(doubted IS NULL)),
 CHECK(run IS NULL OR tool='terminal_exec'), CHECK((tool='terminal_exec')=(stage IS NOT NULL)),
 CHECK((tool='terminal_exec')=(finish IS NOT NULL)),
 CHECK(stage IS NULL OR (stage='ended')=(ended IS NOT NULL)), CHECK(ended IS NULL OR run IS NOT NULL));
-- The turns that lost a source, by every way a source is forgotten (src/privacy/source.rs execution_erased).
CREATE TEMP TABLE forgotten_turns(execution TEXT PRIMARY KEY);
INSERT INTO forgotten_turns SELECT x.id FROM executions x JOIN invalidated_sources i ON i.source=x.source
 UNION SELECT d.execution FROM main_dependencies d JOIN invalidated_sources i ON i.source=d.event
 UNION SELECT execution FROM plugin_session_redactions UNION SELECT execution FROM participation_mention_redactions
 UNION SELECT execution FROM memory_read_redactions;
-- Every older command: those with a row, and those the Host itself ran on a computer, which name their run after
-- their call and had none. Of the latter only the ones whose Work they were sent in is proven: the turn is a run of
-- that Work, was admitted into it before its first call, or had sent an earlier command in it. A Work that began
-- later is not theirs; without one they stay readable by their stored answer and nothing stops them by itself.
CREATE TEMP TABLE older_commands AS
 SELECT t.handle,t.plugin,t.work,NULL AS device,t.run FROM terminal_work_calls t WHERE t.tool='terminal_exec'
 UNION ALL SELECT c.handle,c.plugin,r.work,d.id,c.handle FROM host_calls c
 JOIN operations o ON o.namespace=c.execution AND o.operation_id=c.operation AND o.target IN('run_command','terminal_exec')
 JOIN personal_devices d ON d.id=json_extract(c.args,'$.device_id') JOIN work_runs r ON r.execution=c.execution
 JOIN executions x ON x.id=c.execution AND x.work_id=r.work LEFT JOIN host_late_receipts l ON l.handle=c.handle
 WHERE c.method='tool.call' AND (c.state='confirmed' AND json_extract(c.result,'$.data.run_id')=c.handle
   OR c.state='unknown' AND json_extract(l.body,'$.data.run_id')=c.handle)
 AND NOT EXISTS(SELECT 1 FROM terminal_work_calls t WHERE t.handle=c.handle)
 AND c.execution NOT IN(SELECT execution FROM forgotten_turns)
 AND NOT EXISTS(SELECT 1 FROM work_sources w JOIN invalidated_sources i ON i.source=w.event WHERE w.work=r.work)
 AND (r.kind IN('child','resume') OR r.occurrence LIKE 'admit:%' OR EXISTS(SELECT 1 FROM terminal_work_calls t
   JOIN host_calls h USING(handle) WHERE h.execution=c.execution AND t.work=r.work AND h.rowid<c.rowid));
-- Its end is any that a stored answer proves: its own, a late one, or one of a later look or control, about the
-- same request, run and computer.
CREATE TEMP TABLE stored_answers AS
 SELECT m.handle AS launch,c.rowid AS sent,c.handle=m.handle AS own,coalesce(l.body,c.result) AS body
 FROM older_commands m JOIN host_calls c ON c.handle=m.handle
  OR m.device IS NULL AND c.handle IN(SELECT handle FROM terminal_work_calls WHERE launch=m.handle)
  OR m.device IS NOT NULL AND c.method='tool.call' AND json_extract(c.args,'$.run_id')=m.run
   AND json_extract(c.args,'$.device_id')=m.device
 LEFT JOIN host_late_receipts l ON l.handle=c.handle WHERE c.state IN('confirmed','failed') OR l.body IS NOT NULL;
CREATE TEMP TABLE told_terminal_ends AS SELECT launch,plugin,run,status,code FROM (
 SELECT m.handle AS launch,m.plugin,json_extract(a.body,'$.data.run_id') AS run,json_extract(a.body,'$.data.status') AS status,
  CASE WHEN json_type(a.body,'$.data.exit_code')='integer' THEN json_extract(a.body,'$.data.exit_code') END AS code,
  row_number() OVER (PARTITION BY m.handle ORDER BY a.sent DESC) AS n
 FROM older_commands m JOIN stored_answers a ON a.launch=m.handle
 WHERE json_valid(a.body) AND json_type(a.body,'$.data.run_id')='text'
 AND (json_extract(a.body,'$.data.run_id')=m.run OR m.run IS NULL AND a.own)
 AND coalesce(json_extract(a.body,'$.data.request_id'),m.handle)=m.handle
 AND coalesce(json_extract(a.body,'$.data.device_id'),m.device,'')=coalesce(m.device,'')
 AND json_type(a.body,'$.data.pending')='false' AND coalesce(json_type(a.body,'$.data.admitted'),'')!='false'
 AND json_extract(a.body,'$.data.status') IN('succeeded','failed','cancelled')) WHERE n=1;
-- One run has one command.
DELETE FROM told_terminal_ends WHERE EXISTS(SELECT 1 FROM older_commands m WHERE m.plugin=told_terminal_ends.plugin
 AND m.run=told_terminal_ends.run AND m.handle!=launch) OR rowid NOT IN(SELECT min(rowid) FROM told_terminal_ends GROUP BY plugin,run);
-- What a command was told to do at the end is read from its original arguments, as a new one's is.
INSERT INTO turn_terminal_calls(handle,work,plugin,deployment,tool,launch,run,finish,stage,ended,exit_code,settled)
 SELECT t.handle,t.work,t.plugin,t.deployment,t.tool,t.launch,CASE WHEN NOT g.gone THEN coalesce(t.run,e.run) END,
  CASE WHEN t.tool!='terminal_exec' THEN NULL
   WHEN json_extract(c.args,'$.on_finish') IN('wait','keep','close') THEN json_extract(c.args,'$.on_finish')
   WHEN json_type(c.args,'$.tty')='true' THEN 'keep' ELSE 'wait' END,
  CASE WHEN t.tool!='terminal_exec' THEN NULL WHEN g.refused THEN 'refused' WHEN g.gone THEN 'unknown'
   WHEN e.launch IS NOT NULL THEN 'ended' WHEN t.run IS NOT NULL THEN 'bound' ELSE 'sent' END,
  CASE WHEN NOT g.gone THEN e.status END,CASE WHEN NOT g.gone THEN e.code END,coalesce(g.refused,0)
 FROM terminal_work_calls t JOIN host_calls c USING(handle) LEFT JOIN told_terminal_ends e ON e.launch=t.handle
 JOIN (SELECT t.handle,t.tool='terminal_exec' AND t.run IS NULL AND c.state='failed'
    AND json_type(c.result,'$.data.run_id') IS NOT 'text' AS refused,
   c.execution IN(SELECT execution FROM forgotten_turns) OR EXISTS(SELECT 1 FROM work_sources w
    JOIN invalidated_sources i ON i.source=w.event WHERE w.work=t.work) AS gone
  FROM terminal_work_calls t JOIN host_calls c USING(handle)) g ON g.handle=t.handle;
INSERT INTO turn_terminal_calls(handle,work,plugin,deployment,tool,device,way,run,finish,stage,ended,exit_code,settled)
 SELECT m.handle,m.work,m.plugin,coalesce((SELECT json_extract(value,'$.deployment') FROM core_meta
   WHERE key='plugin-approval:'||m.plugin),''),'terminal_exec',m.device,'host',m.run,
  CASE WHEN json_extract(c.args,'$.on_finish') IN('wait','keep','close') THEN json_extract(c.args,'$.on_finish')
   WHEN json_type(c.args,'$.tty')='true' THEN 'keep' ELSE 'wait' END,
  CASE WHEN e.launch IS NULL THEN 'bound' ELSE 'ended' END,e.status,e.code,e.launch IS NOT NULL
 FROM older_commands m JOIN host_calls c USING(handle) LEFT JOIN told_terminal_ends e ON e.launch=m.handle
 WHERE m.device IS NOT NULL;
DROP TABLE told_terminal_ends;
DROP TABLE stored_answers;
DROP TABLE older_commands;
DROP TABLE forgotten_turns;
DROP TABLE terminal_work_calls;
ALTER TABLE turn_terminal_calls RENAME TO terminal_work_calls;
PRAGMA legacy_alter_table=OFF;
CREATE TEMP TABLE validated_terminal_refs(count INTEGER CHECK(count=0));
INSERT INTO validated_terminal_refs SELECT count(*) FROM pragma_foreign_key_check;
DROP TABLE validated_terminal_refs;
PRAGMA defer_foreign_keys=OFF;
CREATE INDEX terminal_open_runs ON terminal_work_calls(work) WHERE stage IN('sent','bound');
CREATE INDEX terminal_unsettled ON terminal_work_calls(device) WHERE stage IS NOT NULL AND settled=0;
-- A forgotten source leaves neither run nor exit, nor the words of a finish that waits for a command. What it
-- launched may still have to be acknowledged. A turn is forgotten by its sources or by what it was shown.
CREATE TRIGGER erase_terminal_run AFTER INSERT ON invalidated_sources BEGIN
 UPDATE terminal_work_calls SET run=NULL,ended=NULL,exit_code=NULL,stage='unknown'
 WHERE stage IN('sent','bound','ended','unknown') AND
 (work IN(SELECT work FROM work_sources WHERE event=NEW.source) OR handle IN(
   SELECT h.handle FROM host_calls h JOIN executions x ON x.id=h.execution WHERE x.source=NEW.source
   OR x.id IN(SELECT execution FROM main_dependencies WHERE event=NEW.source)));
 UPDATE work_deferred_completions SET summary='' WHERE work IN(SELECT work FROM work_sources WHERE event=NEW.source)
  OR execution IN(SELECT id FROM executions WHERE source=NEW.source
   UNION SELECT execution FROM main_dependencies WHERE event=NEW.source);
END;
CREATE TRIGGER erase_terminal_run_session AFTER INSERT ON plugin_session_redactions BEGIN
 UPDATE terminal_work_calls SET run=NULL,ended=NULL,exit_code=NULL,stage='unknown' WHERE stage IN('sent','bound','ended','unknown')
  AND handle IN(SELECT handle FROM host_calls WHERE execution=NEW.execution);
 UPDATE work_deferred_completions SET summary='' WHERE execution=NEW.execution;
END;
CREATE TRIGGER erase_terminal_run_mention AFTER INSERT ON participation_mention_redactions BEGIN
 UPDATE terminal_work_calls SET run=NULL,ended=NULL,exit_code=NULL,stage='unknown' WHERE stage IN('sent','bound','ended','unknown')
  AND handle IN(SELECT handle FROM host_calls WHERE execution=NEW.execution);
 UPDATE work_deferred_completions SET summary='' WHERE execution=NEW.execution;
END;
CREATE TRIGGER erase_terminal_run_memory AFTER INSERT ON memory_read_redactions BEGIN
 UPDATE terminal_work_calls SET run=NULL,ended=NULL,exit_code=NULL,stage='unknown' WHERE stage IN('sent','bound','ended','unknown')
  AND handle IN(SELECT handle FROM host_calls WHERE execution=NEW.execution);
 UPDATE work_deferred_completions SET summary='' WHERE execution=NEW.execution;
END;
