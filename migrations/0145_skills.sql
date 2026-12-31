-- Skills: how one kind of work is done, as Yuki 4.2.1 keeps them. A skill belongs to its teacher and to the
-- teacher's own private chat until an administrator approves it for everybody. Every text it ever had stays
-- as a version, until the message that taught it is withdrawn. Times are Unix milliseconds.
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
 -- Both empty once a message the words came from was withdrawn. The number is never used again.
 purpose TEXT CHECK(length(purpose) BETWEEN 1 AND 1024),
 body TEXT,
 author TEXT REFERENCES persons(id),
 source INTEGER REFERENCES events(id),
 created INTEGER NOT NULL,
 -- Whether it was ever the current text of a common skill. Only such a one may take over for everybody.
 public INTEGER NOT NULL DEFAULT 0 CHECK(public IN(0,1)),
 PRIMARY KEY(skill,version),
 CHECK((purpose IS NULL)=(body IS NULL))
);
CREATE TRIGGER skill_version_public AFTER INSERT ON skill_versions
WHEN EXISTS(SELECT 1 FROM skills WHERE id=NEW.skill AND common AND version=NEW.version) BEGIN
 UPDATE skill_versions SET public=1 WHERE skill=NEW.skill AND version=NEW.version;
END;
CREATE TRIGGER skill_approved AFTER UPDATE OF common ON skills WHEN NEW.common AND NOT OLD.common BEGIN
 UPDATE skill_versions SET public=1 WHERE skill=NEW.id AND version=NEW.version;
END;
-- Every message whose words a version holds: the one that wrote it, and those of the version it took a part from.
CREATE TABLE skill_version_sources(
 skill INTEGER NOT NULL,
 version INTEGER NOT NULL,
 source INTEGER NOT NULL REFERENCES events(id),
 PRIMARY KEY(source,skill,version),
 FOREIGN KEY(skill,version) REFERENCES skill_versions(skill,version) ON DELETE CASCADE
) WITHOUT ROWID;
CREATE INDEX skill_version_sources_version ON skill_version_sources(skill,version);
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
END;
-- A forgotten person's messages: only the pointer goes, and the triggers above settle what they taught.
CREATE TRIGGER forget_skill_source AFTER INSERT ON invalidated_sources
WHEN EXISTS(SELECT 1 FROM person_forgets WHERE watermark=NEW.watermark AND requested=NEW.subject) BEGIN
 UPDATE skill_versions SET source=NULL WHERE source=NEW.source;
 DELETE FROM skill_version_sources WHERE source=NEW.source;
END;
-- One message withdrawn by a person who stays: the versions with its words lose them and leave the directory.
-- When the current one is among them, the latest version left takes over: for a common skill the latest that was
-- public before, and without one it is its teacher's own again. A skill nothing can take over for goes.
CREATE TRIGGER withdraw_skill_source AFTER INSERT ON invalidated_sources
WHEN NOT EXISTS(SELECT 1 FROM person_forgets WHERE watermark=NEW.watermark AND requested=NEW.subject)
 AND EXISTS(SELECT 1 FROM skill_version_sources WHERE source=NEW.source) BEGIN
 UPDATE skill_directories SET entries=(SELECT json_group_array(json(e.value)) FROM json_each(skill_directories.entries) e
  WHERE json_extract(e.value,'$[0]') NOT IN(SELECT s.name FROM skills s JOIN skill_version_sources o ON o.skill=s.id
   WHERE o.source=NEW.source));
 UPDATE skill_versions SET purpose=NULL,body=NULL,source=nullif(source,NEW.source)
  WHERE (skill,version) IN(SELECT skill,version FROM skill_version_sources WHERE source=NEW.source);
 DELETE FROM skills WHERE id IN(SELECT skill FROM skill_version_sources WHERE source=NEW.source)
  AND NOT EXISTS(SELECT 1 FROM skill_versions v WHERE v.skill=skills.id AND v.body IS NOT NULL
   AND (v.public OR v.version=skills.version OR skills.teacher IS NOT NULL));
 UPDATE skills SET
  common=common AND EXISTS(SELECT 1 FROM skill_versions v WHERE v.skill=skills.id AND v.body IS NOT NULL AND v.public),
  version=coalesce(
   (SELECT max(v.version) FROM skill_versions v WHERE v.skill=skills.id AND v.body IS NOT NULL AND v.public AND skills.common),
   (SELECT max(v.version) FROM skill_versions v WHERE v.skill=skills.id AND v.body IS NOT NULL))
  WHERE id IN(SELECT skill FROM skill_version_sources WHERE source=NEW.source)
   AND EXISTS(SELECT 1 FROM skill_versions v WHERE v.skill=skills.id AND v.version=skills.version AND v.body IS NULL);
 DELETE FROM skill_version_sources WHERE source=NEW.source;
END;
