-- A normal install's own memory upkeep (upstream's scheduled Dream and self-reflection): one run per reached slot,
-- one item per model call, and what each applied item changed, so that it can be undone.
CREATE TABLE memory_upkeep_runs(
 id TEXT PRIMARY KEY NOT NULL, plugin TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN('dream','reflection')), slot TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN('running','completed','partial_failed','failed')),
 phase TEXT NOT NULL CHECK(phase IN('batches','episodes','organize','clusters','select','finish')),
 calls INTEGER NOT NULL DEFAULT 0 CHECK(calls>=0), selections INTEGER NOT NULL DEFAULT 0 CHECK(selections>=0),
 dream TEXT REFERENCES memory_dream_runs(id), started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, completed_at TEXT,
 UNIQUE(kind,slot), CHECK((state='running')=(completed_at IS NULL)));
CREATE UNIQUE INDEX memory_upkeep_running ON memory_upkeep_runs(kind) WHERE state='running';
-- subject names rows by ID only. input and aliases are what the one paid call reads; they go when the item settles
-- and when any message it was made from is forgotten.
CREATE TABLE memory_upkeep_items(
 id TEXT PRIMARY KEY NOT NULL, run TEXT NOT NULL REFERENCES memory_upkeep_runs(id), ordinal INTEGER NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN('reflect','distill','cluster','resident','episodes','profile')),
 subject TEXT NOT NULL CHECK(json_valid(subject)), work TEXT NOT NULL, fingerprint TEXT NOT NULL DEFAULT '',
 execution TEXT UNIQUE REFERENCES executions(id), input TEXT, aliases TEXT,
 state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN('queued','open','applied','skipped','failed')),
 attempt INTEGER NOT NULL DEFAULT 1 CHECK(attempt BETWEEN 1 AND 2), reason TEXT,
 UNIQUE(run,ordinal), UNIQUE(run,kind,work), CHECK((state='open')=(input IS NOT NULL)));
CREATE INDEX memory_upkeep_open ON memory_upkeep_items(run,state,ordinal);
CREATE TRIGGER forget_upkeep_item AFTER INSERT ON invalidated_sources BEGIN
 UPDATE memory_upkeep_items SET state='failed',reason='source_erased',input=NULL,aliases=NULL
  WHERE state='open' AND execution IN(SELECT execution FROM main_dependencies WHERE event=NEW.source);
END;
CREATE TRIGGER forget_upkeep_read AFTER INSERT ON memory_read_redactions BEGIN
 UPDATE memory_upkeep_items SET state='failed',reason='source_erased',input=NULL,aliases=NULL WHERE state='open' AND execution=NEW.execution;
END;
-- before/after: each touched fact's number, status, revision and signature. No text.
CREATE TABLE memory_upkeep_operations(
 id INTEGER PRIMARY KEY AUTOINCREMENT, item TEXT NOT NULL REFERENCES memory_upkeep_items(id), ordinal INTEGER NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN('merge','synthesize','recompose','contest','resolve','create','correct')),
 before TEXT NOT NULL CHECK(json_valid(before)), after TEXT NOT NULL CHECK(json_valid(after)),
 evidence TEXT NOT NULL CHECK(json_valid(evidence)), rolled_back_at TEXT, UNIQUE(item,ordinal));
-- The signature a fact had when a Dream last looked at it, and when its group was last asked about.
CREATE TABLE memory_upkeep_checkpoints(fact TEXT PRIMARY KEY NOT NULL REFERENCES memory_facts(id), signature TEXT NOT NULL,
 tried_at TEXT);
-- What reflection has read of each conversation. failing is the last message of a batch whose replies could not be used,
-- failures how many of them.
CREATE TABLE memory_upkeep_cursors(entry TEXT PRIMARY KEY NOT NULL REFERENCES entries(id), through INTEGER NOT NULL,
 failing INTEGER, failures INTEGER NOT NULL DEFAULT 0);
-- Messages above `after` up to `through` that reflection never reads: those from before this reader, and what each import
-- brought. They say nothing of what was read of the messages around them.
CREATE TABLE memory_upkeep_taken(after INTEGER PRIMARY KEY, through INTEGER NOT NULL CHECK(through>=after));
INSERT INTO memory_upkeep_taken SELECT 0,coalesce(max(id),0) FROM events;

-- The marks of unread episodes, as migration 0091 makes them where it is present.
CREATE TABLE IF NOT EXISTS memory_distill_unread(fact TEXT PRIMARY KEY NOT NULL REFERENCES memory_facts(id));
CREATE TRIGGER IF NOT EXISTS distill_unread AFTER INSERT ON extract_fact_details WHEN NEW.kind='episode' BEGIN
 INSERT OR IGNORE INTO memory_distill_unread SELECT id FROM memory_facts
  WHERE id=NEW.fact AND kind='self' AND visibility IN('private','group') AND revision=1 AND status='active';
END;
CREATE TRIGGER IF NOT EXISTS distill_read AFTER INSERT ON memory_distill_results BEGIN
 DELETE FROM memory_distill_unread WHERE fact=NEW.episode;
END;
DROP TRIGGER IF EXISTS forget_distill;
CREATE TRIGGER forget_distill AFTER UPDATE OF status ON memory_facts WHEN NEW.status='erased' BEGIN
 DELETE FROM memory_distill_results WHERE episode=NEW.id OR fact=NEW.id;
 DELETE FROM memory_distill_unread WHERE fact=NEW.id;
END;
DROP VIEW IF EXISTS memory_distill_pending;
CREATE VIEW memory_distill_pending AS
 SELECT f.id,f.number,f.revision FROM memory_distill_unread u JOIN memory_facts f ON f.id=u.fact WHERE f.status='active';
