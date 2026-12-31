-- Reader 180. A message a limit refused is in no history a model reads, as a plugin's command is in none, and
-- memory is not extracted from it. Its sender still sees it. A batch that holds it is withdrawn: the
-- trigger of reader 90 gives its other messages back to the queue, unless they may have been paid for.
CREATE TRIGGER refused_input_history AFTER INSERT ON limited_inputs BEGIN
 UPDATE history_items SET visible=0,revision=revision+1 WHERE source_event=NEW.event;
 UPDATE extraction_events SET state='erased' WHERE event=NEW.event AND state IN('queued','blank','reserved');
 UPDATE extraction_batches SET state='invalid',diagnostic='selected_source_refused',task='{}'
  WHERE state IN('prepared','held') AND id IN(SELECT batch FROM extraction_sources WHERE event=NEW.event);
END;
UPDATE history_items SET visible=0,revision=revision+1 WHERE visible AND source_event IN(SELECT event FROM limited_inputs);
UPDATE extraction_events SET state='erased'
 WHERE state IN('queued','blank','reserved') AND event IN(SELECT event FROM limited_inputs);
UPDATE extraction_batches SET state='invalid',diagnostic='selected_source_refused',task='{}'
 WHERE state IN('prepared','held') AND id IN(SELECT batch FROM extraction_sources WHERE event IN(SELECT event FROM limited_inputs));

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
-- another Bot of the group, keeps that answer. Bots do not share the ID of a message, so `source`, a digest of the
-- group, the sender, the second and the switch, has as many places as one Bot heard messages of it.
CREATE TABLE limited_switches(
 source TEXT NOT NULL,
 place INTEGER NOT NULL,
 allowed INTEGER NOT NULL CHECK(allowed IN(0,1)),
 at INTEGER NOT NULL,
 PRIMARY KEY(source,place)
);
CREATE INDEX limited_switches_at ON limited_switches(at);
CREATE TABLE limited_switch_messages(
 source TEXT NOT NULL,
 bot TEXT NOT NULL,
 native TEXT NOT NULL,
 place INTEGER NOT NULL,
 at INTEGER NOT NULL,
 PRIMARY KEY(source,bot,native),
 UNIQUE(source,bot,place)
);
CREATE INDEX limited_switch_messages_at ON limited_switch_messages(at);
