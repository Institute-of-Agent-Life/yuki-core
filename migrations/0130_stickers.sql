-- Reader 130. The picture a send asked for beside its text, from its choice to its own delivery, and
-- the stickers people sent, waiting to be collected. The collection itself is the sticker plugin's.
-- `chosen` freezes the plugin's one choice before anything is sent for it; `delivery` is the send
-- that carries it, an operation of its own, so its receipt is the platform's.
ALTER TABLE social_images ADD COLUMN chosen TEXT;
ALTER TABLE social_images ADD COLUMN delivery TEXT;
ALTER TABLE social_images ADD COLUMN error TEXT;
CREATE INDEX social_images_open ON social_images(state) WHERE state IN('pending','chosen','sending');
CREATE TRIGGER erase_chosen_image AFTER UPDATE OF state ON social_images WHEN NEW.state='erased' BEGIN
 UPDATE social_images SET chosen=NULL WHERE namespace=NEW.namespace AND operation_id=NEW.operation_id AND chosen IS NOT NULL;
END;

-- `digest` is set before the plugin is handed anything of the picture: from then on the plugin has it from this message
-- too. `release` waits for the plugin to let go of an edited message. `described` says that nothing is left to write
-- down about the picture for this platform.
CREATE TABLE sticker_sources(
 event INTEGER NOT NULL,slot INTEGER NOT NULL,platform TEXT NOT NULL,summary TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN('queued','collected','failed','erased')),
 error TEXT,digest TEXT,described INTEGER NOT NULL DEFAULT 0,release INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(event,slot),FOREIGN KEY(event,slot) REFERENCES media_sources(event,slot)
);
CREATE INDEX sticker_sources_digest ON sticker_sources(digest) WHERE digest IS NOT NULL;
CREATE INDEX sticker_sources_release ON sticker_sources(event) WHERE release;
CREATE INDEX sticker_sources_queued ON sticker_sources(event) WHERE state='queued';
CREATE TRIGGER queue_sticker AFTER INSERT ON media_sources WHEN NEW.kind='image'
 AND EXISTS(SELECT 1 FROM events WHERE id=NEW.event AND json_type(envelope,'$.segments['||NEW.segment||'].sticker')='object') BEGIN
 INSERT INTO sticker_sources(event,slot,platform,summary)
 SELECT NEW.event,NEW.slot,a.platform,coalesce(json_extract(e.envelope,'$.segments['||NEW.segment||'].sticker.summary'),'')
 FROM events e JOIN accounts a ON a.id=e.account_id WHERE e.id=NEW.event;
END;
-- Forgetting a message takes it away from the picture, collected or not. The plugin is told of the forgetting itself
-- (`source_holds`) and removes the picture with its last message.
CREATE TRIGGER erase_sticker_source AFTER INSERT ON invalidated_sources BEGIN
 UPDATE sticker_sources SET summary='',state='erased',release=0 WHERE event=NEW.source;
END;
