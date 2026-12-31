-- What the delegation store keeps at every commit, whatever order a record's events, receipts and controls came
-- in. Each row is one broken invariant and the Work it names; a store that keeps them all returns none. It reads
-- only the stored facts, never a derived view. CORE-064's case runs it at every checkpoint of every scenario, and
-- delegation.rs's tests run it against the states the CORE-064 land review found.
WITH RECURSIVE below(top,id) AS(SELECT work,work FROM work_deferred_completions
 UNION SELECT b.top,n.id FROM work_nodes n JOIN below b ON n.parent=b.id),
holding(top) AS(SELECT DISTINCT b.top FROM below b JOIN work_delegations d ON d.work=b.id
 WHERE b.id!=b.top AND d.relationship!='observe' AND d.state NOT IN('completed','failed','cancelled','released')
 -- A worker below that is at a turn, or a Work below that reads a result its accepted finish had not seen.
 UNION SELECT b.top FROM below b JOIN work_nodes n ON n.id=b.id JOIN work_runs r ON r.work=b.id
 JOIN executions x ON x.id=r.execution
 WHERE b.id!=b.top AND n.status='active' AND NOT x.cancelled AND b.id NOT IN(SELECT work FROM work_suspensions)
 AND (x.state='running' OR (x.state='pending' AND substr(r.occurrence,1,9)='resettle:'))),
-- The records whose current turn holds an open question its parent (or the user) may answer.
asks(work) AS(SELECT r.work FROM work_delegation_requests r JOIN work_delegations d ON d.work=r.work AND d.turn=r.turn
 WHERE r.answer_state='open' AND r.answer_at IN('yuki_or_user','deny_only') AND d.relationship!='observe')
-- 1. A Work whose run ended with an accepted finish, and under which nothing holds a native session, is at a
-- turn or reads a result any more, is not left active.
SELECT 'finished_work_left_active' AS invariant,c.work FROM work_deferred_completions c JOIN work_nodes w ON w.id=c.work
 JOIN executions x ON x.id=c.execution
 WHERE w.status='active' AND x.state NOT IN('pending','running') AND c.work NOT IN(SELECT top FROM holding)
 AND c.work NOT IN(SELECT work FROM work_suspensions)
UNION ALL
-- 2. A record that let its session go asks its parent nothing.
SELECT 'ended_record_asks',d.work FROM work_delegations d
 WHERE d.state IN('completed','failed','cancelled','released') AND d.work IN(SELECT work FROM asks)
UNION ALL
-- 3. A record waits on its parent exactly while its live turn asks the parent something.
SELECT 'waiting_parent_mismatch',d.work FROM work_delegations d JOIN work_nodes w ON w.id=d.work
 WHERE d.relationship!='observe' AND (d.state='waiting_parent') IS NOT (w.status IN('active','need_input','queued')
  AND d.state NOT IN('completed','failed','cancelled','released') AND d.work IN(SELECT work FROM asks))
UNION ALL
-- 4. A permission the native side resolved for (record, turn, permission) never reads open again: not when its
-- request comes after the resolution, nor when an answer to it is refused.
SELECT 'resolved_request_reopened',r.work FROM work_delegation_requests r
 WHERE r.answer_state IN('open','answering') AND (EXISTS(SELECT 1 FROM work_delegation_events e
  JOIN work_protocol_objects o ON o.digest=e.object WHERE e.work=r.work AND e.kind='progress'
  AND json_extract(o.body,'$.native_method')='serverRequest/resolved' AND json_extract(o.body,'$.control')=r.turn
  AND CAST(json_extract(o.body,'$.native.requestId') AS TEXT)=r.permission)
 OR EXISTS(SELECT 1 FROM work_native_controls c WHERE c.work=r.work AND c.turn=r.turn AND c.intent='respond' AND c.state='settled'
  AND json_extract(c.body,'$.permission_id')=r.permission
  AND coalesce(json_extract(c.receipt,'$.error.code'),json_extract(c.receipt,'$.error'))='request_resolved'))
UNION ALL
-- 5. A terminal state the record reached after a resume was issued (its cancel or detach, issued in the turn that
-- resume opened, closed it) is never replaced by that resume's undo.
SELECT 'undo_replaced_terminal',c.work FROM work_native_controls c JOIN work_nodes w ON w.id=c.work
 WHERE c.undo IS NOT NULL AND c.state='refused'
 AND EXISTS(SELECT 1 FROM work_native_controls k WHERE k.work=c.work AND k.turn=c.key AND k.intent IN('cancel','detach'))
 AND w.status IS json_extract(c.undo,'$.status') AND w.terminal_operation IS json_extract(c.undo,'$.terminal_operation')
UNION ALL
-- 6. No prompt that continues a session goes out while the session's identity is unknown: once an earlier prompt of
-- the record may have made its session, a later one is written only when the record knows which session that is.
SELECT 'session_continued_unknown',c.work FROM work_native_controls c JOIN work_delegations d ON d.work=c.work
 WHERE c.intent='prompt' AND c.attempts>0 AND d.session IS NULL AND EXISTS(SELECT 1 FROM work_native_controls p
  WHERE p.work=c.work AND p.intent='prompt' AND p.rowid<c.rowid AND p.state!='refused')
