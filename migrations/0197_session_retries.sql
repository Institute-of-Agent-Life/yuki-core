-- A wish that failed for a passing reason is tried again a few times. What ended one is kept with it.
ALTER TABLE session_wishes ADD COLUMN tries INTEGER NOT NULL DEFAULT 0;
-- In seconds.
ALTER TABLE session_wishes ADD COLUMN retry_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE session_wishes ADD COLUMN reason TEXT;
-- The message whose sender asked Yuki for this compaction. Their right is read again before it is sent and published.
ALTER TABLE compact_jobs ADD COLUMN asked INTEGER REFERENCES events(id);
-- A compaction given up before it was sent leaves no request to resume.
DROP VIEW closed_local_compacts;
CREATE VIEW closed_local_compacts AS
 SELECT p.logical FROM model_attempts p JOIN model_requests r ON r.id=p.logical
 JOIN (SELECT logical,state FROM compact_jobs UNION ALL SELECT logical,state FROM exec_compacts) j ON j.logical=p.logical
 WHERE j.state='rejected' AND p.state='response_held' AND p.status_code=200 AND p.ever_unknown=0 AND p.partial_bytes IS NULL
 AND r.native_tools=0 AND p.diagnostic IN ('public_compact_called_tool_or_paused','private_compact_called_tool_or_paused','compact_local_response_invalid')
 UNION ALL SELECT j.logical FROM compact_jobs j WHERE j.state='rejected' AND NOT EXISTS(SELECT 1 FROM model_attempts WHERE logical=j.logical);
