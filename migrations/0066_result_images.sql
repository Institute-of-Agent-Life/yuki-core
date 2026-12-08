-- Reader 66. read_result shows the images of the stored result it read. Each is bound to the read
-- that checked the result's handle and version, and goes with the presentation it was read from.
CREATE TABLE result_image_reads(execution TEXT NOT NULL,operation TEXT NOT NULL,handle TEXT NOT NULL,ordinal INTEGER NOT NULL,
 PRIMARY KEY(execution,operation,handle,ordinal),FOREIGN KEY(execution,operation) REFERENCES operations(namespace,operation_id),
 FOREIGN KEY(handle,ordinal) REFERENCES host_media_presentations(handle,ordinal) ON DELETE CASCADE);
