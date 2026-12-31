-- A command is a message of its conversation like any other, and so is one a limit refused: Main reads both in the
-- history (upstream `services/processor.py`, `append_inbound` before any command runs). Memory is still not taken
-- from what a limit refused.
DROP TRIGGER private_command_history;
DROP TRIGGER refused_input_history;
CREATE TRIGGER refused_input_history AFTER INSERT ON limited_inputs BEGIN
 UPDATE extraction_events SET state='erased' WHERE event=NEW.event AND state IN('queued','blank','reserved');
 UPDATE extraction_batches SET state='invalid',diagnostic='selected_source_refused',task='{}'
  WHERE state IN('prepared','held') AND id IN(SELECT batch FROM extraction_sources WHERE event=NEW.event);
END;
UPDATE history_items SET visible=1,revision=revision+1 WHERE NOT visible
 AND source_event IN(SELECT event FROM host_command_events UNION SELECT event FROM limited_inputs)
 AND source_event NOT IN(SELECT source FROM invalidated_sources);
