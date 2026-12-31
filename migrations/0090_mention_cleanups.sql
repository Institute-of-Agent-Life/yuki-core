-- What each forget took out of a message somebody else sent: which of its mentions, by their order, and the
-- account stages whose numbers left its text. The message keeps no trace of whom they named, so a redelivery
-- is cleaned by this row and not by who holds a number when it arrives.
CREATE TABLE mention_cleanups(
 event INTEGER NOT NULL REFERENCES events(id),
 watermark INTEGER NOT NULL REFERENCES person_forgets(watermark),
 mentions TEXT NOT NULL CHECK(json_type(mentions)='array'),
 stages TEXT NOT NULL CHECK(json_type(stages)='array'),
 PRIMARY KEY(event,watermark));
CREATE INDEX mention_cleanups_watermark ON mention_cleanups(watermark,event);
-- Messages an earlier reader already cleaned still name the person in their mentions column.
INSERT INTO mention_cleanups(event,watermark,mentions,stages)
 SELECT e.id,f.watermark,json_group_array(m.key),(
  SELECT json_group_array(s.id) FROM assignments s JOIN accounts a ON a.id=s.account_id
  JOIN accounts receiver ON receiver.id=e.account_id AND receiver.platform=a.platform AND receiver.namespace=a.namespace
  JOIN forgotten_people member ON member.person=s.original_person AND member.watermark=f.watermark
  WHERE min(coalesce(e.occurred_at,e.observed_at),e.observed_at)>=coalesce(s.started_at,CASE WHEN s.previous IS NOT NULL THEN s.first_observed END,-9223372036854775808)
  AND min(coalesce(e.occurred_at,e.observed_at),e.observed_at)<coalesce(s.ended_at,9223372036854775807))
 FROM events e JOIN json_each(e.mentions) m JOIN forgotten_people f ON f.person=json_extract(m.value,'$.original')
 WHERE json_extract(m.value,'$.native')='[已删除用户]' GROUP BY e.id,f.watermark;
UPDATE events SET mentions=(
 SELECT json_group_array(json(CASE WHEN json_extract(value,'$.native')='[已删除用户]'
  THEN json_set(value,'$.original',NULL) ELSE value END)) FROM (SELECT value FROM json_each(events.mentions) ORDER BY key))
 WHERE id IN(SELECT event FROM mention_cleanups);
DROP VIEW participation_erased_mentions;
CREATE VIEW participation_erased_mentions AS
 SELECT event,watermark FROM mention_cleanups
 UNION
 SELECT m.event,f.watermark FROM event_person_mentions m JOIN forgotten_people f USING(person);
