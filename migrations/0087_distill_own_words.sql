-- An episode that cites no message of a person holds nothing to learn about anyone: it is settled as
-- it is written, and no request is ever made for it. Each stored message quote is that person's words.
DROP VIEW memory_distill_pending;
CREATE VIEW memory_distill_pending AS
 SELECT f.id,f.number,f.revision FROM memory_facts f
 JOIN extract_fact_details d ON f.id=d.fact AND d.kind='episode'
 WHERE f.status='active' AND EXISTS(
 SELECT 1 FROM memory_evidence v JOIN events e ON e.id=v.event
 WHERE v.fact=f.id AND v.kind='event' AND v.quote IS NOT NULL AND json_extract(e.envelope,'$.kind')='message')
 AND NOT EXISTS(
 SELECT 1 FROM memory_distill_results r WHERE r.episode=f.id AND r.episode_revision=f.revision);
