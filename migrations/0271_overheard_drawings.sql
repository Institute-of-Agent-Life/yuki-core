-- Reader 271. `talk`: the turn only read an erased message among what its group said. What it asked and was told goes;
-- a drawing it made rests on nothing of that and stays, as upstream's `purge_scope` leaves the workspace.
ALTER TABLE memory_read_redactions ADD COLUMN talk INTEGER NOT NULL DEFAULT 0 CHECK(talk IN(0,1));
DROP TRIGGER forget_drawing_memory;
CREATE TRIGGER forget_drawing_memory AFTER INSERT ON memory_read_redactions WHEN NOT NEW.talk BEGIN
 INSERT INTO forgotten_drawings VALUES(NEW.execution);
END;
CREATE TRIGGER forget_drawing_memory_later AFTER UPDATE OF talk ON memory_read_redactions WHEN OLD.talk AND NOT NEW.talk BEGIN
 INSERT INTO forgotten_drawings VALUES(NEW.execution);
END;
