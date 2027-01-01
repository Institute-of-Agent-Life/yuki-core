-- What a plugin asked to send while it answered a call, by the call and the key it gave: the same request again is
-- answered with what became of the first, and another request under that key is refused.
CREATE TABLE plugin_sends(
    execution TEXT NOT NULL,operation TEXT NOT NULL,digest TEXT NOT NULL,media TEXT,
    PRIMARY KEY(execution,operation),FOREIGN KEY(execution,operation) REFERENCES operations(namespace,operation_id)
);
CREATE INDEX plugin_send_media ON plugin_sends(media) WHERE media IS NOT NULL;
