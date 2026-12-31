-- A group's display name belongs to the group: its messages and its rename notices both set it, and
-- erasing the message that carried it leaves it. No stored envelope ever held one, so none is copied.
ALTER TABLE contact_spaces ADD COLUMN name TEXT NOT NULL DEFAULT '';
