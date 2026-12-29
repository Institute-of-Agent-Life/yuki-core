-- Report routes are explicit. A new assignment or new consent cannot inherit an old turn.
CREATE TABLE proactive_routes(
 person TEXT PRIMARY KEY REFERENCES persons(id),
 entry TEXT NOT NULL REFERENCES entries(id),
 revision TEXT NOT NULL UNIQUE,
 enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
);
CREATE TABLE watchdog_reports(
 origin TEXT PRIMARY KEY REFERENCES main_origins(ref),
 failure TEXT NOT NULL REFERENCES executions(id),
 recipient TEXT NOT NULL REFERENCES persons(id),
 route_revision TEXT NOT NULL,
 category TEXT NOT NULL,
 UNIQUE(failure,recipient)
);
CREATE VIEW proactive_destinations AS
 SELECT p.id AS person,e.id AS entry,p.admin AS admin,b.id AS stage,a.id AS actor_stage,h.native AS target
 FROM entries e JOIN assignments a ON a.id=e.actor_stage AND a.kind='person' AND a.status='active'
 JOIN assignments b ON b.id=e.bot_stage AND b.kind='self' AND b.status='active'
 JOIN accounts h ON h.id=a.account_id AND h.platform='qq'
 JOIN accounts bot ON bot.id=b.account_id AND bot.platform=h.platform AND bot.namespace=h.namespace
 JOIN persons original ON original.id=a.original_person AND original.enabled
 JOIN persons p ON p.id=coalesce(original.current_root,original.id) AND p.enabled
 WHERE e.scope='private' AND e.closed_at IS NULL;
CREATE VIEW watchdog_candidates AS
 SELECT x.id AS failure,r.person,r.entry,r.revision,t.diagnostic AS category,
        d.stage,d.actor_stage,d.target
 FROM proactive_routes r JOIN proactive_destinations d ON d.entry=r.entry AND d.person=r.person
 JOIN work_nodes w ON w.parent IS NULL AND w.goal IS NOT NULL AND w.status='active'
 JOIN executions owner ON owner.id=w.owner_execution
 LEFT JOIN persons initiator ON initiator.id=owner.original_actor AND initiator.enabled
 JOIN work_runs run ON run.work=w.id
 JOIN executions x ON x.id=run.execution AND x.state='held' AND NOT x.cancelled
 JOIN main_turns t ON t.execution=x.id
 WHERE r.enabled AND t.diagnostic IN ('runner_failed','runner_interrupted','model_request_capacity')
 AND (d.admin OR (owner.source IS NOT NULL AND r.person=coalesce(initiator.current_root,initiator.id)
     AND t.diagnostic!='model_request_capacity'))
 AND NOT EXISTS (SELECT 1 FROM work_runs later WHERE later.work=w.id AND later.rowid>run.rowid)
 AND NOT EXISTS (SELECT 1 FROM work_suspensions s WHERE s.work=w.id)
 AND NOT EXISTS (SELECT 1 FROM work_waits wait WHERE wait.work=w.id AND wait.state IN ('armed','proposed'))
 AND NOT EXISTS (SELECT 1 FROM invalidated_sources i WHERE i.source=owner.source OR i.source=x.source
   OR i.source IN (SELECT event FROM main_dependencies WHERE execution IN (x.id,owner.id)));
