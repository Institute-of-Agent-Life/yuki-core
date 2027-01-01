-- The files read_chat found in a merged forward (upstream conversation/media_index.py observe_media_slots). Each has a
-- media_sources row like any other, numbered after every attachment the message has and past its segments. This says
-- which they are and in which of the message's forwards each was first seen: they are none of the message's own, and a later read finds the same file under the same number.
CREATE TABLE forward_media(event INTEGER NOT NULL REFERENCES events(id),slot INTEGER NOT NULL,
 outer_segment INTEGER NOT NULL,identity TEXT NOT NULL,onebot TEXT,PRIMARY KEY(event,slot),UNIQUE(event,identity),
 FOREIGN KEY(event,slot) REFERENCES media_sources(event,slot));
CREATE TRIGGER erase_forward_media AFTER INSERT ON invalidated_sources BEGIN
 DELETE FROM forward_media WHERE event=NEW.source;
END;
DROP VIEW own_media_handles;
CREATE VIEW own_media_handles AS
 SELECT h.event,h.slot,h.source,h.source_slot FROM media_handles h
 WHERE coalesce((SELECT original FROM media_edits WHERE event=h.source),h.source)
  =coalesce((SELECT original FROM media_edits WHERE event=h.event),h.event)
  AND NOT EXISTS(SELECT 1 FROM quoted_media q WHERE q.event=h.source AND q.slot=h.source_slot)
  AND NOT EXISTS(SELECT 1 FROM forward_media f WHERE f.event=h.source AND f.slot=h.source_slot);
