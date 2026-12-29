-- Preview is bound to the requesting person, family and the original event.
-- There is deliberately no free-form command string for a model to execute.
CREATE TABLE own_erasure_previews(
 event INTEGER PRIMARY KEY REFERENCES events(id),
 person TEXT NOT NULL REFERENCES persons(id),
 family TEXT NOT NULL CHECK(json_valid(family))
);
CREATE TRIGGER cancel_erasure_preview AFTER INSERT ON invalidated_sources
BEGIN
 DELETE FROM own_erasure_previews WHERE event=NEW.source;
END;
