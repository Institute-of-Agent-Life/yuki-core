-- A group whose Bot is gone goes to another Bot that is in it, and one that several could answer waits for an
-- administrator. paused: no Bot hears the group until it is enabled again. switched: an administrator has switched
-- it, on or off; a takeover alone is no switch.
ALTER TABLE recovered_groups ADD COLUMN paused INTEGER NOT NULL DEFAULT 0 CHECK(paused IN(0,1));
ALTER TABLE recovered_groups ADD COLUMN switched INTEGER NOT NULL DEFAULT 1 CHECK(switched IN(0,1));
