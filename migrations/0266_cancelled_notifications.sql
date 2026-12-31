-- A notification whose target may not be written to any more is cancelled, not failed: upstream `revoke_target` and
-- `_deliver` end it so. The table is made anew for the wider check; the rows that refer to it are put aside meanwhile.
CREATE TEMP TABLE kept_deliveries AS SELECT * FROM notification_deliveries;
CREATE TEMP TABLE kept_control AS SELECT * FROM notification_outbox_control;
DELETE FROM notification_outbox_control;
DROP TABLE notification_deliveries;
CREATE TABLE notification_deliveries(
    publication TEXT NOT NULL REFERENCES notification_publications(id),ordinal INTEGER NOT NULL,
    execution TEXT NOT NULL,operation TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN('pending','confirmed','failed','unknown','cancelled','erased')),
    PRIMARY KEY(publication,ordinal),FOREIGN KEY(execution,operation) REFERENCES operations(namespace,operation_id)
);
INSERT INTO notification_deliveries(publication,ordinal,execution,operation,state)
 SELECT publication,ordinal,execution,operation,state FROM kept_deliveries;
INSERT INTO notification_outbox_control(id,publication,ordinal,revision,attempts,max_attempts,error_category,next_attempt)
 SELECT id,publication,ordinal,revision,attempts,max_attempts,error_category,next_attempt FROM kept_control;
DROP TABLE kept_deliveries;
DROP TABLE kept_control;
CREATE TRIGGER notification_outbox_identity AFTER INSERT ON notification_deliveries BEGIN
    INSERT INTO notification_outbox_control(publication,ordinal) VALUES(NEW.publication,NEW.ordinal);
END;
CREATE TRIGGER notification_outbox_revision AFTER UPDATE OF state ON notification_deliveries
WHEN NEW.state!=OLD.state BEGIN
    UPDATE notification_outbox_control SET revision=revision+1
    WHERE publication=NEW.publication AND ordinal=NEW.ordinal;
END;
