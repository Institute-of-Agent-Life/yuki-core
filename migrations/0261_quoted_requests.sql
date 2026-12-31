-- A message whose words a turn read beside a Work it looked at. The turn acts for nobody by them, so it does not
-- depend on the message; forgetting the message clears what the turn made of them.
CREATE TABLE quoted_requests(
 execution TEXT NOT NULL REFERENCES executions(id),event INTEGER NOT NULL REFERENCES events(id),
 PRIMARY KEY(execution,event)
) WITHOUT ROWID;
CREATE INDEX quoted_request_event ON quoted_requests(event);
