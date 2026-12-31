-- What an upgrade of a Python Yuki deployment put into this store, so that another one adds only what is new.
-- `given` is what the source held for a row when it was last taken over, and `held` is what this store held
-- right after it. Neither is a copy: both are SHA-256 values, and both leave with the row they describe.
CREATE TABLE upgrade_imports(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 revision TEXT NOT NULL,
 last_event INTEGER NOT NULL,
 at INTEGER NOT NULL);
CREATE TABLE upgrade_rows(
 domain TEXT NOT NULL,
 source TEXT NOT NULL,
 target TEXT NOT NULL,
 given TEXT,
 held TEXT,
 PRIMARY KEY(domain,source));
CREATE INDEX upgrade_rows_target ON upgrade_rows(domain,target);
-- A memory taken over without its vector. The embedding worker leaves it alone until an operator asks for the
-- missing vectors, because an import must not start a paid request.
CREATE TABLE upgrade_vector_holds(
 fact TEXT PRIMARY KEY REFERENCES memory_facts(id),
 revision INTEGER NOT NULL);
-- A digest of an erased text is still derived from it.
CREATE TRIGGER forget_upgrade_fact AFTER UPDATE OF status ON memory_facts WHEN NEW.status='erased' BEGIN
 UPDATE upgrade_rows SET given=NULL,held=NULL WHERE domain='memory_facts' AND target=NEW.id;
 DELETE FROM upgrade_vector_holds WHERE fact=NEW.id;
END;
CREATE TRIGGER forget_upgrade_person AFTER INSERT ON forgotten_people BEGIN
 UPDATE upgrade_rows SET given=NULL,held=NULL WHERE domain='persons' AND target=NEW.person;
 UPDATE upgrade_rows SET given=NULL,held=NULL WHERE domain='account_assignments'
  AND target IN(SELECT id FROM assignments WHERE original_person=NEW.person);
 UPDATE upgrade_rows SET given=NULL,held=NULL WHERE domain='memory_profiles' AND target GLOB NEW.person||':*';
 UPDATE upgrade_rows SET given=NULL,held=NULL WHERE domain='memory_episode_indexes' AND target='private:'||NEW.person;
END;
