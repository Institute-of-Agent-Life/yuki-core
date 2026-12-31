-- The window of the conversation a message was sent to, as that was when it went. The window of the turn that sent it
-- says nothing there when the turn belongs to another conversation.
CREATE TABLE outbound_windows(outbound INTEGER PRIMARY KEY REFERENCES social_outbound(id),window INTEGER NOT NULL);
CREATE TRIGGER outbound_window AFTER INSERT ON social_outbound BEGIN
 INSERT INTO outbound_windows SELECT NEW.id,coalesce(
   (SELECT p.window FROM social_parts s JOIN social_plans p ON p.namespace=s.namespace AND p.operation_id=s.operation_id
     WHERE s.namespace=NEW.namespace AND s.child=NEW.child),
   (SELECT window FROM main_turns WHERE execution=NEW.namespace AND conversation=NEW.entry),
   (SELECT generation FROM main_windows WHERE conversation=NEW.entry),1);
END;
-- Of the messages before this only a QQ plan or the turn itself can tell.
INSERT INTO outbound_windows SELECT o.id,coalesce(p.window,t.window) FROM social_outbound o
 LEFT JOIN social_parts s ON s.namespace=o.namespace AND s.child=o.child
 LEFT JOIN social_plans p ON p.namespace=s.namespace AND p.operation_id=s.operation_id
 LEFT JOIN main_turns t ON t.execution=o.namespace
 WHERE coalesce(p.window,t.window) IS NOT NULL;
