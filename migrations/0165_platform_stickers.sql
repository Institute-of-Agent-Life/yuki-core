-- Reader 165. Telegram's animated and video stickers are stickers too, though they arrive as a file and a video:
-- whatever the platform marked is collected, not only what arrives as an image.
DROP TRIGGER queue_sticker;
CREATE TRIGGER queue_sticker AFTER INSERT ON media_sources
 WHEN EXISTS(SELECT 1 FROM events WHERE id=NEW.event AND json_type(envelope,'$.segments['||NEW.segment||'].sticker')='object') BEGIN
 INSERT INTO sticker_sources(event,slot,platform,summary)
 SELECT NEW.event,NEW.slot,a.platform,coalesce(json_extract(e.envelope,'$.segments['||NEW.segment||'].sticker.summary'),'')
 FROM events e JOIN accounts a ON a.id=e.account_id WHERE e.id=NEW.event;
END;
