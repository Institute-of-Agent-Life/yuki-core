-- Reader 185. Every place the settings name is listed at a start, also one that holds nothing yet. Only a place that
-- was used keeps a forget or a deletion open while it cannot be read. The places listed before this were all used.
-- A place is listed under its real folder.
ALTER TABLE command_secret_places ADD COLUMN used INTEGER NOT NULL DEFAULT 1 CHECK(used IN(0,1));
-- Other spellings a place was found under, by a link or by `..`. They still name it while it cannot be read.
CREATE TABLE command_secret_aliases(
 spelling TEXT PRIMARY KEY,
 place TEXT NOT NULL REFERENCES command_secret_places(path) ON DELETE CASCADE
);
CREATE INDEX command_secret_alias_place ON command_secret_aliases(place);
-- A forgotten person, for each listed place that was not checked since. A place found later gets its own rows.
DROP TRIGGER erase_command_secrets;
ALTER TABLE pending_secret_erasures RENAME TO earlier_secret_erasures;
CREATE TABLE pending_secret_erasures(
 place TEXT NOT NULL REFERENCES command_secret_places(path) ON DELETE CASCADE,
 person TEXT NOT NULL REFERENCES persons(id),
 PRIMARY KEY(place,person)
);
INSERT INTO pending_secret_erasures SELECT p.path,e.person FROM command_secret_places p,earlier_secret_erasures e;
DROP TABLE earlier_secret_erasures;
CREATE TRIGGER erase_command_secrets AFTER INSERT ON forgotten_people BEGIN
 INSERT OR IGNORE INTO pending_secret_erasures SELECT path,NEW.person FROM command_secret_places;
END;
-- A name its owner deleted while this used place could not be read, so that the saves there have no known id.
-- A save in the place settles its rows first: what is under a name here was saved before the delete.
CREATE TABLE pending_secret_deletes(
 place TEXT NOT NULL REFERENCES command_secret_places(path) ON DELETE CASCADE,
 person TEXT NOT NULL,
 name TEXT NOT NULL,
 PRIMARY KEY(place,person,name)
);
