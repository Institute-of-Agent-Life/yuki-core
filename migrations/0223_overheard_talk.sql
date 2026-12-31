-- Reader 223. A running group turn also reads what nobody addressed to Yuki. It does not depend on such a message,
-- so forgetting one clears its line wherever it was read.
DROP TRIGGER forget_observed_talk;
CREATE TRIGGER forget_observed_talk AFTER INSERT ON invalidated_sources BEGIN
 UPDATE exec_public_tails SET message=NULL WHERE first_event=NEW.source AND last_event=NEW.source;
END;
CREATE INDEX IF NOT EXISTS public_tail_event ON exec_public_tails(first_event,last_event);
