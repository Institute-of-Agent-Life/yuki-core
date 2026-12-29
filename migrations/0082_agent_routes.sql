-- A snapshot belongs to one authenticated connector generation. Presence is
-- kept in memory, so a crash cannot leave an online device in the directory.
CREATE TABLE agent_links(
 device TEXT PRIMARY KEY REFERENCES personal_devices(id),
 epoch INTEGER NOT NULL CHECK(epoch>0), capabilities TEXT NOT NULL,
 connection TEXT NOT NULL UNIQUE
);
CREATE TABLE agent_instances(
 id TEXT PRIMARY KEY, device TEXT NOT NULL REFERENCES personal_devices(id),
 local_id TEXT NOT NULL, catalog TEXT NOT NULL, epoch INTEGER NOT NULL,
 removed INTEGER NOT NULL DEFAULT 0 CHECK(removed IN (0,1)), UNIQUE(device,local_id)
);
CREATE TABLE agent_sessions(
 id TEXT PRIMARY KEY, instance TEXT NOT NULL REFERENCES agent_instances(id),
 owner TEXT NOT NULL REFERENCES persons(id), native TEXT NOT NULL,
 UNIQUE(instance,owner,native)
);
CREATE TABLE agent_events(
 cursor INTEGER PRIMARY KEY AUTOINCREMENT,
 device TEXT NOT NULL REFERENCES personal_devices(id), event_id TEXT NOT NULL,
 operation TEXT NOT NULL, terminal INTEGER NOT NULL, fingerprint TEXT NOT NULL, kind TEXT NOT NULL,
 UNIQUE(device,event_id)
);
CREATE INDEX agent_events_operation ON agent_events(device,terminal,operation);
CREATE TABLE agent_cancellations(
 owner TEXT NOT NULL REFERENCES persons(id), request TEXT NOT NULL,
 device TEXT NOT NULL REFERENCES personal_devices(id), run TEXT NOT NULL,
 PRIMARY KEY(owner,request)
);
CREATE TABLE computer_requests(
 owner TEXT NOT NULL, scope TEXT NOT NULL, operation TEXT NOT NULL,
 device TEXT NOT NULL REFERENCES personal_devices(id), actor TEXT NOT NULL,
 PRIMARY KEY(owner,scope,operation),
 FOREIGN KEY(owner,scope,operation) REFERENCES personal_receipts(owner,scope,operation)
);
-- Terminal handles are derived from actual Manager reports, never from
-- connector-supplied IDs on an unsolicited event.
CREATE VIEW agent_runs AS
 SELECT h.handle AS request_id,json_extract(h.result,'$.data.run_id') AS run,
 json_extract(h.args,'$.device_id') AS device,h.result,h.execution,x.source
 FROM host_calls h JOIN executions x ON x.id=h.execution JOIN operations o ON o.namespace=h.execution AND o.operation_id=h.operation
 WHERE h.method='tool.call' AND h.state='confirmed' AND o.target IN ('run_command','terminal_exec')
 AND json_type(h.result,'$.data.run_id')='text' AND json_type(h.args,'$.device_id')='text';
