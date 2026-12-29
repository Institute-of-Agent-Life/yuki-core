-- Resolve once, inside admission. Later locator reuse must not retarget a reply.
CREATE INDEX IF NOT EXISTS event_reply_lookup ON event_locators(receiver,native_id,event_id);
CREATE TABLE event_reply_links(
 event INTEGER PRIMARY KEY REFERENCES events(id),
 target INTEGER REFERENCES events(id) CHECK(target < event),
 state TEXT NOT NULL CHECK(state IN('linked','ambiguous','external')),
 CHECK((state='linked')=(target IS NOT NULL))
);
CREATE INDEX event_reply_targets ON event_reply_links(target) WHERE target IS NOT NULL;
CREATE VIEW event_reply_resolution AS
 SELECT e.id AS event,
   CASE WHEN count(*)=1 THEN max(old.id) END AS target,
   CASE WHEN count(*)>1 THEN 'ambiguous' WHEN count(old.id)=0 THEN 'external' ELSE 'linked' END AS state
 FROM events e JOIN json_each(e.envelope,'$.segments') part ON json_extract(part.value,'$.type')='reply'
 LEFT JOIN events old ON old.id IN(
   SELECT l.event_id FROM event_locators l WHERE l.receiver=e.bot_stage
   AND l.native_id=json_extract(part.value,'$.native_id') AND l.event_id<e.id)
   AND old.entry_id=e.entry_id
 WHERE e.entry_id IS NOT NULL GROUP BY e.id;
INSERT INTO event_reply_links SELECT * FROM event_reply_resolution;

DROP TRIGGER index_observed_reply_media;
DROP VIEW media_reply_slots;
CREATE VIEW media_reply_slots AS
 SELECT l.event,coalesce((SELECT max(slot)+1 FROM media_positions WHERE event=l.event),0)+s.slot AS slot,
        s.event AS source,s.slot AS source_slot
 FROM event_reply_links l JOIN media_sources s ON s.event=l.target AND s.state!='erased'
 WHERE NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source IN(l.event,l.target));
DELETE FROM media_handles WHERE event<>source AND EXISTS(
 SELECT 1 FROM event_reply_links l WHERE l.event=media_handles.event AND l.state='ambiguous');
CREATE TRIGGER index_observed_reply_media AFTER INSERT ON events WHEN NEW.entry_id IS NOT NULL BEGIN
 INSERT INTO event_reply_links SELECT * FROM event_reply_resolution WHERE event=NEW.id;
 INSERT OR IGNORE INTO media_handles SELECT * FROM media_reply_slots WHERE event=NEW.id;
END;

-- A reply can be in main_inputs while its quoted event is only a dependency.
-- Revoke the rendered public copy without invalidating the reply itself.
CREATE TRIGGER forget_quoted_public_tail AFTER INSERT ON invalidated_sources
BEGIN
 UPDATE exec_public_tails SET message=NULL WHERE execution IN(
   SELECT i.execution FROM event_reply_links l JOIN main_inputs i ON i.event=l.event
   WHERE l.target=NEW.source
 );
END;
