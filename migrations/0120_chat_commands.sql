-- A management command a person sent in chat. Its words stay in the original event, which erasure
-- already clears; this row only says how far it came. The reply is the event's row in
-- memory_command_events.
CREATE TABLE chat_commands(
 event INTEGER PRIMARY KEY REFERENCES events(id),
 execution TEXT NOT NULL UNIQUE REFERENCES executions(id),
 -- asked: an irreversible command that waits for its sender's next message to confirm it.
 state TEXT NOT NULL CHECK(state IN('pending','asked','done')),
 -- Set on the message that confirmed an earlier command: that command's event.
 confirms INTEGER UNIQUE REFERENCES chat_commands(event)
);
CREATE INDEX chat_commands_pending ON chat_commands(event) WHERE state='pending';
