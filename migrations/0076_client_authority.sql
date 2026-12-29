-- Preserve original device IDs referenced by native operation receipts after removing chat credentials.
CREATE TABLE deleted_chat_devices(
    device TEXT PRIMARY KEY REFERENCES personal_devices(id),
    deleted INTEGER NOT NULL
);
CREATE TRIGGER deleted_chat_device_is_final BEFORE UPDATE OF token_hash, revoked, label ON personal_devices
WHEN EXISTS(SELECT 1 FROM deleted_chat_devices WHERE device=OLD.id)
AND (NEW.token_hash!=OLD.token_hash OR NEW.revoked IS NOT OLD.revoked OR NEW.label!=OLD.label)
BEGIN SELECT RAISE(ABORT,'deleted chat credential'); END;

-- Location changes are independent from the work source and from deliveries already admitted.
CREATE TABLE personal_work_moves(
    id TEXT PRIMARY KEY,
    work TEXT NOT NULL REFERENCES work_nodes(id),
    destination TEXT NOT NULL REFERENCES entries(id),
    generation INTEGER NOT NULL,
    previous TEXT REFERENCES personal_work_moves(id),
    event INTEGER NOT NULL REFERENCES events(id),
    UNIQUE(work, previous)
);
CREATE UNIQUE INDEX first_work_move ON personal_work_moves(work) WHERE previous IS NULL;
CREATE INDEX previous_work_move ON personal_work_moves(previous);

-- An inbox grant never conveys a native agent, full computer access or update authority.
CREATE TABLE personal_computer_grants(
    id TEXT PRIMARY KEY,
    device TEXT NOT NULL REFERENCES personal_devices(id),
    owner TEXT NOT NULL REFERENCES persons(id),
    grantee TEXT NOT NULL REFERENCES persons(id) CHECK(grantee<>owner),
    label TEXT NOT NULL,
    created INTEGER NOT NULL,
    revoked INTEGER
);
CREATE UNIQUE INDEX standing_inbox_grant ON personal_computer_grants(device,grantee) WHERE revoked IS NULL;
CREATE INDEX received_inbox_grant ON personal_computer_grants(grantee);
CREATE TABLE personal_grant_requests(
    issuer TEXT NOT NULL REFERENCES personal_devices(id),
    operation TEXT NOT NULL,
    digest TEXT NOT NULL,
    grant_id TEXT NOT NULL REFERENCES personal_computer_grants(id),
    PRIMARY KEY(issuer,operation)
);
CREATE TABLE installation_offers(
    token TEXT PRIMARY KEY,
    device TEXT NOT NULL REFERENCES personal_devices(id),
    item TEXT NOT NULL,
    target TEXT NOT NULL CHECK(json_valid(target)),
    UNIQUE(device,item)
);
CREATE TABLE installation_operations(
    id TEXT PRIMARY KEY,
    device TEXT NOT NULL REFERENCES personal_devices(id),
    person TEXT NOT NULL REFERENCES persons(id),
    token TEXT NOT NULL,
    target TEXT NOT NULL CHECK(json_valid(target)),
    status TEXT NOT NULL CHECK(status IN ('pending','running','succeeded','failed','unknown')),
    detail TEXT NOT NULL,
    expires INTEGER NOT NULL,
    updated INTEGER NOT NULL
);
CREATE UNIQUE INDEX active_installation_operation ON installation_operations(token) WHERE status IN ('pending','running');
CREATE INDEX installation_queue ON installation_operations(device,status);
CREATE TABLE installation_selections(
    person TEXT NOT NULL REFERENCES persons(id),
    request TEXT NOT NULL,
    operation TEXT NOT NULL REFERENCES installation_operations(id),
    PRIMARY KEY(person,request)
);
CREATE TRIGGER revoked_installation AFTER UPDATE OF revoked ON personal_devices
WHEN NEW.revoked IS NOT NULL AND OLD.revoked IS NULL BEGIN
    DELETE FROM installation_offers WHERE device=NEW.id;
    UPDATE installation_operations SET status='failed',detail='device_revoked',updated=unixepoch()
        WHERE device=NEW.id AND status='pending';
END;

-- Freeze only unaddressed Work sends at admission. Explicit targets, replies
-- and previously admitted operations keep their original routes.
CREATE TABLE personal_send_moves(
    execution TEXT NOT NULL,
    operation TEXT NOT NULL,
    location TEXT NOT NULL REFERENCES personal_work_moves(id),
    PRIMARY KEY(execution,operation),
    FOREIGN KEY(execution,operation) REFERENCES operations(namespace,operation_id)
);
CREATE TRIGGER freeze_work_send AFTER INSERT ON operations
WHEN NEW.action='external' AND NEW.target='send' AND NEW.state='intent'
 AND CASE WHEN json_valid(NEW.payload) THEN
    json_extract(NEW.payload,'$.target') IS NULL
    AND json_extract(NEW.payload,'$.reply_to') IS NULL
    AND json_extract(NEW.payload,'$.reply_to_event_id') IS NULL ELSE 0 END
BEGIN
    INSERT INTO personal_send_moves
    SELECT NEW.namespace,NEW.operation_id,m.id
    FROM work_runs r JOIN work_nodes n ON n.id=r.work
    JOIN personal_work_moves m ON m.work=n.root
    WHERE r.execution=NEW.namespace
      AND NOT EXISTS(SELECT 1 FROM personal_work_moves newer WHERE newer.previous=m.id);
END;
