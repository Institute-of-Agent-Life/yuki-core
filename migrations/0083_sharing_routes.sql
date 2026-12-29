-- A share grants one catalog instance only. Never migrate a running delegation
-- to a later grant for the same recipient.
CREATE TABLE agent_shares(
    id TEXT PRIMARY KEY,
    instance TEXT NOT NULL REFERENCES agent_instances(id),
    provider TEXT NOT NULL REFERENCES persons(id),
    grantee TEXT NOT NULL REFERENCES persons(id),
    label TEXT NOT NULL CHECK(length(trim(label)) BETWEEN 1 AND 128),
    created INTEGER NOT NULL,
    revoked INTEGER,
    CHECK(provider <> grantee)
);
CREATE UNIQUE INDEX active_agent_share ON agent_shares(instance,grantee) WHERE revoked IS NULL;
CREATE INDEX agent_share_provider ON agent_shares(provider,created);
CREATE TABLE agent_share_runs(
    work TEXT PRIMARY KEY REFERENCES work_delegations(work),
    grant_id TEXT NOT NULL REFERENCES agent_shares(id)
);
CREATE INDEX agent_run_grant ON agent_share_runs(grant_id);
CREATE VIEW agent_share_status AS
SELECT g.*, i.device, i.local_id, json_extract(i.catalog,'$.driver') AS driver,
       p.name AS provider_name, r.name AS grantee_name,
       CASE WHEN g.revoked IS NOT NULL THEN 'revoked'
            WHEN d.revoked IS NOT NULL OR d.purpose<>'connector' OR NOT owner.enabled
              OR coalesce(owner.current_root,owner.id)<>g.provider OR NOT p.enabled
              OR p.current_root IS NOT NULL OR NOT r.enabled OR r.current_root IS NOT NULL
              THEN 'device_revoked'
            WHEN i.removed THEN 'instance_removed'
            ELSE 'active' END AS state
FROM agent_shares g JOIN agent_instances i ON i.id=g.instance
JOIN personal_devices d ON i.device=d.id JOIN device_origins o ON d.id=o.device_id
JOIN persons owner ON owner.id=o.original_person JOIN persons p ON p.id=g.provider
JOIN persons r ON r.id=g.grantee;
CREATE TABLE personal_prompt_cancellations(
    event INTEGER PRIMARY KEY REFERENCES events(id), result TEXT NOT NULL
);
CREATE TRIGGER erase_prompt_cancellation AFTER INSERT ON invalidated_sources BEGIN
    DELETE FROM personal_prompt_cancellations WHERE event=NEW.source;
END;

-- Native IDs are reusable. Keep the Client ID stable across VACUUM and restarts.
CREATE TABLE agent_permission_ids(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work TEXT NOT NULL, turn TEXT NOT NULL, permission TEXT NOT NULL,
    UNIQUE(work,turn,permission),
    FOREIGN KEY(work,turn,permission) REFERENCES work_delegation_requests(work,turn,permission) ON DELETE CASCADE
);
INSERT INTO agent_permission_ids(work,turn,permission)
    SELECT work,turn,permission FROM work_delegation_requests ORDER BY received,work,turn,permission;
CREATE TRIGGER client_permission AFTER INSERT ON work_delegation_requests BEGIN
    INSERT INTO agent_permission_ids(work,turn,permission) VALUES(NEW.work,NEW.turn,NEW.permission);
END;
CREATE VIEW client_native_permissions AS
SELECT p.id,r.* FROM agent_permission_ids p JOIN work_delegation_requests r USING(work,turn,permission);
