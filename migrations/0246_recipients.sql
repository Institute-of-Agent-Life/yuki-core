-- Which of Yuki's QQ accounts are connected now, as the gateway last said.
CREATE TABLE qq_connections(stage TEXT PRIMARY KEY REFERENCES assignments(id));
-- Whether somebody may be written to follows who they are now: a person who was paused before they were
-- merged is reached through the one they became.
DROP VIEW proactive_destinations;
CREATE VIEW proactive_destinations AS
 SELECT p.id AS person,e.id AS entry,p.admin AS admin,b.id AS stage,a.id AS actor_stage,h.native AS target
 FROM entries e JOIN assignments a ON a.id=e.actor_stage AND a.kind='person' AND a.status='active'
 JOIN assignments b ON b.id=e.bot_stage AND b.kind='self' AND b.status='active'
 JOIN accounts h ON h.id=a.account_id AND h.platform='qq'
 JOIN accounts bot ON bot.id=b.account_id AND bot.platform=h.platform AND bot.namespace=h.namespace
 JOIN persons original ON original.id=a.original_person
 JOIN persons p ON p.id=coalesce(original.current_root,original.id) AND p.enabled
 WHERE e.scope='private' AND e.closed_at IS NULL;
