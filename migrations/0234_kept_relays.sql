-- Reader 234. Forgetting a person takes what they wrote and their private conversations; what Yuki said elsewhere is hers
-- and stays (upstream `apply_person_forget`), without the message that caused it and without a reply to theirs.
-- `shown` = 0 where upstream starts the conversation anew at the forget: read_chat finds the message, a turn's history does not.
CREATE TABLE kept_after_forget(outbound INTEGER PRIMARY KEY REFERENCES social_outbound(id),shown INTEGER NOT NULL DEFAULT 1 CHECK(shown IN(0,1)));
DROP VIEW personal_live_deliveries;
CREATE VIEW personal_live_deliveries AS
 SELECT o.*,d.event FROM social_outbound o JOIN personal_deliveries d ON d.outbound=o.id JOIN executions x ON x.id=o.namespace
 WHERE NOT o.recalled AND o.body!='{}' AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source IN(d.event,o.echo_event))
 AND (EXISTS(SELECT 1 FROM kept_after_forget k WHERE k.outbound=o.id)
  OR NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=x.source OR i.source IN(SELECT event FROM main_dependencies WHERE execution=x.id)));
