-- Reader 198. A typed stop of a conversation bounds its messages by their order. One still `asked` holds what came after
-- it; once `done`, written with what it cancelled, nothing said before it starts any more. One that was refused or
-- failed stays `asked` and, no longer pending, holds nothing.
ALTER TABLE chat_commands ADD COLUMN stop TEXT CHECK(stop IN('asked','done'));
CREATE VIEW stops_waiting(event,entry) AS
 SELECT c.event,e.entry_id FROM chat_commands c JOIN events e ON e.id=c.event
 WHERE c.state='pending' AND c.stop='asked' AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=c.event);
