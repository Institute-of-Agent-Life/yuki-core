-- Reader 221. A group turn also reads what others say while it runs; such a line is its own row, first_event being
-- last_event. Forgetting the message takes the line's text away. The row stays: it says the turn has read it.
CREATE TRIGGER forget_observed_talk AFTER INSERT ON invalidated_sources BEGIN
 UPDATE exec_public_tails SET message=NULL WHERE first_event=NEW.source AND last_event=NEW.source
  AND execution IN(SELECT execution FROM main_dependencies WHERE event=NEW.source);
END;
