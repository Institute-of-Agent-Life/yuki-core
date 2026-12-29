-- Reader 73. Ordinary Work continuity and external delegation.
-- An accepted input names who admitted its Work: the model's manage_task(start), or the Host before
-- the first private batch that does more than send. The Client reads the Host's admissions apart.
-- One message can commission several goals in the same response. Preserve
-- existing claims, which have no proof that they share a response.
ALTER TABLE work_accept_sources RENAME TO work_accept_sources_72;
CREATE TABLE work_accept_sources(
    work TEXT PRIMARY KEY NOT NULL REFERENCES work_nodes(id),
    event INTEGER NOT NULL REFERENCES events(id),
    admission TEXT NOT NULL DEFAULT 'model' CHECK(admission IN('model','host')),
    response TEXT
);
INSERT INTO work_accept_sources(event,work) SELECT event,work FROM work_accept_sources_72;
DROP TABLE work_accept_sources_72;
CREATE INDEX work_accept_events ON work_accept_sources(event,response);

-- A delegation record is a Work no Main ever runs: a native agent on a connected device runs it.
-- delegate and takeover records are children of the Work that started them; an observation is a
-- root of its own and has no scope. session is the native session the record owns: the one it was
-- started on, or the one the device reported creating for it. fork_from is the session a fork was
-- made from, never owned. turn is the key of the control that opened the current turn; ended holds
-- that turn's end while an answer it waited on is still in flight. The record owns its session
-- until the device lets it go: one live owner holds a native session at a time.
CREATE TABLE work_delegations(work TEXT PRIMARY KEY REFERENCES work_nodes(id),plugin TEXT NOT NULL,device TEXT NOT NULL,
 agent TEXT NOT NULL,session TEXT,fork_from TEXT,cwd TEXT,relationship TEXT NOT NULL CHECK(relationship IN('delegate','observe','takeover')),
 scope TEXT,notify_turn_end INTEGER NOT NULL CHECK(notify_turn_end IN(0,1)),turn TEXT,ended TEXT,
 state TEXT NOT NULL CHECK(state IN('dispatching','running','waiting_parent','completed','failed','cancelled','released','unknown')),
 reason TEXT,created INTEGER NOT NULL,CHECK((relationship='observe')=(scope IS NULL)),
 CHECK(fork_from IS NULL OR relationship='delegate'));
CREATE UNIQUE INDEX work_delegation_owner ON work_delegations(device,agent,session)
 WHERE session IS NOT NULL AND relationship!='observe' AND state NOT IN('completed','failed','cancelled','released');

-- A control written out to a record's native session, under the key of the call that issued it. It
-- is bound to the turn it was issued for (a prompt or watch opens its own), the Client input event
-- that carries it, if any, and the plugin revision that may carry it. pending, then writing in the
-- transaction that hands it to the plugin's pipe; sent when the plugin took it, refused when it never
-- reached the device, unknown when no answer came: the device journal is read by its key (reads,
-- read_at) until a status settles it under that key.
CREATE TABLE work_native_controls(key TEXT PRIMARY KEY,work TEXT NOT NULL REFERENCES work_delegations(work),
 issuer TEXT REFERENCES work_nodes(id),execution TEXT NOT NULL REFERENCES executions(id),event INTEGER REFERENCES events(id),
 turn TEXT NOT NULL,revision TEXT NOT NULL,intent TEXT NOT NULL CHECK(intent IN('prompt','watch','queue','steer','respond','cancel','detach')),
 body TEXT NOT NULL,state TEXT NOT NULL CHECK(state IN('pending','writing','unknown','sent','refused','settled')),
 attempts INTEGER NOT NULL DEFAULT 0,reads INTEGER NOT NULL DEFAULT 0,read_at INTEGER,receipt TEXT,created INTEGER NOT NULL,
 -- What a resume this prompt carries changed, put back if the device definitely refuses it.
 undo TEXT);
CREATE INDEX work_native_controls_open ON work_native_controls(work,state) WHERE state IN('pending','writing','unknown');
-- An erased Client input keeps no text in the control that carries it; one not yet written out never goes.
CREATE TRIGGER erase_native_control_input AFTER INSERT ON invalidated_sources BEGIN
 UPDATE work_native_controls SET body='{}' WHERE event=NEW.source;
END;

