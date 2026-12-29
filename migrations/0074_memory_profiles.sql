-- Reader 74. Layered memory P4 person profiles, mapped by meaning from upstream 0164, 0166 and 0181. A profile is
-- one person's public or private view, owned by that person's ID as written, never by a name; its versions
-- are whole snapshots of entries and topics written in one pass. These tables are derived from the facts:
-- dropping them loses no fact. 0067 never had person core sets, so nothing is converted here.
CREATE TABLE memory_profiles(
 person TEXT NOT NULL REFERENCES persons(id),
 audience TEXT NOT NULL CHECK(audience IN('public','private')),
 version INTEGER NOT NULL DEFAULT 0 CHECK(version>=0),
 prompt_before_version INTEGER CHECK(prompt_before_version IS NULL OR prompt_before_version>=0),
 signature TEXT CHECK(signature IS NULL OR length(signature)=64),
 attempted_at TEXT, locked INTEGER NOT NULL DEFAULT 0 CHECK(locked IN(0,1)),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 PRIMARY KEY(person,audience));
-- Prompt projections use the first version and ordered member list seen
-- before any pending edit. A successful Dream publishes them together.
CREATE INDEX pending_memory_profiles ON memory_profiles(person,audience)
 WHERE prompt_before_version IS NOT NULL;
CREATE TRIGGER hold_profile_version AFTER UPDATE OF version ON memory_profiles
 WHEN NEW.version!=OLD.version AND OLD.prompt_before_version IS NULL BEGIN
 UPDATE memory_profiles SET prompt_before_version=OLD.version
 WHERE person=NEW.person AND audience=NEW.audience;
END;
CREATE TABLE memory_prompt_members(
 space TEXT PRIMARY KEY NOT NULL,
 person_ids TEXT NOT NULL CHECK(json_valid(person_ids) AND json_type(person_ids)='array'));
CREATE TABLE memory_profile_versions(
 person TEXT NOT NULL, audience TEXT NOT NULL, version INTEGER NOT NULL CHECK(version>=1),
 entries TEXT NOT NULL CHECK(json_valid(entries) AND json_type(entries)='array'),
 topics TEXT NOT NULL CHECK(json_valid(topics) AND json_type(topics)='array'),
 source TEXT NOT NULL CHECK(source IN('dream','owner','program')),
 reason TEXT NOT NULL CHECK(length(reason)>0),
 run TEXT REFERENCES memory_dream_runs(id), created_at TEXT NOT NULL,
 PRIMARY KEY(person,audience,version),
 FOREIGN KEY(person,audience) REFERENCES memory_profiles(person,audience));
-- Who a profile belongs to and which audience it serves never change: no write, conversion or merge turns a
-- private profile into a public one or hands a profile to another person.
CREATE TRIGGER memory_profile_identity BEFORE UPDATE OF person,audience ON memory_profiles BEGIN
 SELECT RAISE(ABORT,'profile_identity_immutable');
END;
CREATE TRIGGER memory_profile_version_identity BEFORE UPDATE OF person,audience,version,source,run,created_at
 ON memory_profile_versions BEGIN
 SELECT RAISE(ABORT,'profile_identity_immutable');
END;
-- Each version's entries and topics have the shape the profile reader decodes: objects with their text and a
-- non-empty list of integer fact IDs, and nothing else; a malformed snapshot is refused as it is written. The CASE
-- order keeps each JSON path off an element that is not an object.
CREATE TRIGGER memory_profile_version_shape BEFORE INSERT ON memory_profile_versions
 WHEN (json_valid(NEW.entries) AND json_type(NEW.entries)='array' AND EXISTS(SELECT 1 FROM json_each(NEW.entries) e
   WHERE CASE WHEN e.type<>'object' THEN 1
    WHEN EXISTS(SELECT 1 FROM json_each(e.value) k WHERE k.key NOT IN('section','text','fact_ids','predecessors')) THEN 1
    WHEN coalesce(json_type(e.value,'$.section'),'null') NOT IN('null','text') THEN 1
    WHEN json_type(e.value,'$.text') IS NOT 'text' THEN 1
    WHEN json_type(e.value,'$.fact_ids') IS NOT 'array' OR json_array_length(e.value,'$.fact_ids')=0 THEN 1
    WHEN EXISTS(SELECT 1 FROM json_each(e.value,'$.fact_ids') n WHERE n.type<>'integer') THEN 1
    WHEN coalesce(json_type(e.value,'$.predecessors'),'array')<>'array' THEN 1
    WHEN EXISTS(SELECT 1 FROM json_each(e.value,'$.predecessors') n WHERE n.type<>'integer') THEN 1
    ELSE 0 END))
 OR (json_valid(NEW.topics) AND json_type(NEW.topics)='array' AND EXISTS(SELECT 1 FROM json_each(NEW.topics) e
   WHERE CASE WHEN e.type<>'object' THEN 1
    WHEN EXISTS(SELECT 1 FROM json_each(e.value) k WHERE k.key NOT IN('text','fact_ids','predecessors')) THEN 1
    WHEN json_type(e.value,'$.text') IS NOT 'text' THEN 1
    WHEN json_type(e.value,'$.fact_ids') IS NOT 'array' OR json_array_length(e.value,'$.fact_ids')=0 THEN 1
    WHEN EXISTS(SELECT 1 FROM json_each(e.value,'$.fact_ids') n WHERE n.type<>'integer') THEN 1
    WHEN coalesce(json_type(e.value,'$.predecessors'),'array')<>'array' THEN 1
    WHEN EXISTS(SELECT 1 FROM json_each(e.value,'$.predecessors') n WHERE n.type<>'integer') THEN 1
    ELSE 0 END))
