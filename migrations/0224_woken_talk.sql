-- Reader 224. A Work that wakes in a group reads what is said there from then on: the newest event of its first request.
CREATE TABLE work_talk(execution TEXT PRIMARY KEY REFERENCES executions(id),after_event INTEGER NOT NULL);
