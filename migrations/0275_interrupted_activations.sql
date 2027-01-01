-- How often in a row an activation of the turn ended with its process, and how many answers the turn had then: an
-- answer begins the row again.
ALTER TABLE main_turns ADD COLUMN interrupted INTEGER NOT NULL DEFAULT 0;
ALTER TABLE main_turns ADD COLUMN interrupted_answers INTEGER NOT NULL DEFAULT 0;
