-- A compaction whose session or source is gone before it was sent leaves no request to resume, as one given up does.
DROP VIEW closed_local_compacts;
CREATE VIEW closed_local_compacts AS
 SELECT p.logical FROM model_attempts p JOIN model_requests r ON r.id=p.logical
 JOIN (SELECT logical,state FROM compact_jobs UNION ALL SELECT logical,state FROM exec_compacts) j ON j.logical=p.logical
 WHERE j.state='rejected' AND p.state='response_held' AND p.status_code=200 AND p.ever_unknown=0 AND p.partial_bytes IS NULL
 AND r.native_tools=0 AND p.diagnostic IN ('public_compact_called_tool_or_paused','private_compact_called_tool_or_paused','compact_local_response_invalid')
 UNION ALL SELECT j.logical FROM compact_jobs j WHERE j.state IN('rejected','invalid') AND NOT EXISTS(SELECT 1 FROM model_attempts WHERE logical=j.logical);
