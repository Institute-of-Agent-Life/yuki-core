-- Reader 195. What a person asked Yuki to do with the session once the running turn has ended. It is written with the
-- answer that promises it, and settled once.
CREATE TABLE session_wishes(
 id INTEGER PRIMARY KEY,
 execution TEXT NOT NULL REFERENCES executions(id),
 -- The tool call. Its operation keeps the words that came with it, and loses them when their message is erased.
 call TEXT NOT NULL,
 action TEXT NOT NULL CHECK(action IN('new','compact','stop')),
 conversation TEXT NOT NULL REFERENCES entries(id),
 generation INTEGER NOT NULL,
 -- The last message the turn had read. A new session starts after it.
 since INTEGER NOT NULL REFERENCES events(id),
 state TEXT NOT NULL DEFAULT 'waiting' CHECK(state IN('waiting','done','dropped')),
 UNIQUE(execution,call)
);
CREATE INDEX session_wishes_waiting ON session_wishes(conversation) WHERE state='waiting';
-- Where each session of a conversation starts. `/ai new` is a control and no part of a conversation; the message that
-- made Yuki start a session is an ordinary one, so it has no row among the controls.
CREATE VIEW session_starts(event,generation) AS
 SELECT event,generation FROM main_controls WHERE command='/ai new'
 UNION ALL SELECT since,generation+1 FROM session_wishes WHERE action='new' AND state='done';
