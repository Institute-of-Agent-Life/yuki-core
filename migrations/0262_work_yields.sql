-- The run of a Work that let a turn of its conversation go first: it asks the model again once that turn is over.
CREATE TABLE work_yields(
 execution TEXT PRIMARY KEY REFERENCES executions(id),turn TEXT NOT NULL REFERENCES executions(id)
) WITHOUT ROWID;
