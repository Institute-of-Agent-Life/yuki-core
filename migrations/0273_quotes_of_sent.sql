-- Reader 273. A quote names the message this Host sent, which a platform's echo may never have brought: by the number its
-- receiving account has it under, or, where an upload to a group gave none, by the file ID the quote carries. A name
-- proves nothing, and two messages with one ID name neither (upstream identity/ingress.py `resolve_canonical_reply`).
CREATE INDEX social_outbound_files ON social_outbound(entry,file_id) WHERE file_id IS NOT NULL;
CREATE INDEX social_outbound_echoes ON social_outbound(echo_event) WHERE echo_event IS NOT NULL;
DROP VIEW event_reply_resolution;
CREATE VIEW event_reply_resolution AS
 SELECT e.id AS event,
   CASE WHEN count(*)=1 THEN max(old.id) END AS target,
   CASE WHEN count(*)>1 THEN 'ambiguous' WHEN count(old.id)=0 THEN 'external' ELSE 'linked' END AS state
 FROM events e JOIN json_each(e.envelope,'$.segments') part ON json_extract(part.value,'$.type')='reply'
 LEFT JOIN events old ON old.id IN(
   SELECT coalesce((SELECT d.event FROM social_outbound o JOIN personal_deliveries d ON d.outbound=o.id WHERE o.echo_event=l.event_id),l.event_id)
   FROM event_locators l JOIN assignments heard ON heard.id=l.receiver
   JOIN assignments now ON now.id=e.bot_stage AND now.account_id=heard.account_id
   WHERE l.native_id=json_extract(part.value,'$.native_id') AND l.event_id<e.id
   UNION
   SELECT d.event FROM assignments now JOIN assignments heard ON heard.account_id=now.account_id
   JOIN social_outbound o ON o.stage=heard.id AND o.entry=e.entry_id AND o.locator=json_extract(part.value,'$.native_id') AND o.body!='{}'
   JOIN personal_deliveries d ON d.outbound=o.id WHERE now.id=e.bot_stage
   UNION
   SELECT d.event FROM json_each(part.value,'$.snapshot.media') m
   JOIN social_outbound o ON o.entry=e.entry_id AND o.file_id=json_extract(m.value,'$.onebot.file_id') AND o.locator IS NULL AND o.body!='{}'
   JOIN personal_deliveries d ON d.outbound=o.id
   WHERE json_extract(part.value,'$.snapshot.ours') AND json_extract(m.value,'$.kind')='file'
    AND NOT EXISTS(SELECT 1 FROM event_locators l JOIN events known ON known.id=l.event_id AND known.entry_id=e.entry_id
     JOIN assignments heard ON heard.id=l.receiver JOIN assignments now ON now.id=e.bot_stage AND now.account_id=heard.account_id
     WHERE l.native_id=json_extract(part.value,'$.native_id') AND l.event_id<e.id)
    AND NOT EXISTS(SELECT 1 FROM assignments now JOIN assignments heard ON heard.account_id=now.account_id
     JOIN social_outbound s ON s.stage=heard.id AND s.entry=e.entry_id AND s.locator=json_extract(part.value,'$.native_id') AND s.body!='{}'
     WHERE now.id=e.bot_stage))
   AND old.id<e.id AND old.entry_id=e.entry_id AND json_extract(old.envelope,'$.kind')!='edit'
 WHERE e.entry_id IS NOT NULL GROUP BY e.id;
