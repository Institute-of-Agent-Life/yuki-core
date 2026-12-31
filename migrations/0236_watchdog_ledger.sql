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

-- What an earlier version reported stays told.
INSERT INTO proactive_turns(id,kind,person,entry,route_revision,origin,execution,state,attempts,created,started,updated)
 SELECT substr(r.origin,length('proactive:')+1),CASE WHEN p.admin THEN 'watchdog' ELSE 'own_tasks' END,r.recipient,
  o.conversation,r.route_revision,r.origin,x.id,
  CASE WHEN x.state IN('pending','running') AND NOT x.cancelled THEN 'running' ELSE 'finished' END,1,
  coalesce(r.reported_at,0),coalesce(r.reported_at,0),coalesce(r.reported_at,0)
 FROM watchdog_reports r JOIN persons p ON p.id=r.recipient JOIN main_origins o ON o.ref=r.origin
 LEFT JOIN executions x ON x.id=(SELECT max(id) FROM executions WHERE origin=r.origin);
INSERT OR IGNORE INTO watchdog_issues(person,issue_key,opened,facts,turn)
 SELECT r.recipient,
  CASE WHEN r.category='model_request_capacity' THEN 'work_suspended:'||run.work
   ELSE CASE WHEN p.admin THEN '' ELSE 'own_' END||'work_failed:'||run.work||':'||v.revision END,
  coalesce(r.reported_at,0),json_object('work_id',run.work,'revision',v.revision),substr(r.origin,length('proactive:')+1)
 FROM watchdog_reports r JOIN persons p ON p.id=r.recipient JOIN work_runs run ON run.execution=r.failure
 JOIN personal_work_revisions v ON v.work=run.work ORDER BY r.rowid DESC;
DROP VIEW watchdog_candidates;
DROP TABLE watchdog_reports;
