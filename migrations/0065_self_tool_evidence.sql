-- Reader 65. A SELF turn cites its own tool results as Yuki herself, so no person is their
-- author: tool evidence may carry no author, and every other evidence keeps its original person.
-- The table is rebuilt with the same columns in the same order, and the privacy trigger that
-- names it is recreated verbatim around the rebuild.
DROP TRIGGER erase_memory_source;
CREATE TABLE memory_evidence_self(id INTEGER PRIMARY KEY AUTOINCREMENT,fact TEXT NOT NULL REFERENCES memory_facts(id),
 kind TEXT NOT NULL CHECK(kind IN('event','tool','run')),source_key TEXT NOT NULL,source_version TEXT NOT NULL,entry TEXT NOT NULL REFERENCES entries(id),
 author TEXT REFERENCES persons(id),origin_execution TEXT REFERENCES executions(id),event INTEGER REFERENCES events(id),quote TEXT,
 attribution TEXT CHECK(attribution IN('explicit','third_party')),relation TEXT CHECK(relation='group_statement'),
 CHECK((kind='event')=(event IS NOT NULL)),CHECK(author IS NOT NULL OR kind='tool'),UNIQUE(fact,kind,source_key,source_version,quote));
INSERT INTO memory_evidence_self SELECT * FROM memory_evidence ORDER BY id;
DROP TABLE memory_evidence;
ALTER TABLE memory_evidence_self RENAME TO memory_evidence;
CREATE INDEX memory_evidence_sources ON memory_evidence(event,origin_execution,fact);
CREATE TRIGGER erase_memory_source AFTER INSERT ON invalidated_sources BEGIN
 UPDATE memory_facts SET status='erased' WHERE id IN(SELECT fact FROM memory_evidence WHERE event=NEW.source OR origin_execution IN(
 SELECT id FROM executions WHERE source=NEW.source UNION SELECT execution FROM main_dependencies WHERE event=NEW.source))
 OR id IN(SELECT fact FROM memory_versions WHERE execution IN(SELECT id FROM executions WHERE source=NEW.source UNION SELECT execution FROM main_dependencies WHERE event=NEW.source));
 UPDATE memory_versions SET body=NULL WHERE fact IN(SELECT id FROM memory_facts WHERE status='erased');
 UPDATE memory_evidence SET quote=NULL WHERE fact IN(SELECT id FROM memory_facts WHERE status='erased');
END;
