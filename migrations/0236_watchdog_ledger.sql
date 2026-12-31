-- What the watchdog found, told once: one row for a person and an occurrence, and the private turn that tells it.
CREATE TABLE proactive_turns(
 id TEXT PRIMARY KEY,
 kind TEXT NOT NULL CHECK(kind IN('watchdog','own_tasks')),
 person TEXT NOT NULL REFERENCES persons(id),
 -- The attempt under way, or the last one.
 entry TEXT REFERENCES entries(id), route_revision TEXT,
 origin TEXT UNIQUE REFERENCES main_origins(ref), execution TEXT REFERENCES executions(id),
 state TEXT NOT NULL CHECK(state IN('pending','running','finished','failed','unknown')),
 reason TEXT, attempts INTEGER NOT NULL DEFAULT 0, result TEXT,
 created INTEGER NOT NULL, started INTEGER, updated INTEGER NOT NULL
);
CREATE INDEX proactive_turns_state ON proactive_turns(state,created);
CREATE INDEX proactive_turns_person ON proactive_turns(person,started);
CREATE TABLE watchdog_issues(
 person TEXT NOT NULL REFERENCES persons(id),
 issue_key TEXT NOT NULL,
 opened INTEGER NOT NULL,
 facts TEXT NOT NULL,
 turn TEXT REFERENCES proactive_turns(id) ON DELETE SET NULL,
 PRIMARY KEY(person,issue_key)
);
CREATE INDEX watchdog_issues_turn ON watchdog_issues(turn);

-- Where a person can be written to of Yuki's own accord, on every platform.
CREATE VIEW proactive_places AS
 SELECT p.id AS person,e.id AS entry,p.admin AS admin,b.id AS stage,a.id AS actor_stage,h.platform AS platform,
  h.native AS target,bot.native AS bot
 FROM entries e JOIN assignments a ON a.id=e.actor_stage AND a.kind='person' AND a.status='active'
 JOIN assignments b ON b.id=e.bot_stage AND b.kind='self' AND b.status='active'
 JOIN accounts h ON h.id=a.account_id
 JOIN accounts bot ON bot.id=b.account_id AND bot.platform=h.platform AND bot.namespace=h.namespace
 JOIN persons original ON original.id=a.original_person AND original.enabled
 JOIN persons p ON p.id=coalesce(original.current_root,original.id) AND p.enabled
 WHERE e.scope='private' AND e.closed_at IS NULL;

-- What an earlier version reported stays told. `own`: the person was told about their own task, so whoever lost the
-- right to hear about others' is no owner of them. Nothing of a forgotten person, or of an erased source, is kept.
CREATE TEMP TABLE kept_reports AS
 SELECT r.rowid AS number,r.*,run.work,run.rowid AS run,
  NOT p.admin AND coalesce((SELECT coalesce(s.current_root,s.id)=coalesce(p.current_root,p.id) FROM work_nodes w
   JOIN executions x ON x.id=w.owner_execution AND x.source IS NOT NULL JOIN persons s ON s.id=x.original_actor
   WHERE w.id=run.work),0) AS own
 FROM watchdog_reports r JOIN persons p ON p.id=r.recipient LEFT JOIN work_runs run ON run.execution=r.failure
 WHERE NOT EXISTS(SELECT 1 FROM forgotten_people f WHERE f.person=r.recipient);
INSERT INTO proactive_turns(id,kind,person,entry,route_revision,origin,execution,state,attempts,created,started,updated)
 SELECT substr(r.origin,length('proactive:')+1),CASE WHEN r.own THEN 'own_tasks' ELSE 'watchdog' END,r.recipient,
  o.conversation,r.route_revision,r.origin,x.id,
  CASE WHEN x.state IN('pending','running') AND NOT x.cancelled THEN 'running' ELSE 'finished' END,1,
  coalesce(r.reported_at,0),coalesce(r.reported_at,0),coalesce(r.reported_at,0)
 FROM kept_reports r JOIN main_origins o ON o.ref=r.origin
 LEFT JOIN executions x ON x.id=(SELECT max(id) FROM executions WHERE origin=r.origin);
-- Only of a failure its Work still stands at: one that came after it was not told.
INSERT OR IGNORE INTO watchdog_issues(person,issue_key,opened,facts,turn)
 SELECT r.recipient,
  CASE WHEN r.category='model_request_capacity' THEN 'work_suspended:'||r.work
   ELSE CASE WHEN r.own THEN 'own_' ELSE '' END||'work_failed:'||r.work||':'||v.revision END,
  coalesce(r.reported_at,0),json_object('work_id',r.work,'revision',v.revision),substr(r.origin,length('proactive:')+1)
 FROM kept_reports r JOIN executions x ON x.id=r.failure AND x.state='held' AND NOT x.cancelled
 JOIN personal_work_revisions v ON v.work=r.work JOIN work_nodes w ON w.id=r.work AND w.goal IS NOT NULL
 JOIN executions owner ON owner.id=w.owner_execution
 WHERE NOT EXISTS(SELECT 1 FROM work_runs later WHERE later.work=r.work AND later.rowid>r.run)
  AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=owner.source OR i.source=x.source
   OR i.source IN(SELECT event FROM main_dependencies WHERE execution IN(x.id,owner.id))) ORDER BY r.number DESC;
DROP TABLE kept_reports;
DROP VIEW watchdog_candidates;
DROP TABLE watchdog_reports;
