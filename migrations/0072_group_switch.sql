-- Reader 72. A group's one switch is apart from the Bot that answers it. A configured group the
-- switch found unpinned keeps no pin (stage NULL) and is routed by configuration, on or off. A
-- switch receipt records its action, so a replay under the same native message answers only the
-- same action. A plugin command its group closed before dispatch settles as refused, unsent.
PRAGMA defer_foreign_keys=ON;
PRAGMA legacy_alter_table=ON;
CREATE TABLE unpinned_recovered_groups (
    namespace TEXT NOT NULL, native_group TEXT NOT NULL, stage TEXT REFERENCES assignments(id),
    enabled INTEGER NOT NULL CHECK(enabled IN(0,1)), revision INTEGER NOT NULL CHECK(revision>=1),
    PRIMARY KEY(namespace,native_group)
);
INSERT INTO unpinned_recovered_groups SELECT namespace,native_group,stage,enabled,revision FROM recovered_groups;
DROP TABLE recovered_groups;
ALTER TABLE unpinned_recovered_groups RENAME TO recovered_groups;
CREATE TABLE refusable_host_command_events(event INTEGER PRIMARY KEY REFERENCES events(id),plugin TEXT NOT NULL REFERENCES host_installations(plugin),
 path TEXT NOT NULL,execution TEXT REFERENCES executions(id),generation TEXT,
 state TEXT NOT NULL CHECK(state IN('queued','unavailable','complete','unknown','refused')),reply_state TEXT);
INSERT INTO refusable_host_command_events SELECT event,plugin,path,execution,generation,state,reply_state FROM host_command_events;
DROP TABLE host_command_events;
ALTER TABLE refusable_host_command_events RENAME TO host_command_events;
CREATE TRIGGER private_command_history AFTER INSERT ON host_command_events BEGIN
 UPDATE history_items SET visible=0,revision=revision+1 WHERE source_event=NEW.event;
END;
PRAGMA legacy_alter_table=OFF;
CREATE TEMP TABLE validated_group_switch_refs(count INTEGER CHECK(count=0));
INSERT INTO validated_group_switch_refs SELECT count(*) FROM pragma_foreign_key_check;
DROP TABLE validated_group_switch_refs;
PRAGMA defer_foreign_keys=OFF;

ALTER TABLE group_recovery_receipts ADD COLUMN action TEXT NOT NULL DEFAULT 'enable' CHECK(action IN('enable','disable'));
UPDATE group_recovery_receipts SET action='disable' WHERE json_extract(after_state,'$[2]')=0;
