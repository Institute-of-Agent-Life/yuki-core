-- What a deployment sets with upstream's variables and the database has to know.

-- EXECUTION_TRACE_RETENTION_DAYS. Without a row, trace entries keep their 30 days.
CREATE TABLE control_trace_retention(
 id INTEGER PRIMARY KEY CHECK(id=1),
 days INTEGER NOT NULL CHECK(days BETWEEN 1 AND 365)
);
CREATE TRIGGER retain_control_trace AFTER INSERT ON control_trace_entries
WHEN EXISTS(SELECT 1 FROM control_trace_retention) BEGIN
 UPDATE control_trace_entries SET expires=created+86400*(SELECT days FROM control_trace_retention) WHERE id=NEW.id;
END;

-- A message PER_USER_REQUESTS_PER_MINUTE, PER_GROUP_REQUESTS_PER_MINUTE or MAX_INPUT_CHARACTERS
-- keeps from Main, and the one sentence its sender gets instead.
CREATE TABLE limited_inputs(
 event INTEGER PRIMARY KEY REFERENCES events(id),
 execution TEXT NOT NULL REFERENCES executions(id),
 notice TEXT NOT NULL,
 reply_state TEXT
);

-- WATCHDOG_NOTIFY_MIN_INTERVAL_SECONDS counts from a person's last report. Older reports have no time.
ALTER TABLE watchdog_reports ADD COLUMN reported_at INTEGER;
