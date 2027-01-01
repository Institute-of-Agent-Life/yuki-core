-- Reader 85. The rest of upstream 0181: what a prompt shows of memory is what the last finished Dream published.
-- Profiles and member lists already keep their published revision (0074). A core set, an index row and an episode
-- title keep theirs here from the first edit after a publication until the next one. NULL is published as it stands,
-- so every row a store already holds stays as shown.
ALTER TABLE memory_facts ADD COLUMN prompt_before_title TEXT;
ALTER TABLE memory_resident_sets ADD COLUMN prompt_before TEXT
 CHECK(prompt_before IS NULL OR (json_valid(prompt_before) AND json_type(prompt_before)='array'));
-- JSON null: the row was created since the last publication, so its audience has no published index yet.
ALTER TABLE memory_episode_indexes ADD COLUMN prompt_before TEXT
 CHECK(prompt_before IS NULL OR (json_valid(prompt_before) AND json_type(prompt_before) IN('object','null')));
CREATE INDEX pending_memory_titles ON memory_facts(id) WHERE prompt_before_title IS NOT NULL;
CREATE INDEX pending_resident_sets ON memory_resident_sets(owner_kind) WHERE prompt_before IS NOT NULL;
CREATE INDEX pending_episode_indexes ON memory_episode_indexes(owner_kind,owner_id) WHERE prompt_before IS NOT NULL;
-- K10: a pending retitle keeps no text of an erased episode.
CREATE TRIGGER erase_prompt_title AFTER UPDATE OF status ON memory_facts
 WHEN NEW.status='erased' AND NEW.prompt_before_title IS NOT NULL BEGIN
 UPDATE memory_facts SET prompt_before_title=NULL WHERE id=NEW.id;
END;

-- Whether the fact was active and undisputed just before each change. The first change after a publication says
-- whether the fact held one of the explicit places that publication filled.
ALTER TABLE memory_fact_state_events ADD COLUMN was_active INTEGER NOT NULL DEFAULT 0 CHECK(was_active IN(0,1));
CREATE INDEX memory_fact_changes ON memory_fact_state_events(fact,id);
UPDATE memory_fact_state_events SET was_active=1 WHERE EXISTS(
 SELECT 1 FROM memory_fact_state_events p WHERE p.id=(
   SELECT max(q.id) FROM memory_fact_state_events q
   WHERE q.fact=memory_fact_state_events.fact AND q.id<memory_fact_state_events.id)
  AND NOT EXISTS(SELECT 1 FROM memory_operations o WHERE o.fact=p.fact AND o.revision=p.revision AND o.outcome='retracted'));
DROP TRIGGER dream_fact_changed;
CREATE TRIGGER dream_fact_changed AFTER UPDATE OF revision,status ON memory_facts
 WHEN OLD.revision<>NEW.revision OR OLD.status<>NEW.status BEGIN
 INSERT INTO memory_fact_state_events(fact,revision,was_active) VALUES(NEW.id,NEW.revision,
  OLD.status='active' AND NOT EXISTS(SELECT 1 FROM memory_conflict_flags WHERE fact=NEW.id AND role='original'));
END;
-- A contest and its resolution change what may be shown without changing the fact's row.
CREATE TRIGGER dream_fact_contested AFTER INSERT ON memory_conflict_flags BEGIN
 INSERT INTO memory_fact_state_events(fact,revision,was_active)
  SELECT id,revision,status='active' FROM memory_facts WHERE id=NEW.fact;
END;
CREATE TRIGGER dream_fact_resolved AFTER DELETE ON memory_conflict_flags BEGIN
 INSERT INTO memory_fact_state_events(fact,revision)
  SELECT id,revision FROM memory_facts WHERE id=OLD.fact;
END;
