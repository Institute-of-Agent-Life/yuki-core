-- A normal install's own memory upkeep (upstream's scheduled Dream and self-reflection): one run per reached slot, one item
-- per model call, and what each applied item changed, so that it can be undone. A run a person asked for in chat is a run
-- with that message in the slot's place; a planned one waits for them to start it.
CREATE TABLE memory_upkeep_runs(
 number INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, plugin TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN('dream','reflection')), slot TEXT, event INTEGER REFERENCES events(id),
 -- The one zone its days are counted in, from the first call to publication.
 zone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
 state TEXT NOT NULL CHECK(state IN('planned','running','completed','partial_failed','failed','cancelled','rolling_back','rolled_back')),
 phase TEXT NOT NULL CHECK(phase IN('batches','episodes','organize','clusters','select','finish')),
 -- Requests sent, repairs and fallbacks included.
 calls INTEGER NOT NULL DEFAULT 0 CHECK(calls>=0), selections INTEGER NOT NULL DEFAULT 0 CHECK(selections>=0),
 dream TEXT REFERENCES memory_dream_runs(id), started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, completed_at TEXT,
 UNIQUE(kind,slot), UNIQUE(kind,event), CHECK((slot IS NULL)<>(event IS NULL)), CHECK((state IN('planned','running'))=(completed_at IS NULL)));
CREATE UNIQUE INDEX memory_upkeep_running ON memory_upkeep_runs(kind) WHERE state='running';
-- A kind that is switched off. The slot reached by the time it is on again is not made up for.
CREATE TABLE memory_upkeep_off(kind TEXT PRIMARY KEY NOT NULL CHECK(kind IN('dream','reflection')));
-- subject names rows by ID only. input and aliases are what the one paid call reads; they go when the item settles
-- and when any message it was made from is forgotten. held is a paid choice that waits for its run to publish, or a
-- previewed reply that waits for its run to start; it goes the same way.
CREATE TABLE memory_upkeep_items(
 number INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, run TEXT NOT NULL REFERENCES memory_upkeep_runs(id), ordinal INTEGER NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN('reflect','distill','cluster','resident','episodes','profile')),
 subject TEXT NOT NULL CHECK(json_valid(subject)), work TEXT NOT NULL, fingerprint TEXT NOT NULL DEFAULT '',
 execution TEXT UNIQUE REFERENCES executions(id), input TEXT, aliases TEXT, held TEXT,
 state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN('queued','open','applied','skipped','failed')),
 -- One call and at most one repair of it; a person's retry begins the next round.
 attempt INTEGER NOT NULL DEFAULT 1 CHECK(attempt BETWEEN 1 AND 2), round INTEGER NOT NULL DEFAULT 1 CHECK(round>=1),
 sent INTEGER NOT NULL DEFAULT 0 CHECK(sent>=0),
 preview TEXT CHECK(preview IN('asked','ready')), asked_at INTEGER, reason TEXT,
 UNIQUE(run,ordinal), UNIQUE(run,kind,work), CHECK((state='open')=(input IS NOT NULL)));
CREATE INDEX memory_upkeep_open ON memory_upkeep_items(run,state,ordinal);
CREATE TRIGGER forget_upkeep_item AFTER INSERT ON invalidated_sources BEGIN
 UPDATE memory_upkeep_items SET state='failed',reason='source_erased',input=NULL,aliases=NULL
  WHERE state='open' AND execution IN(SELECT execution FROM main_dependencies WHERE event=NEW.source);
 UPDATE memory_upkeep_items SET held=NULL,state='failed',reason='source_erased'
  WHERE held IS NOT NULL AND execution IN(SELECT execution FROM main_dependencies WHERE event=NEW.source);
END;
CREATE TRIGGER forget_upkeep_read AFTER INSERT ON memory_read_redactions BEGIN
 UPDATE memory_upkeep_items SET state='failed',reason='source_erased',input=NULL,aliases=NULL WHERE state='open' AND execution=NEW.execution;
 UPDATE memory_upkeep_items SET held=NULL,state='failed',reason='source_erased' WHERE held IS NOT NULL AND execution=NEW.execution;
