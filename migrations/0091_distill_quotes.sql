-- The episodes a Dream still has to read, one mark each (upstream 0182). Only a newly written SELF episode of one
-- private chat or group gets a mark, in the transaction that writes it. A correction keeps the fact and so its mark,
-- a read episode never gets another, and a retracted one is not read. Episodes from before this reader have none.
CREATE TABLE memory_distill_unread(fact TEXT PRIMARY KEY NOT NULL REFERENCES memory_facts(id));
CREATE TRIGGER distill_unread AFTER INSERT ON extract_fact_details WHEN NEW.kind='episode' BEGIN
 INSERT OR IGNORE INTO memory_distill_unread SELECT id FROM memory_facts
  WHERE id=NEW.fact AND kind='self' AND visibility IN('private','group') AND revision=1 AND status='active';
END;
CREATE TRIGGER distill_read AFTER INSERT ON memory_distill_results BEGIN
 DELETE FROM memory_distill_unread WHERE fact=NEW.episode;
END;
DROP TRIGGER forget_distill;
CREATE TRIGGER forget_distill AFTER UPDATE OF status ON memory_facts WHEN NEW.status='erased' BEGIN
 DELETE FROM memory_distill_results WHERE episode=NEW.id OR fact=NEW.id;
 DELETE FROM memory_distill_unread WHERE fact=NEW.id;
END;
DROP VIEW memory_distill_pending;
CREATE VIEW memory_distill_pending AS
 SELECT f.id,f.number,f.revision FROM memory_distill_unread u JOIN memory_facts f ON f.id=u.fact WHERE f.status='active';
-- Apart from that, the words an episode can be distilled from now: a quote of a readable message that a person who
-- is still here sent in an open conversation. The writer checks each quote against the message as its readers see it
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