-- A native request a record waits on, in the turn that asked it. answer_at says who may answer it:
-- the parent Work (or its user), the parent with deny only, or the native terminal alone (an
-- observation's). resolved is final: the native side settled it before the answer did.
CREATE TABLE work_delegation_requests(work TEXT NOT NULL REFERENCES work_delegations(work),turn TEXT NOT NULL,permission TEXT NOT NULL,
 kind TEXT NOT NULL,tool TEXT,answer_at TEXT NOT NULL CHECK(answer_at IN('yuki_or_user','deny_only','native_terminal')),
 received INTEGER NOT NULL,answer_state TEXT NOT NULL CHECK(answer_state IN('open','answering','answered','resolved')),
 PRIMARY KEY(work,turn,permission));

-- #712: a Work whose accepted finish came while a native run under it still held its session. The
-- finish commits as accepted, from this execution and operation, once nothing under the Work holds one.
CREATE TABLE work_deferred_completions(work TEXT PRIMARY KEY REFERENCES work_nodes(id),execution TEXT NOT NULL REFERENCES executions(id),
 operation TEXT NOT NULL,summary TEXT NOT NULL);

-- Protocol objects: the immutable payloads a record's timeline shows. A ref names its owner: the
-- Work whose timeline holds it, or the execution a paid request showed it to.
CREATE TABLE work_protocol_objects(digest TEXT PRIMARY KEY,body TEXT NOT NULL,bytes INTEGER NOT NULL,prepared INTEGER NOT NULL);
CREATE TABLE work_protocol_refs(object TEXT NOT NULL REFERENCES work_protocol_objects(digest),owner TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN('work','reader')),PRIMARY KEY(object,kind,owner));
CREATE INDEX work_protocol_refs_owner ON work_protocol_refs(owner,kind);
CREATE TABLE work_delegation_events(work TEXT NOT NULL REFERENCES work_delegations(work),event_key TEXT NOT NULL,
 kind TEXT NOT NULL,object TEXT NOT NULL,fingerprint TEXT NOT NULL,late INTEGER NOT NULL CHECK(late IN(0,1)),
 received INTEGER NOT NULL,sequence INTEGER PRIMARY KEY AUTOINCREMENT,UNIQUE(work,event_key));
CREATE INDEX delegation_event_order ON work_delegation_events(work,sequence);

-- A parent's result marks one stable position in its child's event stream. An
-- interrupted resume restores the old terminal operation and its original
-- marker. Neither clocks nor progress received afterwards move that marker.
CREATE TABLE work_result_boundaries(
 work TEXT NOT NULL REFERENCES work_delegations(work),terminal_operation TEXT NOT NULL,
 mail INTEGER NOT NULL REFERENCES work_mail(id),status TEXT NOT NULL,
 through_event INTEGER NOT NULL,settled_by INTEGER REFERENCES work_delegation_events(sequence),
 PRIMARY KEY(work,terminal_operation));

-- A wait watches a result boundary, never the identity of the current
-- session holder. Re-parenting and refused prompts leave these rows intact.
CREATE TABLE work_delegation_watches(
 wait TEXT NOT NULL REFERENCES work_waits(id),work TEXT NOT NULL REFERENCES work_delegations(work),
 after_mail INTEGER NOT NULL,PRIMARY KEY(wait,work));

-- A closed Work keeps its timeline refs while it can still be resumed (#712), whichever of it and
-- its root closed first: a delegation or takeover record that was not cancelled, or a Work that
-- failed. A cancelled Work, an observation and a completed Work no one can resume let them go.
-- Readers keep theirs.
CREATE TRIGGER work_protocol_refs_closed AFTER UPDATE OF status ON work_nodes
WHEN NEW.status IN('completed','failed','cancelled') AND OLD.status IS NOT NEW.status AND (NEW.status='cancelled'
 OR EXISTS(SELECT 1 FROM work_delegations d WHERE d.work=NEW.id AND d.relationship='observe')
 OR (NEW.status='completed' AND NOT EXISTS(SELECT 1 FROM work_delegations d WHERE d.work=NEW.id))) BEGIN
 DELETE FROM work_protocol_refs WHERE kind='work' AND owner=NEW.id;
END;
-- v4's #740 rule: a closed Work takes no new timeline ref.
CREATE TRIGGER work_protocol_refs_open BEFORE INSERT ON work_protocol_refs
WHEN NEW.kind='work' AND EXISTS(SELECT 1 FROM work_nodes w WHERE w.id=NEW.owner AND w.status IN('completed','failed','cancelled')) BEGIN
 SELECT RAISE(IGNORE);
END;
