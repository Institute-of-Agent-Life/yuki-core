-- Finding whom a forget has to reach: only messages that name somebody are read, in one pass for every forget due.
CREATE INDEX events_naming_somebody ON events(id) WHERE mentions<>'[]';

-- 0089 took any earlier request as the basis of a later change. The basis is what the last statement before the
-- change rested on: a correction nobody asked for had already taken the explicit place away. A statement is a
-- revision whose words changed; one whose own evidence is not known leaves the earlier answer.
CREATE TEMP TABLE stated_basis AS
 SELECT n.fact,n.revision,(SELECT max(v.attribution IS 'explicit') FROM memory_evidence v WHERE v.fact=n.fact AND (
   v.origin_execution=n.execution OR v.event=x.source
   OR EXISTS(SELECT 1 FROM main_inputs i WHERE i.execution=n.execution AND i.event=v.event))) AS explicit
 FROM memory_versions n JOIN executions x ON x.id=n.execution
 WHERE n.body IS NOT NULL AND n.body IS NOT (SELECT p.body FROM memory_versions p
  WHERE p.fact=n.fact AND p.revision<n.revision AND p.body IS NOT NULL ORDER BY p.revision DESC LIMIT 1);
CREATE INDEX temp.stated_basis_fact ON stated_basis(fact,revision);
-- The first change of a revision is the one that wrote it; a later one of the same revision, a contest, found it.
UPDATE memory_fact_state_events SET was_explicit=coalesce((SELECT b.explicit FROM stated_basis b
  WHERE b.fact=memory_fact_state_events.fact AND b.revision<memory_fact_state_events.revision+EXISTS(
   SELECT 1 FROM memory_fact_state_events p WHERE p.fact=memory_fact_state_events.fact
    AND p.revision=memory_fact_state_events.revision AND p.id<memory_fact_state_events.id)
  ORDER BY b.revision DESC LIMIT 1),was_explicit)
 WHERE NOT EXISTS(SELECT 1 FROM memory_facts f JOIN memory_command_events c ON c.execution=f.created_execution
  WHERE f.id=memory_fact_state_events.fact);
DROP TABLE stated_basis;

-- Only an episode waits to be distilled. One that became a plain fact or a preference has nothing left to read.
CREATE TRIGGER distill_not_an_episode AFTER UPDATE OF kind ON extract_fact_details WHEN NEW.kind IS NOT 'episode' BEGIN
 DELETE FROM memory_distill_unread WHERE fact=NEW.fact;
END;
DELETE FROM memory_distill_unread WHERE NOT EXISTS(
 SELECT 1 FROM extract_fact_details d WHERE d.fact=memory_distill_unread.fact AND d.kind='episode');
DROP VIEW memory_distill_pending;
CREATE VIEW memory_distill_pending AS
 SELECT f.id,f.number,f.revision FROM memory_distill_unread u JOIN memory_facts f ON f.id=u.fact
 JOIN extract_fact_details d ON d.fact=f.id AND d.kind='episode' WHERE f.status='active';

-- What an upkeep call was given to read goes when a message in it is cleaned, as it does when one is erased.
CREATE TRIGGER forget_upkeep_mention AFTER INSERT ON participation_mention_redactions BEGIN
 UPDATE memory_upkeep_items SET state='failed',reason='source_erased',input=NULL,aliases=NULL WHERE state='open' AND execution=NEW.execution;
END;
UPDATE memory_upkeep_items SET state='failed',reason='source_erased',input=NULL,aliases=NULL
 WHERE state='open' AND execution IN(SELECT execution FROM participation_mention_redactions);
