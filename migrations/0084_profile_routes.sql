-- Keep the consent nonce used by watchdog independent of Client 21's numeric revision.
CREATE TABLE proactive_versions(
 person TEXT PRIMARY KEY REFERENCES persons(id),
 revision INTEGER NOT NULL CHECK(revision>0)
);
INSERT INTO proactive_versions SELECT person,1 FROM proactive_routes;
CREATE TRIGGER proactive_version_insert AFTER INSERT ON proactive_routes BEGIN
 INSERT INTO proactive_versions VALUES(NEW.person,1)
 ON CONFLICT(person) DO UPDATE SET revision=revision+1;
END;
CREATE TRIGGER proactive_version_update AFTER UPDATE ON proactive_routes BEGIN
 UPDATE proactive_versions SET revision=revision+1 WHERE person=NEW.person;
END;
CREATE TABLE character_avatar_files(
 digest TEXT NOT NULL, pixels INTEGER NOT NULL CHECK(pixels IN (64,128,256,512,1024)),
 png BLOB NOT NULL, PRIMARY KEY(digest,pixels)
);
