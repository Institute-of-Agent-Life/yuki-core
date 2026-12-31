-- What upstream's conversation and tool settings need remembered.

-- CONVERSATION_AUTONOMOUS_DEBOUNCE_SECONDS: a group turn nobody asked for. Until its quiet time has
-- passed, another person's message takes its place.
CREATE TABLE main_quiet_turns(
 execution TEXT PRIMARY KEY REFERENCES executions(id)
);

-- CONVERSATION_SELF_WAKEUP_INTERVAL_SECONDS: one wake per person and slot, on the private route the
-- person had allowed when it was admitted.
CREATE TABLE self_wakeups(
 origin TEXT PRIMARY KEY REFERENCES main_origins(ref),
 person TEXT NOT NULL REFERENCES persons(id),
 slot TEXT NOT NULL,
 route_revision TEXT NOT NULL,
 UNIQUE(person,slot)
);

-- TOOLING_RESULT_ARTIFACT_RETENTION_SECONDS counts from here. Results stored earlier have no time
-- and are kept.
CREATE TABLE tool_artifact_times(
 handle TEXT PRIMARY KEY REFERENCES tool_artifacts(handle),
 stored INTEGER NOT NULL
);
CREATE TRIGGER time_tool_artifact AFTER INSERT ON tool_artifacts BEGIN
 INSERT INTO tool_artifact_times(handle,stored) VALUES(NEW.handle,unixepoch());
END;
