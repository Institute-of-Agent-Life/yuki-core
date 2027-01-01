-- Reader 229. A request nobody answered that its turn goes on without, because something new was said or a person
-- resumed the Work, and where the Work's private mail stood before a request that carried some of it.
ALTER TABLE model_requests ADD COLUMN passed INTEGER NOT NULL DEFAULT 0 CHECK(passed IN(0,1));
ALTER TABLE model_requests ADD COLUMN mail_before INTEGER;
-- The requests of a Work's ended runs that no provider took, with no later one of the run that may have been taken:
-- what they carried is still to be read.
CREATE VIEW unread_requests(logical,work) AS
SELECT r.id,w.work FROM work_runs w JOIN executions x ON x.id=w.execution AND x.state NOT IN('pending','running')
 JOIN activations a ON a.execution=w.execution JOIN model_requests r ON r.activation=a.id
 WHERE coalesce(r.request_kind,'main')='main' AND NOT EXISTS(
  SELECT 1 FROM model_requests later JOIN model_attempts t ON t.logical=later.id
  WHERE later.activation=r.activation AND later.ordinal>=r.ordinal AND coalesce(later.request_kind,'main')='main'
   AND NOT(t.state='rejected' AND t.not_accepted AND NOT t.ever_unknown));
-- How often in a row the database was busy for a turn.
ALTER TABLE main_turns ADD COLUMN busy INTEGER NOT NULL DEFAULT 0;
-- A run that had read a message erased since, and whose Work goes on without it. The run itself stays erased.
CREATE TABLE rebased_runs(execution TEXT PRIMARY KEY NOT NULL REFERENCES executions(id));
