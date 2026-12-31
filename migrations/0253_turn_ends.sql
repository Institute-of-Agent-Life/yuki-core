-- Reader 253. A turn that ran to its end says so in the trace, as an entry of its own.
CREATE TRIGGER trace_turn_ended AFTER UPDATE OF state ON executions
WHEN NEW.state='completed' AND OLD.state!='completed' AND EXISTS(SELECT 1 FROM main_turns WHERE execution=NEW.id) BEGIN
 INSERT INTO control_trace_entries(execution,kind,state) VALUES(NEW.id,'turn_end',NEW.state);
END;
