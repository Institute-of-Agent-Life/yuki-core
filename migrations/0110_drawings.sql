-- One draw call is one durable run: recorded before its picture is paid for, never paid for twice.
-- `logical` is the paid request in model_requests; its physical attempts keep model, usage and cost.
CREATE TABLE drawings(
 id TEXT PRIMARY KEY,
 execution TEXT NOT NULL REFERENCES executions(id),
 operation TEXT NOT NULL,
 logical TEXT NOT NULL UNIQUE,
 state TEXT NOT NULL CHECK(state IN('running','succeeded','failed','unknown')),
 result TEXT,
 created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 finished TEXT,
 UNIQUE(execution,operation),
 CHECK((state='running')=(result IS NULL)),
 FOREIGN KEY(execution,operation) REFERENCES operations(namespace,operation_id)
);
CREATE INDEX drawings_running ON drawings(state) WHERE state='running';
CREATE TABLE drawing_images(
 run TEXT NOT NULL REFERENCES drawings(id),
 ordinal INTEGER NOT NULL,
 version TEXT NOT NULL REFERENCES media_versions(id),
 PRIMARY KEY(run,ordinal)
);
-- The tool results that showed a run's pictures to the model: draw itself, or a later read_command.
CREATE TABLE drawing_views(
 execution TEXT NOT NULL,
 operation TEXT NOT NULL,
 run TEXT NOT NULL REFERENCES drawings(id),
 PRIMARY KEY(execution,operation),
 FOREIGN KEY(execution,operation) REFERENCES operations(namespace,operation_id)
);
-- A provider's words about an erased request go with it; the paid attempt keeps its accounting.
CREATE TRIGGER erase_drawing_source AFTER INSERT ON invalidated_sources BEGIN
 UPDATE drawings SET result=json_object('error','source_unavailable','message','')
 WHERE state!='running' AND execution IN(SELECT id FROM executions WHERE source=NEW.source UNION SELECT execution FROM main_dependencies WHERE event=NEW.source);
END;
