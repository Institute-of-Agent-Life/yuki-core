-- Whether the fact was explicitly remembered at each change. A correction that rests on no request takes that
-- basis away in place; the place the last publication gave the fact stays taken until the next one all the same.
ALTER TABLE memory_fact_state_events ADD COLUMN was_explicit INTEGER NOT NULL DEFAULT 0 CHECK(was_explicit IN(0,1));
-- For changes already made, the messages behind the fact still say which of them asked for it. One that came with
-- this change or later gave no place before it; one whose version is not known keeps its place until the next Dream.
UPDATE memory_fact_state_events SET was_explicit=1 WHERE
 EXISTS(SELECT 1 FROM memory_facts f JOIN memory_command_events c ON c.execution=f.created_execution
  WHERE f.id=memory_fact_state_events.fact)
 OR EXISTS(SELECT 1 FROM memory_evidence v WHERE v.fact=memory_fact_state_events.fact AND v.attribution='explicit' AND (
  EXISTS(SELECT 1 FROM memory_versions n JOIN executions x ON x.id=n.execution
   WHERE n.fact=v.fact AND x.source=v.event AND n.revision<memory_fact_state_events.revision)
  OR NOT EXISTS(SELECT 1 FROM memory_versions n JOIN executions x ON x.id=n.execution
   WHERE n.fact=v.fact AND x.source=v.event)))
 OR (EXISTS(SELECT 1 FROM memory_attributions a WHERE a.fact=memory_fact_state_events.fact AND a.authority='explicit')
  AND NOT EXISTS(SELECT 1 FROM memory_evidence v WHERE v.fact=memory_fact_state_events.fact AND v.attribution='explicit'));
-- The revision moves before the new basis is written, so this reads the one the change found.
CREATE TRIGGER dream_fact_was_explicit AFTER INSERT ON memory_fact_state_events BEGIN
 UPDATE memory_fact_state_events SET was_explicit=(
  EXISTS(SELECT 1 FROM memory_attributions a WHERE a.fact=NEW.fact AND a.authority='explicit')
  OR EXISTS(SELECT 1 FROM memory_facts f JOIN memory_command_events c ON c.execution=f.created_execution WHERE f.id=NEW.fact))
 WHERE id=NEW.id;
END;