BEGIN
 SELECT RAISE(ABORT,'profile_shape_invalid');
END;
CREATE TABLE memory_space_members(
 space TEXT NOT NULL CHECK(length(space)>0), position INTEGER NOT NULL CHECK(position BETWEEN 1 AND 5),
 person TEXT NOT NULL REFERENCES persons(id), source TEXT NOT NULL CHECK(source IN('dream','owner')),
 run TEXT REFERENCES memory_dream_runs(id), updated_at TEXT NOT NULL,
 PRIMARY KEY(space,position), UNIQUE(space,person));
CREATE INDEX memory_space_members_person ON memory_space_members(person);
-- The newest event at a run's begin: the member window counts the messages after the previous finished run's
-- mark through this one, in admission order. NULL for runs that began before this reader.
ALTER TABLE memory_dream_runs ADD COLUMN events INTEGER CHECK(events IS NULL OR events>=0);
-- K10: forgetting a person takes the person's profiles, versions and list places whole.
CREATE TRIGGER forget_profiles AFTER INSERT ON forgotten_people BEGIN
 DELETE FROM memory_profile_versions WHERE person=NEW.person;
 DELETE FROM memory_profiles WHERE person=NEW.person;
 DELETE FROM memory_space_members WHERE person=NEW.person;
 UPDATE memory_prompt_members SET person_ids=(
   SELECT json_group_array(value) FROM (SELECT value FROM json_each(memory_prompt_members.person_ids)
     WHERE value!=NEW.person ORDER BY key))
 WHERE EXISTS(SELECT 1 FROM json_each(memory_prompt_members.person_ids) WHERE value=NEW.person);
END;
-- K10: an erased fact leaves every version that cited it or came by it (an entry or topic keeps in predecessors the
-- facts its IDs replaced), the citing entry or topic whole, and that version's reason, which may have quoted it. An
-- older element that is not an object cites nothing and stays as it is, so it never stops an erasure.
CREATE TRIGGER erase_profile_citations AFTER UPDATE OF status ON memory_facts WHEN NEW.status='erased' BEGIN
 -- The next edit may quote the line it removed in its reason. Clear it
 -- before the cited rows themselves disappear, including successor chains.
 UPDATE memory_profile_versions SET reason='（遗忘已清除）'
 WHERE EXISTS(
    SELECT 1 FROM memory_profile_versions prior,
      json_each(json_array(json(prior.entries),json(prior.topics))) part,
      json_each(part.value) e,
      json_each(CASE WHEN e.type='object' THEN e.value END) field,
      json_each(CASE WHEN field.type='array' THEN field.value END) n
    WHERE prior.person=memory_profile_versions.person AND prior.audience=memory_profile_versions.audience
      AND prior.version=memory_profile_versions.version-1 AND field.key IN('fact_ids','predecessors')
      AND n.value=NEW.number);
 UPDATE memory_profile_versions SET
  entries=(SELECT json_group_array(CASE WHEN x.type IN('object','array','true','false','null') THEN json(x.raw)
    ELSE x.value END) FROM (SELECT e.type,e.value,
    CASE e.type WHEN 'true' THEN 'true' WHEN 'false' THEN 'false' WHEN 'null' THEN 'null' ELSE e.value END AS raw
   FROM json_each(memory_profile_versions.entries) e
   WHERE NOT EXISTS(SELECT 1 FROM json_each(CASE WHEN e.type='object' THEN e.value END,'$.fact_ids') n
     WHERE n.value=NEW.number)
    AND NOT EXISTS(SELECT 1 FROM json_each(CASE WHEN e.type='object' THEN e.value END,'$.predecessors') n
     WHERE n.value=NEW.number) ORDER BY e.key) x),
  topics=(SELECT json_group_array(CASE WHEN x.type IN('object','array','true','false','null') THEN json(x.raw)
    ELSE x.value END) FROM (SELECT e.type,e.value,
    CASE e.type WHEN 'true' THEN 'true' WHEN 'false' THEN 'false' WHEN 'null' THEN 'null' ELSE e.value END AS raw
   FROM json_each(memory_profile_versions.topics) e
   WHERE NOT EXISTS(SELECT 1 FROM json_each(CASE WHEN e.type='object' THEN e.value END,'$.fact_ids') n
     WHERE n.value=NEW.number)
    AND NOT EXISTS(SELECT 1 FROM json_each(CASE WHEN e.type='object' THEN e.value END,'$.predecessors') n
     WHERE n.value=NEW.number) ORDER BY e.key) x),
  reason='（遗忘已清除）'
 WHERE EXISTS(SELECT 1 FROM json_each(memory_profile_versions.entries) e
   JOIN json_each(CASE WHEN e.type='object' THEN e.value END,'$.fact_ids') n WHERE n.value=NEW.number)
  OR EXISTS(SELECT 1 FROM json_each(memory_profile_versions.entries) e
   JOIN json_each(CASE WHEN e.type='object' THEN e.value END,'$.predecessors') n WHERE n.value=NEW.number)
  OR EXISTS(SELECT 1 FROM json_each(memory_profile_versions.topics) e
   JOIN json_each(CASE WHEN e.type='object' THEN e.value END,'$.fact_ids') n WHERE n.value=NEW.number)
  OR EXISTS(SELECT 1 FROM json_each(memory_profile_versions.topics) e
   JOIN json_each(CASE WHEN e.type='object' THEN e.value END,'$.predecessors') n WHERE n.value=NEW.number);
END;
