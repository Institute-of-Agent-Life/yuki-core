-- Reader 67. Layered memory P1/P2.1, mapped by meaning from upstream 0162, 0163 and 0165. The sets
-- and index rows are derived views keyed by fact number: dropping them loses no fact, and they
-- rebuild from the facts. A finished Dream run moves the watermark of audiences without a row.
CREATE TABLE memory_resident_sets(
 owner_kind TEXT NOT NULL CHECK(owner_kind IN('space','self')),
 owner_space TEXT,
 fact_numbers TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(fact_numbers) AND json_type(fact_numbers)='array' AND json_array_length(fact_numbers)<=10),
 source TEXT NOT NULL CHECK(source IN('dream','owner') AND (owner_kind!='self' OR source='owner')),
 considered_through INTEGER NOT NULL DEFAULT 0 CHECK(considered_through>=0),
 revision INTEGER NOT NULL DEFAULT 0 CHECK(revision>=0),
 selected_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 CHECK((owner_kind='space')=(owner_space IS NOT NULL AND length(owner_space)>0)));
CREATE UNIQUE INDEX memory_resident_owner ON memory_resident_sets(owner_kind,coalesce(owner_space,''));
-- Episode titles: nullable without a default, so SQLite adds the column without rewriting rows.
ALTER TABLE memory_facts ADD COLUMN title TEXT;
CREATE TRIGGER erase_memory_title AFTER UPDATE OF status ON memory_facts WHEN NEW.status='erased' AND NEW.title IS NOT NULL BEGIN
 UPDATE memory_facts SET title=NULL WHERE id=NEW.id;
END;
CREATE TABLE memory_episode_indexes(
 owner_kind TEXT NOT NULL CHECK(owner_kind IN('private','space')),
 owner_id TEXT NOT NULL CHECK(length(owner_id)>0),
 recent TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(recent) AND json_type(recent)='array'),
 memorable TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(memorable) AND json_type(memorable)='array' AND json_array_length(memorable)<=10),
 months TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(months) AND json_type(months)='object'),
 through INTEGER NOT NULL DEFAULT 0 CHECK(through>=0),
 locked INTEGER NOT NULL DEFAULT 0 CHECK(locked IN(0,1)),
 revision INTEGER NOT NULL DEFAULT 0 CHECK(revision>=0),
 as_of TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 PRIMARY KEY(owner_kind,owner_id));
-- mark is the read watermark at begin, where audiences without a row start; floor is the lowest watermark any
-- audience reads from, where rewrites are followed back.
CREATE TABLE memory_dream_runs(
 id TEXT PRIMARY KEY NOT NULL, snapshot INTEGER NOT NULL CHECK(snapshot>=0), floor INTEGER NOT NULL CHECK(floor>=0),
 mark INTEGER NOT NULL CHECK(mark>=floor),
 status TEXT NOT NULL CHECK(status IN('running','completed','partial_failed','failed')),
 started_at TEXT NOT NULL, completed_at TEXT,
 CHECK((status='running')=(completed_at IS NULL)));
CREATE UNIQUE INDEX memory_dream_running ON memory_dream_runs(status) WHERE status='running';
-- A running run's bases and the caller's choices, which no reader reads and which hold nothing derived: begin
-- records each audience's revision, lock, the watermark its reads use and a digest of what the comparator reads
-- (the leavers offered, the pool and the room); a stage or finish stores the caller's selection beside it, never
-- its reason's text. Finish derives every row from the facts as they are then, in one transaction.
CREATE TABLE memory_dream_audiences(
 run TEXT NOT NULL REFERENCES memory_dream_runs(id),
 owner_kind TEXT NOT NULL CHECK(owner_kind IN('private','space')), owner_id TEXT NOT NULL,
 base_revision INTEGER NOT NULL, base_locked INTEGER NOT NULL CHECK(base_locked IN(0,1)), base_through INTEGER NOT NULL,
 inputs TEXT NOT NULL, selection TEXT,
 PRIMARY KEY(run,owner_kind,owner_id));
-- A person row is never deleted here; forgetting the person takes its private row and a running run's
-- work for it instead.
CREATE TRIGGER forget_episode_index AFTER INSERT ON forgotten_people BEGIN
 DELETE FROM memory_episode_indexes WHERE owner_kind='private' AND owner_id=NEW.person;
 DELETE FROM memory_dream_audiences WHERE owner_kind='private' AND owner_id=NEW.person;
END;
-- Each group due at begin: its set's revision, the kept facts and the unseen candidates then; and the caller's
-- choice, the offered prefix and the set.
CREATE TABLE memory_dream_sets(
 run TEXT NOT NULL REFERENCES memory_dream_runs(id), space TEXT NOT NULL CHECK(length(space)>0),
 base_revision INTEGER NOT NULL,
 kept TEXT NOT NULL CHECK(json_valid(kept) AND json_type(kept)='array'),
 unseen TEXT NOT NULL CHECK(json_valid(unseen) AND json_type(unseen)='array'),
 offered TEXT CHECK(json_valid(offered) AND json_type(offered)='array'),
 fact_numbers TEXT CHECK(json_valid(fact_numbers) AND json_type(fact_numbers)='array'),
 CHECK((offered IS NULL)=(fact_numbers IS NULL)),
 PRIMARY KEY(run,space));
-- What each execution showed of a fact, by fact and version: a turn's resident segment and index, and the
-- memory tools' reads. A fact erased by any path (its source erased, its person forgotten, an event its writer
-- depends on later erased) cleans each execution that showed it, which memory_read_redactions keeps so a late
-- reply to it is held; the reads of an erased fact are dropped once that is done.
CREATE TABLE memory_reads(
 fact TEXT NOT NULL REFERENCES memory_facts(id), revision INTEGER NOT NULL,
 execution TEXT NOT NULL REFERENCES executions(id),
 PRIMARY KEY(fact,revision,execution));
CREATE TABLE memory_read_redactions(execution TEXT PRIMARY KEY NOT NULL REFERENCES executions(id));
