-- Settings an administrator stored in chat. The value is written as its environment variable would be.
CREATE TABLE config_overrides(
 key TEXT NOT NULL,
 scope TEXT NOT NULL CHECK(scope IN('global','group','user')),
 -- The group's space or the person; empty for everybody.
 scope_id TEXT NOT NULL DEFAULT '',
 value TEXT NOT NULL,
 PRIMARY KEY(key,scope,scope_id),
 CHECK((scope='global')=(scope_id=''))
);
-- How often a setting changed in one scope, taking a value back included. It names nobody who changed it, so it
-- outlives them, and a rollback compares it.
CREATE TABLE config_versions(
 key TEXT NOT NULL,
 scope TEXT NOT NULL,
 scope_id TEXT NOT NULL,
 version INTEGER NOT NULL CHECK(version>0),
 PRIMARY KEY(key,scope,scope_id)
);
-- What a management command changed, in one numbering: `changes` lists it, `config history` its settings, and
-- `undo` and `config rollback` go back over it. Content is never kept here, only what it takes to go back.
CREATE TABLE chat_changes(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 -- The message that asked, with the tool call when Yuki ran it for them. One request changes once.
 source TEXT NOT NULL UNIQUE,
 actor TEXT NOT NULL REFERENCES persons(id),
 command TEXT NOT NULL,
 target TEXT NOT NULL,
 before TEXT NOT NULL CHECK(json_valid(before)),
 after TEXT NOT NULL CHECK(json_valid(after)),
 detail TEXT NOT NULL CHECK(json_valid(detail)),
 at INTEGER NOT NULL
);
CREATE INDEX chat_changes_by_target ON chat_changes(target,id);
CREATE INDEX chat_changes_by_actor ON chat_changes(actor,id);
CREATE TRIGGER erase_chat_changes AFTER INSERT ON forgotten_people BEGIN
 UPDATE chat_commands SET line=NULL,seen=NULL WHERE event IN(SELECT id FROM events WHERE raw_actor=NEW.person);
 DELETE FROM config_overrides WHERE scope='user' AND scope_id=NEW.person;
 DELETE FROM config_versions WHERE scope='user' AND scope_id=NEW.person;
 DELETE FROM chat_changes WHERE actor=NEW.person OR target=NEW.person OR json_extract(detail,'$.scope_id')=NEW.person;
END;
-- An irreversible command Yuki was asked for in an ordinary message. The message is no command, so its line is
-- kept here until its sender confirms it.
ALTER TABLE chat_commands ADD COLUMN line TEXT;
-- What its preview was made from: identifiers and versions the write compares, never a name or a text.
ALTER TABLE chat_commands ADD COLUMN seen TEXT CHECK(json_valid(seen));
-- A paid trial of a model, recorded before it is sent. One request tries a model once, whatever becomes of it.
CREATE TABLE chat_trials(
 source TEXT NOT NULL,
 profile TEXT NOT NULL,
 -- Empty until its outcome is known.
 result TEXT CHECK(json_valid(result)),
 PRIMARY KEY(source,profile)
);
