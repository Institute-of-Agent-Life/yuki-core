-- A member somebody mentioned by name can be mentioned by that name before they have said anything themselves.
INSERT OR IGNORE INTO qq_social_names(entry,source,account,name,occurred)
 SELECT e.entry_id,e.id,a.id,ltrim(json_extract(m.value,'$.label'),'@'),coalesce(e.occurred_at,e.observed_at)
 FROM events e JOIN json_each(iif(json_valid(e.mentions),e.mentions,'[]')) m JOIN accounts a ON a.id=json_extract(m.value,'$.account') AND a.platform='qq'
 WHERE e.entry_id IS NOT NULL AND json_extract(e.envelope,'$.kind')='message' AND a.id<>e.account_id
 AND ltrim(coalesce(json_extract(m.value,'$.label'),''),'@')<>''
 AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id);
CREATE TRIGGER snapshot_qq_mentions AFTER INSERT ON events WHEN NEW.entry_id IS NOT NULL AND NEW.mentions<>'[]'
 AND json_extract(NEW.envelope,'$.kind')='message' BEGIN
 INSERT OR IGNORE INTO qq_social_names(entry,source,account,name,occurred)
  SELECT NEW.entry_id,NEW.id,a.id,ltrim(json_extract(m.value,'$.label'),'@'),coalesce(NEW.occurred_at,NEW.observed_at)
  FROM json_each(iif(json_valid(NEW.mentions),NEW.mentions,'[]')) m JOIN accounts a ON a.id=json_extract(m.value,'$.account') AND a.platform='qq'
  WHERE a.id<>NEW.account_id AND ltrim(coalesce(json_extract(m.value,'$.label'),''),'@')<>'';
END;
-- What a forget takes out of a message's mentions goes from here as well, and only that.
CREATE TRIGGER forget_qq_mentions AFTER UPDATE OF mentions ON events WHEN NEW.mentions<>OLD.mentions BEGIN
 DELETE FROM qq_social_names WHERE source=NEW.id AND account<>NEW.account_id AND NOT EXISTS(
  SELECT 1 FROM json_each(iif(json_valid(NEW.mentions),NEW.mentions,'[]')) m
  WHERE json_extract(m.value,'$.account')=qq_social_names.account AND ltrim(json_extract(m.value,'$.label'),'@')=qq_social_names.name);
END;
CREATE INDEX qq_account_names ON qq_social_names(account,occurred DESC,source DESC);
