-- The Works that take no turn: each suspended one, and the workers under one that was paused. A suspension for
-- another reason stops only its own Work, and a delegation record keeps what its device is doing (upstream
-- `explicitly_paused_workers`).
CREATE VIEW work_held(work) AS
WITH RECURSIVE below(work) AS(
 SELECT s.work FROM work_suspensions s JOIN work_nodes n ON n.id=s.work
  WHERE s.reason='operator_paused' AND n.status IN('active','need_input','queued')
 UNION SELECT n.id FROM below b JOIN work_nodes n ON n.parent=b.work
  WHERE NOT EXISTS(SELECT 1 FROM work_delegations d WHERE d.work=n.id)
)
SELECT work FROM work_suspensions UNION SELECT work FROM below;
