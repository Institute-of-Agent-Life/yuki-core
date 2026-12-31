-- Whether the fact was explicitly remembered at each change. A correction that rests on no request takes that
-- basis away in place; the place the last publication gave the fact stays taken until the next one all the same.
ALTER TABLE memory_fact_state_events ADD COLUMN was_explicit INTEGER NOT NULL DEFAULT 0 CHECK(was_explicit IN(0,1));
UPDATE memory_fact_state_events SET was_explicit=1 WHERE fact IN(
 SELECT fact FROM memory_attributions WHERE authority='explicit'
 UNION SELECT id FROM memory_facts WHERE created_execution IN(SELECT execution FROM memory_command_events));
-- The revision moves before the new basis is written, so this reads the one the change found.
CREATE TRIGGER dream_fact_was_explicit AFTER INSERT ON memory_fact_state_events BEGIN
 UPDATE memory_fact_state_events SET was_explicit=(
  EXISTS(SELECT 1 FROM memory_attributions a WHERE a.fact=NEW.fact AND a.authority='explicit')
  OR EXISTS(SELECT 1 FROM memory_facts f JOIN memory_command_events c ON c.execution=f.created_execution WHERE f.id=NEW.fact))
 WHERE id=NEW.id;
END;
