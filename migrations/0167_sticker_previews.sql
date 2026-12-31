-- Reader 167. The still picture a platform gives with an animated or video sticker, which no model reads as it is. It
-- belongs to its original: fetched when somebody first looks, kept no longer, and gone when the message is forgotten.
CREATE TABLE sticker_previews(
 event INTEGER NOT NULL,slot INTEGER NOT NULL,origin TEXT,digest TEXT,mime TEXT,
 PRIMARY KEY(event,slot),FOREIGN KEY(event,slot) REFERENCES media_sources(event,slot)
);
CREATE INDEX sticker_previews_digest ON sticker_previews(digest) WHERE digest IS NOT NULL;
CREATE TRIGGER end_sticker_preview AFTER UPDATE OF state ON media_sources WHEN NEW.state IN('expired','erased') BEGIN
 UPDATE sticker_previews SET origin=NULL,digest=NULL,mime=NULL WHERE event=NEW.event AND slot=NEW.slot;
END;
DROP VIEW live_media_digests;
CREATE VIEW live_media_digests AS
 SELECT digest FROM media_sources WHERE digest IS NOT NULL
 UNION ALL SELECT digest FROM media_versions WHERE digest IS NOT NULL
 UNION ALL SELECT digest FROM media_reads WHERE digest IS NOT NULL
 UNION ALL SELECT digest FROM client_uploads WHERE digest IS NOT NULL
 UNION ALL SELECT digest FROM sticker_previews WHERE digest IS NOT NULL;
ALTER TABLE sticker_descriptions ADD COLUMN slot INTEGER NOT NULL DEFAULT 0;
