-- One rule for the words an episode can be distilled from: a quote of a readable message that a person who is
-- still here sent in an open conversation. The writer checks each quote against the message as its readers see it
-- when it is saved and again when it is distilled, so a quote of "@Agent" or of a transcript counts in both places.
CREATE VIEW memory_distill_quotes AS
 SELECT v.id,v.fact,v.quote,v.source_version,e.id AS event,e.entry_id,d.space,root.id AS person
 FROM memory_evidence v JOIN events e ON e.id=v.event
 JOIN entries d ON d.id=e.entry_id AND d.closed_at IS NULL
 JOIN assignments a ON a.id=e.actor_stage AND a.kind='person' AND a.status='active' AND a.original_person=e.raw_actor
 JOIN assignments bot ON bot.id=e.bot_stage AND bot.status='active'
 JOIN persons p ON p.id=e.raw_actor AND p.enabled
 JOIN persons root ON root.id=coalesce(p.current_root,p.id) AND root.enabled
 WHERE v.kind='event' AND v.quote IS NOT NULL AND json_extract(e.envelope,'$.kind')='message'
 AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id);
DROP VIEW memory_distill_pending;
CREATE VIEW memory_distill_pending AS
 SELECT f.id,f.number,f.revision FROM memory_facts f
 JOIN extract_fact_details d ON f.id=d.fact AND d.kind='episode'
 WHERE f.status='active' AND EXISTS(SELECT 1 FROM memory_distill_quotes q WHERE q.fact=f.id)
 AND NOT EXISTS(
 SELECT 1 FROM memory_distill_results r WHERE r.episode=f.id AND r.episode_revision=f.revision);
