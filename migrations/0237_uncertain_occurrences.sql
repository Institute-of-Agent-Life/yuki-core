-- A run whose outcome nobody knows is `uncertain` and is never run again; one that ended in an error is `failed`
-- and its schedule goes on. The table is made again under its own name, so what refers to it finds its rows.
PRAGMA defer_foreign_keys=ON;
CREATE TEMP TABLE kept_occurrences AS SELECT * FROM schedule_occurrences;
CREATE TEMP TABLE kept_occurrence_number AS SELECT seq FROM sqlite_sequence WHERE name='schedule_occurrences';
DROP TABLE schedule_occurrences;
CREATE TABLE schedule_occurrences(
 id INTEGER PRIMARY KEY AUTOINCREMENT,schedule INTEGER NOT NULL,version INTEGER NOT NULL,planned_utc INTEGER NOT NULL,
 execution TEXT NOT NULL UNIQUE REFERENCES executions(id) DEFERRABLE INITIALLY DEFERRED,
 owner TEXT NOT NULL,entry TEXT NOT NULL REFERENCES entries(id),
 status TEXT NOT NULL CHECK(status IN('running','succeeded','failed','uncertain','blocked','cancelled')),
 profile TEXT NOT NULL,diagnostic TEXT,work TEXT REFERENCES work_nodes(id),
 FOREIGN KEY(schedule,version) REFERENCES schedule_versions(schedule,version), UNIQUE(schedule,planned_utc));
INSERT INTO schedule_occurrences(id,schedule,version,planned_utc,execution,owner,entry,status,profile,diagnostic,work)
 SELECT id,schedule,version,planned_utc,execution,owner,entry,status,profile,diagnostic,work FROM kept_occurrences;
DELETE FROM sqlite_sequence WHERE name='schedule_occurrences';
INSERT INTO sqlite_sequence(name,seq) SELECT 'schedule_occurrences',seq FROM kept_occurrence_number;
DROP TABLE kept_occurrences;
DROP TABLE kept_occurrence_number;
CREATE UNIQUE INDEX schedule_running ON schedule_occurrences(schedule) WHERE status='running';
CREATE TRIGGER count_settled_occurrence AFTER UPDATE OF status ON schedule_occurrences
WHEN OLD.status='running' AND NEW.status!='running' BEGIN
 UPDATE schedules SET run_count=run_count+1 WHERE id=NEW.schedule;
END;
CREATE TEMP TABLE validated_occurrence_refs(count INTEGER CHECK(count=0));
INSERT INTO validated_occurrence_refs SELECT count(*) FROM pragma_foreign_key_check;
DROP TABLE validated_occurrence_refs;
PRAGMA defer_foreign_keys=OFF;
