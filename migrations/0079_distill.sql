-- Keep references and digests only. All source text remains under its original owner.
CREATE TABLE memory_distill_results (
 review TEXT PRIMARY KEY,
 episode TEXT NOT NULL REFERENCES memory_facts(id),
 episode_revision INTEGER NOT NULL,
 fact TEXT NOT NULL REFERENCES memory_facts(id),
 revision INTEGER NOT NULL,
 UNIQUE(fact,revision)
);
CREATE INDEX memory_distill_processed ON memory_distill_results(episode,episode_revision);
CREATE VIEW memory_distill_pending AS
 SELECT f.id,f.number,f.revision FROM memory_facts f
 JOIN extract_fact_details d ON f.id=d.fact AND d.kind='episode'
 WHERE f.status='active' AND NOT EXISTS(
 SELECT 1 FROM memory_distill_results r WHERE r.episode=f.id AND r.episode_revision=f.revision);
CREATE TRIGGER forget_distill AFTER UPDATE OF status ON memory_facts WHEN NEW.status='erased' BEGIN
 DELETE FROM memory_distill_results WHERE episode=NEW.id OR fact=NEW.id;
END;
