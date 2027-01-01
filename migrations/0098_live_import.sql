-- The one upgrade of a Python Yuki deployment that filled this store. The receipt beside the store counts only
-- together with this row: `source_sha256` is the settled database it was read from.
CREATE TABLE upgrade_imports(
 operation TEXT PRIMARY KEY,
 source_sha256 TEXT NOT NULL,
 revision TEXT NOT NULL,
 last_event INTEGER NOT NULL,
 at INTEGER NOT NULL,
 -- When tasks and night work of this store first ran. Until then every start counts what fell due as over.
 opened INTEGER);
-- Every number under which a Bot of the previous image had received or sent a message, by the period of its account.
-- `event` need not be in this store: a message that stayed behind is not answered when it arrives again either.
-- A platform gives one number to several messages, so the row says where, by whom and when: `room` is the group's own
-- number and `sender` the account, both empty where there is none, and `sent` says that Yuki wrote it.
CREATE TABLE upgrade_keys(
 receiver TEXT NOT NULL,
 native TEXT NOT NULL,
 event INTEGER NOT NULL,
 occurred INTEGER,
 room TEXT,
 topic TEXT,
 sent INTEGER NOT NULL,
 sender TEXT,
 PRIMARY KEY(receiver,native,event)) WITHOUT ROWID;
CREATE TRIGGER forget_upgrade_sender AFTER INSERT ON forgotten_people BEGIN
 UPDATE upgrade_keys SET sender=NULL WHERE sender IN(SELECT account_id FROM assignments WHERE original_person=NEW.person);
END;
-- Who shared which group when it was taken over. A message somebody once wrote there does not say so.
CREATE TABLE upgrade_members(
 person TEXT NOT NULL,
 space TEXT NOT NULL,
 PRIMARY KEY(person,space)) WITHOUT ROWID;
CREATE TRIGGER forget_upgrade_member AFTER INSERT ON forgotten_people BEGIN
 DELETE FROM upgrade_members WHERE person=NEW.person;
END;
-- A member of a group is somebody who was one in the previous image, or who has written in it since.
DROP VIEW memory_group_relations;
CREATE VIEW memory_group_relations AS SELECT coalesce(p.current_root,p.id) AS person,m.space FROM upgrade_members m
 JOIN persons p ON p.id=m.person AND p.enabled JOIN persons root ON root.id=coalesce(p.current_root,p.id) AND root.enabled
 UNION SELECT coalesce(p.current_root,p.id),d.space FROM events e JOIN entries d ON d.id=e.entry_id AND d.scope='group'
 JOIN persons p ON p.id=e.raw_actor AND p.enabled JOIN persons root ON root.id=coalesce(p.current_root,p.id) AND root.enabled
 WHERE e.id>(SELECT coalesce(max(last_event),0) FROM upgrade_imports)
 AND json_extract(e.envelope,'$.kind')='message' AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id);
-- A version of a memory taken over without its vector. The embedding worker leaves it alone until an operator
-- asks for the missing vectors, because an import must not start a paid request.
CREATE TABLE upgrade_vector_holds(
 fact TEXT NOT NULL REFERENCES memory_facts(id),
 revision INTEGER NOT NULL,
 PRIMARY KEY(fact,revision)) WITHOUT ROWID;
CREATE TRIGGER forget_upgrade_hold AFTER UPDATE OF status ON memory_facts WHEN NEW.status='erased' BEGIN
 DELETE FROM upgrade_vector_holds WHERE fact=NEW.id;
END;