END;
CREATE TRIGGER forget_upkeep_held AFTER INSERT ON participation_mention_redactions BEGIN
 UPDATE memory_upkeep_items SET state='failed',reason='source_erased',input=NULL,aliases=NULL,held=NULL
  WHERE held IS NOT NULL AND execution=NEW.execution;
END;
-- What each request really held, by number and without any text: a fact at its revision, a message, or a reply of Yuki's
-- (both version 0). Written as the request leaves, and kept when its sources are forgotten. For one purpose, what is out or
-- unknown is never sent again, in any place of a request; what was certainly refused may be; what was answered follows the
-- marks of what has been read.
CREATE TABLE memory_upkeep_sent(item TEXT NOT NULL REFERENCES memory_upkeep_items(id), purpose TEXT NOT NULL,
 what TEXT NOT NULL CHECK(what IN('fact','event','reply')), number INTEGER NOT NULL, version INTEGER NOT NULL,
 state TEXT NOT NULL CHECK(state IN('out','refused','unknown','answered')), PRIMARY KEY(item,what,number,version)) WITHOUT ROWID;
CREATE INDEX memory_upkeep_unsettled ON memory_upkeep_sent(purpose) WHERE state IN('out','unknown');
-- Whether the walk along a call's models is over. One whose Host stopped never says so; its generation does.
ALTER TABLE host_aux_requests ADD COLUMN ended INTEGER NOT NULL DEFAULT 0 CHECK(ended IN(0,1));
-- before/after: each touched fact's number, status, revision and signature. choices: where a Dream had listed them before,
-- and how far it had looked. pins: what people had pinned or locked them in by then. No text.
CREATE TABLE memory_upkeep_operations(
 id INTEGER PRIMARY KEY AUTOINCREMENT, item TEXT NOT NULL REFERENCES memory_upkeep_items(id), ordinal INTEGER NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN('merge','synthesize','recompose','contest','resolve','create','correct')),
 before TEXT NOT NULL CHECK(json_valid(before)), after TEXT NOT NULL CHECK(json_valid(after)),
 evidence TEXT NOT NULL CHECK(json_valid(evidence)), choices TEXT NOT NULL CHECK(json_valid(choices)),
 pins TEXT NOT NULL CHECK(json_valid(pins)), rolled_back_at TEXT, UNIQUE(item,ordinal));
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
-- The facts an import brought, at the revision they came with: as long as they stand like that, no selection asks about
-- them as new.
CREATE TABLE memory_upkeep_brought(fact TEXT PRIMARY KEY NOT NULL REFERENCES memory_facts(id), revision INTEGER NOT NULL);

-- Whose evidence a fact took over is asked for every profile.
CREATE INDEX memory_equivalences_target ON memory_equivalences(target);
-- Which text of each fact a profile version was written from: the first revision that said it. A line whose fact says
-- something else since is not shown. An older version has none and is judged as before.
CREATE TABLE memory_profile_cites(person TEXT NOT NULL, audience TEXT NOT NULL, version INTEGER NOT NULL, fact INTEGER NOT NULL,
 wording INTEGER NOT NULL, PRIMARY KEY(person,audience,version,fact)) WITHOUT ROWID;
CREATE TRIGGER forget_profile_cites AFTER DELETE ON memory_profile_versions BEGIN
 DELETE FROM memory_profile_cites WHERE person=OLD.person AND audience=OLD.audience AND version=OLD.version;
END;
-- A profile as a Dream found it before that run first wrote to it. A failed run puts it back.
CREATE TABLE memory_dream_profiles(run TEXT NOT NULL REFERENCES memory_dream_runs(id), person TEXT NOT NULL, audience TEXT NOT NULL,
 version INTEGER NOT NULL, signature TEXT, prompt_before_version INTEGER, cites TEXT NOT NULL CHECK(json_valid(cites)),
 PRIMARY KEY(run,person,audience)) WITHOUT ROWID;
CREATE TRIGGER forget_dream_profile AFTER DELETE ON memory_profiles BEGIN
 DELETE FROM memory_dream_profiles WHERE person=OLD.person AND audience=OLD.audience;
END;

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
