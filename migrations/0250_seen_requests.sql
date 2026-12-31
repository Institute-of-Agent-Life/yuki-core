-- Reader 250. A Work that waited saw a message said to Yuki ('direct:') or an answer of somebody it asked ('asked:'):
-- that it came stays seen when its words are withdrawn, and the wait signal says that they cannot be read.
DROP TRIGGER erase_wait_material;
CREATE TRIGGER erase_wait_material AFTER INSERT ON invalidated_sources BEGIN
 UPDATE work_wait_terms SET hit=NULL,event=NULL WHERE event=NEW.source AND hit NOT LIKE 'direct:%' AND hit NOT LIKE 'asked:%'
  AND wait IN(SELECT id FROM work_waits WHERE state IN('proposed','armed'));
 UPDATE work_mail SET body=NULL WHERE id IN(SELECT mail FROM work_wait_mail WHERE source_event=NEW.source);
 DELETE FROM work_suspensions WHERE work IN(SELECT id FROM work_nodes WHERE owner_execution IN(SELECT id FROM executions WHERE source=NEW.source UNION SELECT execution FROM main_dependencies WHERE event=NEW.source) UNION SELECT work FROM work_sources WHERE event=NEW.source);
 UPDATE work_progress SET latest=NULL WHERE execution IN(SELECT id FROM executions WHERE source=NEW.source UNION SELECT execution FROM main_dependencies WHERE event=NEW.source);
END;
