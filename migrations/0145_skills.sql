-- Skills: how one kind of work is done, as Yuki 4.2.1 keeps them. A skill belongs to its teacher and to the
-- teacher's own private chat until an administrator approves it for everybody. Every text it ever had stays
-- as a version. Times are Unix milliseconds.
CREATE TABLE skills(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 name TEXT NOT NULL UNIQUE CHECK(length(name) BETWEEN 1 AND 64),
 status TEXT NOT NULL DEFAULT 'active' CHECK(status IN('active','retired')),
 common INTEGER NOT NULL DEFAULT 0 CHECK(common IN(0,1)),
 pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN(0,1)),
 version INTEGER NOT NULL DEFAULT 0 CHECK(version>=0),
 -- Empty once the teacher was forgotten: an approved skill outlives them.
 teacher TEXT REFERENCES persons(id),
 source_url TEXT,
 last_used INTEGER,
 uses INTEGER NOT NULL DEFAULT 0 CHECK(uses>=0),
 created INTEGER NOT NULL,
 updated INTEGER NOT NULL,
 CHECK(common OR teacher IS NOT NULL)
);
CREATE INDEX skills_teacher ON skills(teacher);
CREATE TABLE skill_versions(
 skill INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
 version INTEGER NOT NULL CHECK(version>0),
 purpose TEXT NOT NULL CHECK(length(purpose) BETWEEN 1 AND 1024),
 body TEXT NOT NULL,
 author TEXT REFERENCES persons(id),
 source INTEGER REFERENCES events(id),
 created INTEGER NOT NULL,
 PRIMARY KEY(skill,version)
);
CREATE INDEX skill_versions_source ON skill_versions(source) WHERE source IS NOT NULL;
-- What an irreversible skill command showed before its sender confirms it: the exact text of an install, or
-- the exact version of a delete. The confirmation runs this row, never the link or the name again.
CREATE TABLE skill_reviews(
 event INTEGER PRIMARY KEY REFERENCES events(id),
 person TEXT NOT NULL REFERENCES persons(id),
 line TEXT NOT NULL,
 skill INTEGER,
 version INTEGER,
 source_url TEXT,
 name TEXT NOT NULL,
 purpose TEXT,
 body TEXT,
 -- The digest of everything its sender was shown under this number.
 shown TEXT NOT NULL,
 CHECK((skill IS NULL)=(version IS NULL) AND (skill IS NULL)=(source_url IS NOT NULL)),
 CHECK((source_url IS NULL)=(purpose IS NULL) AND (source_url IS NULL)=(body IS NULL))
);
-- The directory as prompts show it: everybody's without a person, and one for each teacher's private chat.
-- Only the end of a Dream writes it.
CREATE TABLE skill_directories(
 id INTEGER PRIMARY KEY,
 person TEXT UNIQUE REFERENCES persons(id),
 entries TEXT NOT NULL CHECK(json_valid(entries)),
 published INTEGER NOT NULL
);
CREATE TRIGGER forget_skills AFTER INSERT ON forgotten_people BEGIN
 DELETE FROM skill_reviews WHERE person=NEW.person;
 DELETE FROM skill_directories WHERE person=NEW.person;
 DELETE FROM skills WHERE teacher=NEW.person AND NOT common;
 UPDATE skills SET teacher=NULL WHERE teacher=NEW.person;
 UPDATE skill_versions SET author=NULL WHERE author=NEW.person;
END;
CREATE TRIGGER erase_skill_source AFTER INSERT ON invalidated_sources BEGIN
 DELETE FROM skill_reviews WHERE event=NEW.source;
 UPDATE skill_versions SET source=NULL WHERE source=NEW.source;
END;
