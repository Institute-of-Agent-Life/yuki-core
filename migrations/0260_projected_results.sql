-- A stored result whose body is what the model reads of it, so read_result's paths start at its root. Bodies
-- stored before this keep the whole receipt, read from its `result`; their handles stay as readable as they were.
CREATE TABLE projected_results(handle TEXT PRIMARY KEY REFERENCES tool_artifacts(handle)) WITHOUT ROWID;
