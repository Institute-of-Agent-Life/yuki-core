-- Reader 263. A running group turn also reads what another turn of Yuki's wrote there. Such a line is its own row, as
-- talk is; taking the message back takes its text away. The row stays: it says the turn has read it.
CREATE TRIGGER take_back_read_line AFTER UPDATE OF recalled,body ON social_outbound WHEN NEW.recalled OR NEW.body='{}' BEGIN
 UPDATE exec_public_tails SET message=NULL WHERE first_event=last_event
  AND first_event=(SELECT event FROM personal_deliveries WHERE outbound=NEW.id);
END;
