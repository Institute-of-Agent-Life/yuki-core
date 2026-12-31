-- Reader 180. A message a limit refused is in no history a model reads, as a plugin's command is in none. Its
-- sender still sees it.
CREATE TRIGGER refused_input_history AFTER INSERT ON limited_inputs BEGIN
 UPDATE history_items SET visible=0,revision=revision+1 WHERE source_event=NEW.event;
END;
UPDATE history_items SET visible=0,revision=revision+1 WHERE visible AND source_event IN(SELECT event FROM limited_inputs);

-- The last minute counts from when this Host let a request through. A group's switch is counted as well, and is
-- no stored message, so a row may have none. The rows of the last minute are not carried over.
DROP TABLE admitted_requests;
CREATE TABLE admitted_requests(
 event INTEGER UNIQUE REFERENCES events(id),
 person TEXT NOT NULL,
 space TEXT,
 category TEXT NOT NULL CHECK(category IN('command','chat')),
 at INTEGER NOT NULL
);
CREATE INDEX admitted_by_person ON admitted_requests(person,category,at);
CREATE INDEX admitted_in_space ON admitted_requests(space,category,at) WHERE space IS NOT NULL;
CREATE INDEX admitted_at ON admitted_requests(at);

-- What a switch of a group was told by the limits, for a day: the same one again, from the platform or through
-- another Bot of the group, keeps that answer. `source` is a digest of the group, the sender and the time.
CREATE TABLE limited_switches(
 source TEXT PRIMARY KEY,
 allowed INTEGER NOT NULL CHECK(allowed IN(0,1)),
 at INTEGER NOT NULL
);
CREATE INDEX limited_switches_at ON limited_switches(at);
