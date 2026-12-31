-- Reader 254. One file may have 20 MiB, as upstream's may (`vision_max_download_bytes`). The table of what a plugin is
-- handing over is made anew for the wider check; the chunks that refer to it are put aside meanwhile.
CREATE TEMP TABLE kept_uploads AS SELECT * FROM host_media_uploads;
CREATE TEMP TABLE kept_chunks AS SELECT * FROM host_media_chunks;
DELETE FROM host_media_chunks;
DROP TABLE host_media_uploads;
CREATE TABLE host_media_uploads(handle TEXT NOT NULL REFERENCES host_calls(handle),name TEXT NOT NULL,
 filename TEXT NOT NULL,kind TEXT NOT NULL,mime TEXT NOT NULL,digest TEXT NOT NULL,size INTEGER NOT NULL CHECK(size BETWEEN 0 AND 20971520),
 next_offset INTEGER NOT NULL DEFAULT 0,version TEXT REFERENCES media_versions(id), notification_expires INTEGER, notification_ttl INTEGER,PRIMARY KEY(handle,name));
INSERT INTO host_media_uploads(handle,name,filename,kind,mime,digest,size,next_offset,version,notification_expires,notification_ttl)
 SELECT handle,name,filename,kind,mime,digest,size,next_offset,version,notification_expires,notification_ttl FROM kept_uploads;
INSERT INTO host_media_chunks(handle,name,offset,bytes) SELECT handle,name,offset,bytes FROM kept_chunks;
DROP TABLE kept_uploads;
DROP TABLE kept_chunks;
