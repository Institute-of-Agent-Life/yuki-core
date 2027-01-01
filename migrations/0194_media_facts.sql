-- What a gateway says of a file beside where it is read from: its MIME type, its size and whether it is a sticker (upstream
-- `_attachment_metadata`). A message has the names of its own files in its envelope; those of a quoted message that was never
-- stored are here, and go whenever the message is written anew without somebody who was forgotten.
CREATE TABLE media_facts(
 event INTEGER NOT NULL,slot INTEGER NOT NULL,name TEXT,mime TEXT,size INTEGER,sticker INTEGER,summary TEXT,
 PRIMARY KEY(event,slot),FOREIGN KEY(event,slot) REFERENCES media_sources(event,slot)
);
CREATE TRIGGER erase_media_facts AFTER UPDATE OF state ON media_sources WHEN NEW.state='erased' BEGIN
 DELETE FROM media_facts WHERE event=NEW.event AND slot=NEW.slot;
END;
CREATE TRIGGER unname_media_facts AFTER UPDATE OF envelope ON events BEGIN
 UPDATE media_facts SET name=NULL,summary=NULL WHERE event=NEW.id;
END;
