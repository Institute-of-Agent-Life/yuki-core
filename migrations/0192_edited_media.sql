-- An edited message is one message with new content: its attachments, and those of an answer to it, are the ones it has
-- now (upstream conversation/media_service.py). One that the edit left as it was keeps its bytes, its still picture and
-- the time it lasts; another picture, or another still picture, is a new attachment with a life of its own.
CREATE TABLE media_edits(event INTEGER PRIMARY KEY REFERENCES events(id),original INTEGER NOT NULL REFERENCES events(id));
CREATE INDEX media_edits_original ON media_edits(original);
-- Each message and its attachments: the ones that are its own, not those of the message it answers.
CREATE VIEW own_media_handles AS
 SELECT h.event,h.slot,h.source,h.source_slot FROM media_handles h
 WHERE coalesce((SELECT original FROM media_edits WHERE event=h.source),h.source)
  =coalesce((SELECT original FROM media_edits WHERE event=h.event),h.event);
DROP TRIGGER index_media_slots;
DROP TRIGGER index_observed_reply_media;
DROP VIEW media_reply_slots;
DROP VIEW media_positions;
CREATE VIEW media_positions AS
 SELECT e.id AS event,CAST(s.key AS INTEGER) AS segment,e.bot_stage AS stage,
 json_extract(s.value,'$.kind') AS kind,json_extract(s.value,'$.reference') AS origin,
 sum(CASE WHEN json_extract(s.value,'$.type') IN ('text','mention','face','reply')
 OR (json_extract(s.value,'$.type')='opaque' AND json_extract(s.value,'$.kind') IN ('yuki_context','agent_target')) THEN 0 ELSE 1 END)
 OVER(PARTITION BY e.id ORDER BY CAST(s.key AS INTEGER))-1 AS slot,json_extract(s.value,'$.type') AS tag
 FROM events e,json_each(e.envelope,'$.segments') s WHERE e.entry_id IS NOT NULL AND json_extract(e.envelope,'$.kind') IN('message','edit');
CREATE VIEW media_reply_slots AS
 SELECT l.event,coalesce((SELECT max(slot)+1 FROM media_positions WHERE event=l.event),0)+h.slot AS slot,
        s.event AS source,s.slot AS source_slot
 FROM event_reply_links l JOIN own_media_handles h ON h.event=l.target
 JOIN media_sources s ON s.event=h.source AND s.slot=h.source_slot AND s.state!='erased'
 WHERE NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source IN(l.event,l.target,s.event));
CREATE TRIGGER index_media_slots AFTER INSERT ON events WHEN NEW.entry_id IS NOT NULL AND json_extract(NEW.envelope,'$.kind')='message' BEGIN
 INSERT INTO media_sources(event,slot,segment,stage,kind,origin) SELECT event,slot,segment,stage,kind,origin FROM media_positions WHERE event=NEW.id AND tag='media' AND kind IN('image','video','file','record','audio');
 INSERT INTO media_handles SELECT event,slot,event,slot FROM media_sources WHERE event=NEW.id;
END;
-- An edit has the native name of the message it edits. An answer is to that message, not to one of two.
DROP VIEW event_reply_resolution;
CREATE VIEW event_reply_resolution AS
 SELECT e.id AS event,
   CASE WHEN count(*)=1 THEN max(old.id) END AS target,
   CASE WHEN count(*)>1 THEN 'ambiguous' WHEN count(old.id)=0 THEN 'external' ELSE 'linked' END AS state
 FROM events e JOIN json_each(e.envelope,'$.segments') part ON json_extract(part.value,'$.type')='reply'
 LEFT JOIN events old ON old.id IN(
   SELECT l.event_id FROM event_locators l WHERE l.receiver=e.bot_stage
   AND l.native_id=json_extract(part.value,'$.native_id') AND l.event_id<e.id)
   AND old.entry_id=e.entry_id AND json_extract(old.envelope,'$.kind')!='edit'
 WHERE e.entry_id IS NOT NULL GROUP BY e.id;
CREATE TRIGGER index_observed_reply_media AFTER INSERT ON events WHEN NEW.entry_id IS NOT NULL BEGIN
 INSERT INTO event_reply_links SELECT * FROM event_reply_resolution WHERE event=NEW.id;
 INSERT OR IGNORE INTO media_handles SELECT * FROM media_reply_slots WHERE event=NEW.id;
END;
-- A forgotten message takes with it what its edits brought.
CREATE TRIGGER erase_edited_media AFTER INSERT ON invalidated_sources
 WHEN EXISTS(SELECT 1 FROM media_edits WHERE original=NEW.source) BEGIN
 UPDATE media_sources SET origin=NULL,digest=NULL,mime=NULL,state='erased' WHERE event IN(SELECT event FROM media_edits WHERE original=NEW.source);
 DELETE FROM media_handles WHERE source IN(SELECT event FROM media_edits WHERE original=NEW.source);
 UPDATE sticker_sources SET summary='',digest=NULL,state=CASE state WHEN 'queued' THEN 'erased' ELSE state END
  WHERE event IN(SELECT event FROM media_edits WHERE original=NEW.source);
END;
