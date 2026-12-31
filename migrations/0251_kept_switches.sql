-- Reader 251. Upstream starts with added plugins and semantic participation off. A Host that ran them before this did so
-- without being told to, and goes on: these stand for the variable where nobody set it (`src/settings/stored.rs`).
INSERT INTO core_meta(key,value)
SELECT 'setting-kept:PLUGIN_SYSTEM_ENABLED','true' WHERE EXISTS(SELECT 1 FROM core_meta WHERE key LIKE 'plugin-install:%'
 AND json_extract(value,'$.namespace') NOT LIKE 'official.%')
UNION ALL SELECT 'setting-kept:CONVERSATION_SEMANTIC_PARTICIPATION_ENABLED','true' WHERE EXISTS(SELECT 1 FROM core_meta
 WHERE key LIKE 'plugin-install:%' AND json_type(value,'$.participation')='object');
