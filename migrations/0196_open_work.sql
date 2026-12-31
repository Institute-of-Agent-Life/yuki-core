-- A new session and a stop look for what is open in one conversation, not through everything it ever finished.
CREATE INDEX work_open ON work_nodes(entry,id) WHERE status NOT IN('completed','cancelled','failed');
