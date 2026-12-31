-- A reply is to the message its receiving account has under that number, whichever assignment the account had then
-- (upstream identity/ingress.py resolve_canonical_reply).
DROP VIEW event_reply_resolution;
CREATE VIEW event_reply_resolution AS
 SELECT e.id AS event,
   CASE WHEN count(*)=1 THEN max(old.id) END AS target,
   CASE WHEN count(*)>1 THEN 'ambiguous' WHEN count(old.id)=0 THEN 'external' ELSE 'linked' END AS state
 FROM events e JOIN json_each(e.envelope,'$.segments') part ON json_extract(part.value,'$.type')='reply'
 LEFT JOIN events old ON old.id IN(
   SELECT l.event_id FROM event_locators l JOIN assignments heard ON heard.id=l.receiver
   JOIN assignments now ON now.id=e.bot_stage AND now.account_id=heard.account_id
   WHERE l.native_id=json_extract(part.value,'$.native_id') AND l.event_id<e.id)
   AND old.entry_id=e.entry_id AND json_extract(old.envelope,'$.kind')!='edit'
 WHERE e.entry_id IS NOT NULL GROUP BY e.id;
-- What a message quotes and this Host never stored was read from the platform with it, attachments included. Those are
-- kept with the reply: after its own, and numbered past its segments, since they are none of them. Its own are counted here,
-- as `media_positions` numbers them: that view would read every message for it.
CREATE VIEW quoted_media AS
 SELECT e.id AS event,
  (SELECT count(*) FROM json_each(e.envelope,'$.segments') s WHERE NOT(json_extract(s.value,'$.type') IN('text','mention','face','reply')
    OR (json_extract(s.value,'$.type')='opaque' AND json_extract(s.value,'$.kind') IN('yuki_context','agent_target'))))
   +json_extract(m.value,'$.slot') AS slot,
  json_array_length(e.envelope,'$.segments')+json_extract(m.value,'$.slot') AS segment,
  e.bot_stage AS stage,json_extract(m.value,'$.kind') AS kind,json_extract(m.value,'$.reference') AS origin,
  json_extract(m.value,'$.onebot') AS onebot
 FROM events e JOIN json_each(e.envelope,'$.segments') part ON json_extract(part.value,'$.type')='reply'
 JOIN json_each(part.value,'$.snapshot.media') m WHERE e.entry_id IS NOT NULL;
DROP TRIGGER index_media_slots;
CREATE TRIGGER index_media_slots AFTER INSERT ON events WHEN NEW.entry_id IS NOT NULL AND json_extract(NEW.envelope,'$.kind')='message' BEGIN
 INSERT INTO media_sources(event,slot,segment,stage,kind,origin) SELECT event,slot,segment,stage,kind,origin FROM media_positions WHERE event=NEW.id AND tag='media' AND kind IN('image','video','file','record','audio');
 INSERT INTO media_sources(event,slot,segment,stage,kind,origin) SELECT event,slot,segment,stage,kind,origin FROM quoted_media WHERE event=NEW.id AND kind IN('image','video','file','record','audio');
 INSERT INTO media_handles SELECT event,slot,event,slot FROM media_sources WHERE event=NEW.id;
END;
DROP VIEW own_media_handles;
CREATE VIEW own_media_handles AS
 SELECT h.event,h.slot,h.source,h.source_slot FROM media_handles h
 WHERE coalesce((SELECT original FROM media_edits WHERE event=h.source),h.source)
  =coalesce((SELECT original FROM media_edits WHERE event=h.event),h.event)
  AND NOT EXISTS(SELECT 1 FROM quoted_media q WHERE q.event=h.source AND q.slot=h.source_slot);
