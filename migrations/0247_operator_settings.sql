-- A setting may also be changed by an operator, who is nobody's person: the change names their principal instead,
-- and only the same principal takes it back.
CREATE TABLE chat_changes_next(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 -- The message that asked, with the tool call when Yuki ran it for them; an operator's request. One request changes once.
 source TEXT NOT NULL UNIQUE,
 actor TEXT REFERENCES persons(id),
 command TEXT NOT NULL,
 target TEXT NOT NULL,
 before TEXT NOT NULL CHECK(json_valid(before)),
 after TEXT NOT NULL CHECK(json_valid(after)),
 detail TEXT NOT NULL CHECK(json_valid(detail)),
 at INTEGER NOT NULL,
 principal TEXT,
 CHECK((actor IS NULL)<>(principal IS NULL))
);
INSERT INTO chat_changes_next(id,source,actor,command,target,before,after,detail,at)
 SELECT id,source,actor,command,target,before,after,detail,at FROM chat_changes;
-- A number that was given once is never given again, erased ones included.
DELETE FROM sqlite_sequence WHERE name='chat_changes_next';
INSERT INTO sqlite_sequence(name,seq) SELECT 'chat_changes_next',seq FROM sqlite_sequence WHERE name='chat_changes';
DROP TRIGGER erase_chat_changes;
DROP TABLE chat_changes;
ALTER TABLE chat_changes_next RENAME TO chat_changes;
CREATE INDEX chat_changes_by_target ON chat_changes(target,id);
CREATE INDEX chat_changes_by_actor ON chat_changes(actor,id);
CREATE TRIGGER erase_chat_changes AFTER INSERT ON forgotten_people BEGIN
 UPDATE chat_commands SET line=NULL,seen=NULL WHERE event IN(SELECT id FROM events WHERE raw_actor=NEW.person);
 DELETE FROM config_overrides WHERE scope='user' AND scope_id=NEW.person;
 DELETE FROM config_versions WHERE scope='user' AND scope_id=NEW.person;
 DELETE FROM chat_changes WHERE actor=NEW.person OR target=NEW.person OR json_extract(detail,'$.scope_id')=NEW.person;
END;
