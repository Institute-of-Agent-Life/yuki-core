-- Upstream keeps one projection of a conversation and adds to it (`conversation/projection_models.py`); a turn's view here
-- held a copy of every message instead. A message as it was shown is now kept once, and a view only names it.
CREATE TABLE compact_view_texts(id INTEGER PRIMARY KEY,item INTEGER NOT NULL REFERENCES history_items(id),
 revision INTEGER NOT NULL,source_key TEXT NOT NULL,source_hash TEXT NOT NULL,message TEXT);
CREATE TABLE compact_view_rows(execution TEXT NOT NULL REFERENCES compact_views(execution),ordinal INTEGER NOT NULL,
 text INTEGER NOT NULL REFERENCES compact_view_texts(id),PRIMARY KEY(execution,ordinal)) WITHOUT ROWID;
INSERT INTO compact_view_texts(item,revision,source_key,source_hash,message)
 SELECT DISTINCT item,revision,source_key,source_hash,message FROM compact_view_items;
CREATE INDEX compact_view_text_item ON compact_view_texts(item);
INSERT INTO compact_view_rows SELECT v.execution,v.ordinal,t.id FROM compact_view_items v JOIN compact_view_texts t
 ON t.item=v.item AND t.revision=v.revision AND t.source_key=v.source_key AND t.source_hash=v.source_hash AND t.message IS v.message;
CREATE INDEX compact_view_row_text ON compact_view_rows(text);
DROP TRIGGER erase_public_compact;
DROP TRIGGER compact_source_changed;
DROP TABLE compact_view_items;
CREATE VIEW compact_view_items(execution,ordinal,item,revision,source_key,source_hash,message) AS
 SELECT r.execution,r.ordinal,t.item,t.revision,t.source_key,t.source_hash,t.message
 FROM compact_view_rows r JOIN compact_view_texts t ON t.id=r.text;
CREATE TRIGGER add_view_item INSTEAD OF INSERT ON compact_view_items BEGIN
 INSERT INTO compact_view_texts(item,revision,source_key,source_hash,message)
  SELECT NEW.item,NEW.revision,NEW.source_key,NEW.source_hash,NEW.message WHERE NOT EXISTS(SELECT 1 FROM compact_view_texts
   WHERE item=NEW.item AND revision=NEW.revision AND source_key=NEW.source_key AND source_hash=NEW.source_hash AND message IS NEW.message);
 INSERT INTO compact_view_rows SELECT NEW.execution,NEW.ordinal,id FROM compact_view_texts
  WHERE item=NEW.item AND revision=NEW.revision AND source_key=NEW.source_key AND source_hash=NEW.source_hash AND message IS NEW.message LIMIT 1;
END;
CREATE TRIGGER change_view_item INSTEAD OF UPDATE OF message ON compact_view_items BEGIN
 UPDATE compact_view_texts SET message=NEW.message
  WHERE id=(SELECT text FROM compact_view_rows WHERE execution=OLD.execution AND ordinal=OLD.ordinal);
END;
CREATE TRIGGER erase_public_compact AFTER INSERT ON invalidated_sources BEGIN
 UPDATE compact_jobs SET state='invalid',summary=NULL,focus=NULL WHERE id IN(
 WITH RECURSIVE invalid(id) AS(
 SELECT j.id FROM compact_jobs j WHERE j.execution IN(SELECT id FROM executions WHERE source=NEW.source UNION SELECT execution FROM main_dependencies WHERE event=NEW.source)
 UNION SELECT f.job FROM compact_fragments f JOIN history_items h ON h.id=f.item LEFT JOIN social_outbound o ON o.id=h.outbound
 WHERE h.source_event=NEW.source OR o.namespace IN(SELECT id FROM executions WHERE source=NEW.source UNION SELECT execution FROM main_dependencies WHERE event=NEW.source)
 UNION SELECT j.id FROM compact_jobs j JOIN invalid i ON j.prior_checkpoint=i.id) SELECT id FROM invalid);
 UPDATE compact_fragments SET message=NULL WHERE job IN(SELECT id FROM compact_jobs WHERE state='invalid');
 UPDATE compact_view_texts SET message=NULL WHERE item IN(SELECT h.id FROM history_items h LEFT JOIN social_outbound o ON o.id=h.outbound WHERE h.source_event=NEW.source OR o.namespace IN(SELECT id FROM executions WHERE source=NEW.source UNION SELECT execution FROM main_dependencies WHERE event=NEW.source));
 UPDATE compact_manual SET focus=NULL WHERE event=NEW.source;
END;
CREATE TRIGGER compact_source_changed AFTER UPDATE OF revision,visible ON history_items
WHEN OLD.revision!=NEW.revision OR OLD.visible!=NEW.visible BEGIN
 UPDATE compact_jobs SET state='invalid',summary=NULL,diagnostic='source_version_changed' WHERE id IN(
  WITH RECURSIVE lost(id) AS(
    SELECT job FROM compact_fragments WHERE item=NEW.id
    UNION SELECT j.id FROM compact_jobs j JOIN lost ON j.prior_checkpoint=lost.id)
  SELECT id FROM lost);
 UPDATE compact_fragments SET message=NULL WHERE item=NEW.id;
 UPDATE compact_view_texts SET message=NULL WHERE item=NEW.id;
END;
