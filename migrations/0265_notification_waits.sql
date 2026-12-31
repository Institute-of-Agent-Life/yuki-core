-- When a notification that was begun and could not leave is tried again: upstream waits longer after each attempt.
ALTER TABLE notification_outbox_control ADD COLUMN next_attempt INTEGER NOT NULL DEFAULT 0;
