-- What a plugin keeps for itself between calls. A value may be one person's, and then goes with them.
CREATE TABLE plugin_state(
 plugin TEXT NOT NULL,
 namespace TEXT NOT NULL,
 key TEXT NOT NULL,
 value TEXT NOT NULL CHECK(json_valid(value)),
 version INTEGER NOT NULL CHECK(version>0),
 -- Whom it was written for. Merging them into somebody leaves it: who they are now is read from there.
 person TEXT REFERENCES persons(id),
 updated INTEGER NOT NULL,
 PRIMARY KEY(plugin,namespace,key)
);
CREATE INDEX plugin_state_by_person ON plugin_state(person);
CREATE TRIGGER erase_plugin_state AFTER INSERT ON forgotten_people BEGIN
 DELETE FROM plugin_state WHERE person=NEW.person;
END;
