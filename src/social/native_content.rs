//! Prepare platform-native mentions from original core accounts and observed source names.
use crate::Result;
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::{Row, SqliteConnection};
use std::{
    collections::{BTreeMap, BTreeSet},
    sync::OnceLock,
};

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Mention {
    pub start: usize,
    pub end: usize,
    pub account: String,
    pub native: String,
    pub label: String,
    pub assignment: Option<String>,
    pub source: i64,
}

#[derive(Clone)]
struct Target {
    account: String,
    native: String,
    label: String,
    assignment: Option<String>,
    source: i64,
}
const DISPLAY_NAME_LIMIT: usize = 128;

struct Position {
    at: usize,
    name: usize,
    end: Option<usize>,
    account: Option<String>,
    escaped: bool,
}
fn positions(text: &str) -> Vec<Position> {
    static ADDRESS: OnceLock<Regex> = OnceLock::new();
    let address =
        ADDRESS.get_or_init(|| Regex::new(r"https?://\S+|[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}").unwrap());
    let mut addresses = address.find_iter(text).peekable();
    let mut result = Vec::new();
    let mut cursor = 0;
    while let Some(at) = text[cursor..].find('@').map(|offset| cursor + offset) {
        while addresses.peek().is_some_and(|span| span.end() <= at) {
            addresses.next();
        }
        if let Some(span) = addresses.peek().filter(|span| span.start() <= at) {
            cursor = span.end();
            continue;
        }
        cursor = at + 1;
        let escaped = text[..at].ends_with('\\');
        let mut item = Position {
            at,
            name: cursor,
            end: None,
            account: None,
            escaped,
        };
        if !escaped {
            if let Some((id, _)) = text[cursor..]
                .strip_prefix("{account:")
                .and_then(|tail| tail.split_once('}'))
            {
                item.end = Some(cursor + "{account:".len() + id.len() + 1);
                let compact = id.replace("urn:", "").replace("uuid:", "").replace('-', "");
                if compact.len() == 32 && compact.bytes().all(|byte| byte.is_ascii_hexdigit()) {
                    item.account = Some(
                        format!(
                            "{}-{}-{}-{}-{}",
                            &compact[..8],
                            &compact[8..12],
                            &compact[12..16],
                            &compact[16..20],
                            &compact[20..]
                        )
                        .to_ascii_lowercase(),
                    );
                }
                cursor = item.end.unwrap();
            } else {
                for ch in text[cursor..].chars().take_while(|ch| {
                    ch.is_whitespace()
                        && !matches!(
                            ch,
                            '\r' | '\n' | '\u{b}' | '\u{c}' | '\u{85}' | '\u{2028}' | '\u{2029}'
                        )
                }) {
                    item.name += ch.len_utf8();
                }
            }
        }
        result.push(item);
    }
    result
}
pub(crate) fn clean_name(name: &str) -> String {
    static INVISIBLE: OnceLock<Regex> = OnceLock::new();
    let invisible = INVISIBLE.get_or_init(|| Regex::new(r"\p{C}").unwrap());
    invisible
        .replace_all(name, "")
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .take(DISPLAY_NAME_LIMIT)
        .collect::<String>()
        .trim_end()
        .to_owned()
}

/// What a text asks for: the names that may follow an @, and the accounts it names outright.
fn requested(positions: &[Position], text: &str) -> (BTreeSet<String>, BTreeSet<String>) {
    let mut names = BTreeSet::new();
    let mut accounts = BTreeSet::new();
    for item in positions.iter().filter(|item| !item.escaped) {
        if let Some(id) = &item.account {
            accounts.insert(id.clone());
        }
        if item.end.is_none() {
            let mut prefix = String::new();
            for ch in text[item.name..].chars().take(DISPLAY_NAME_LIMIT) {
                prefix.push(ch);
                names.insert(prefix.clone());
            }
        }
    }
    (names, accounts)
}

/// Whom a QQ text can mention, by the names heard in its conversation and by account.
#[derive(Default)]
pub(crate) struct Members {
    names: BTreeMap<String, Target>,
    accounts: BTreeMap<String, Target>,
}

/// A QQ mention in the text it is rendered to.
pub(crate) struct Named {
    pub text: String,
    pub mentions: Vec<Mention>,
    /// The accounts it named that are none of this platform.
    pub unresolved: Vec<String>,
}

impl Members {
    #[cfg(test)]
    pub(crate) fn of(people: &[(&str, &str, &str)], sender: &str) -> Self {
        let mut found = Self::default();
        for (account, native, name) in people {
            let target = Target {
                account: (*account).into(),
                native: (*native).into(),
                label: (*name).into(),
                assignment: None,
                source: 0,
            };
            if *account != sender {
                found.names.insert((*name).into(), target.clone());
            }
            found.accounts.insert((*account).into(), target);
        }
        found
    }

    /// Everybody `text` may mention from the Bot `sender` in `entry`. Of several who had a name there, it is the one
    /// who spoke last.
    pub(crate) async fn read(
        db: &mut SqliteConnection,
        entry: &str,
        sender: &str,
        text: &str,
    ) -> Result<Self> {
        let (names, accounts) = requested(&positions(text), text);
        let mut found = Self::default();
        if !names.is_empty() {
            let rows = sqlx::query(
                "WITH known AS(SELECT n.account,n.name,max(n.source) AS source FROM qq_social_names n JOIN events e ON e.id=n.source
                   LEFT JOIN assignments stage ON stage.id=e.actor_stage
                  WHERE n.entry=?1 AND n.name IN(SELECT value FROM json_each(?2)) AND n.name<>''
                   AND (e.actor_stage IS NULL OR stage.status='active') GROUP BY n.account,n.name)
                 SELECT k.account,k.name,k.source,a.native,
                   (SELECT r.occurred FROM qq_social_names r WHERE r.entry=?1 AND r.account=k.account AND r.name='' ORDER BY r.occurred DESC,r.source DESC LIMIT 1) AS spoke,
                   (SELECT r.source FROM qq_social_names r WHERE r.entry=?1 AND r.account=k.account AND r.name='' ORDER BY r.occurred DESC,r.source DESC LIMIT 1) AS said
                 FROM known k JOIN accounts a ON a.id=k.account JOIN assignments bot ON bot.id=?3
                 WHERE k.account<>bot.account_id ORDER BY spoke DESC,said DESC,k.account",
            )
            .bind(entry)
            .bind(serde_json::to_string(&names)?)
            .bind(sender)
            .fetch_all(&mut *db)
            .await?;
            for row in rows {
                let name: String = row.try_get("name")?;
                let target = Target {
                    account: row.try_get("account")?,
                    native: row.try_get("native")?,
                    label: name.clone(),
                    assignment: None,
                    source: row.try_get("source")?,
                };
                found.names.entry(name).or_insert(target);
            }
        }
        if !accounts.is_empty() {
            let rows = sqlx::query(
                "SELECT a.id,a.native,coalesce(
                   (SELECT n.name FROM qq_social_names n WHERE n.entry=?1 AND n.account=a.id AND n.name<>'' ORDER BY n.occurred DESC,n.source DESC LIMIT 1),
                   (SELECT n.name FROM qq_social_names n WHERE n.account=a.id AND n.name<>'' ORDER BY n.occurred DESC,n.source DESC LIMIT 1)) AS name
                 FROM json_each(?2) requested JOIN accounts a ON a.id=requested.value
                 JOIN assignments bot ON bot.id=?3 JOIN accounts self ON self.id=bot.account_id AND self.platform=a.platform AND self.namespace=a.namespace",
            )
            .bind(entry)
            .bind(serde_json::to_string(&accounts)?)
            .bind(sender)
            .fetch_all(&mut *db)
            .await?;
            for row in rows {
                let account: String = row.try_get("id")?;
                let name: Option<String> = row.try_get("name")?;
                let label = name
                    .map(|name| clean_name(&name))
                    .filter(|name| !name.is_empty())
                    .unwrap_or_else(|| "未识别成员".into());
                let target = Target {
                    account: account.clone(),
                    native: row.try_get("native")?,
                    label,
                    assignment: None,
                    source: 0,
                };
                found.accounts.insert(account, target);
            }
        }
        Ok(found)
    }

    pub(crate) fn name(&self, text: &str) -> Named {
        let positions = positions(text);
        let known = (&self.names, &self.accounts);
        let (body, mentions) = render(text, &positions, known, everyone);
        let unresolved = positions
            .iter()
            .filter_map(|item| {
                let end = item.end?;
                let known = item
                    .account
                    .as_ref()
                    .is_some_and(|id| self.accounts.contains_key(id));
                (!known).then(|| text[item.at..end].to_owned())
            })
            .collect();
        Named {
            text: body,
            mentions,
            unresolved,
        }
    }
}

/// How much of this text, which begins with an @, is QQ's mention of a whole group (upstream's
/// `adapters/onebot/social.py:35`).
fn everyone(text: &str) -> Option<usize> {
    if text.starts_with("@全体成员") {
        return Some("@全体成员".len());
    }
    let rest = text.strip_prefix("@all")?;
    (!rest.starts_with(|next: char| next.is_ascii_alphanumeric() || next == '_'))
        .then_some("@all".len())
}

/// `everyone` says how much of a text that begins with an @ nobody's name follows mentions the whole group.
fn render(
    text: &str,
    positions: &[Position],
    (names, accounts): (&BTreeMap<String, Target>, &BTreeMap<String, Target>),
    everyone: fn(&str) -> Option<usize>,
) -> (String, Vec<Mention>) {
    let mut body = String::new();
    let mut mentions = Vec::new();
    let mut cursor = 0;
    for item in positions {
        if item.at < cursor {
            continue;
        }
        body.push_str(&text[cursor..if item.escaped { item.at - 1 } else { item.at }]);
        if item.escaped {
            body.push('@');
            cursor = item.at + 1;
            continue;
        }
        let found = if let Some(end) = item.end {
            item.account
                .as_ref()
                .and_then(|id| accounts.get(id))
                .map(|target| (target, end))
        } else {
            let mut prefix = String::new();
            let mut found = None;
            for ch in text[item.name..].chars().take(DISPLAY_NAME_LIMIT) {
                prefix.push(ch);
                if let Some(target) = names.get(&prefix) {
                    found = Some((target, item.name + prefix.len()));
                }
            }
            found
        };
        if let Some((target, end)) = found {
            let start = body.len();
            if item.end.is_some() {
                body.push('@');
                body.push_str(&target.label);
            } else {
                body.push_str(&text[item.at..end]);
            }
            mentions.push(Mention {
                start,
                end: body.len(),
                account: target.account.clone(),
                native: target.native.clone(),
                label: target.label.clone(),
                assignment: target.assignment.clone(),
                source: target.source,
            });
            cursor = end;
        } else if let Some(length) = everyone(&text[item.at..]).filter(|_| item.end.is_none()) {
            let start = body.len();
            cursor = item.at + length;
            body.push_str(&text[item.at..cursor]);
            mentions.push(Mention {
                start,
                end: body.len(),
                account: String::new(),
                native: "all".into(),
                label: "全体成员".into(),
                assignment: None,
                source: 0,
            });
        } else {
            cursor = item.end.unwrap_or(item.at + 1);
            body.push_str(&text[item.at..cursor]);
        }
    }
    body.push_str(&text[cursor..]);
    (body, mentions)
}

pub(crate) async fn prepare(
    db: &mut SqliteConnection,
    plugin: &str,
    entry: &str,
    execution: &str,
    text: &str,
) -> Result<(String, Vec<Mention>)> {
    let positions = positions(text);
    let (requested_names, requested_accounts) = requested(&positions, text);
    if requested_names.is_empty() && requested_accounts.is_empty() {
        let nobody = (&BTreeMap::new(), &BTreeMap::new());
        return Ok(render(text, &positions, nobody, |_| None));
    }
    // The immutable event facts also cover data created before this reader was added.
    // Match physical entries within the same receiving stage and original Space.
    let rows = sqlx::query(
        "WITH observed AS (
          SELECT e.id AS source,e.account_id AS account,e.actor_stage AS assignment,j.value AS name,0 AS mention
          FROM events e JOIN entries source ON source.id=e.entry_id JOIN entries target ON target.id=?1
          JOIN json_each(json_array(json_extract(e.envelope,'$.sender.nickname'),json_extract(e.envelope,'$.sender.card'))) j
          WHERE e.bot_stage=(SELECT bot_stage FROM host_installations WHERE plugin=?2) AND (source.id=target.id OR source.space IS NOT NULL AND source.space=target.space)
          UNION ALL
          SELECT e.id,json_extract(j.value,'$.account'),json_extract(j.value,'$.assignment'),json_extract(j.value,'$.label'),1
          FROM events e JOIN entries source ON source.id=e.entry_id JOIN entries target ON target.id=?1 JOIN json_each(e.mentions) j
          WHERE e.bot_stage=(SELECT bot_stage FROM host_installations WHERE plugin=?2) AND (source.id=target.id OR source.space IS NOT NULL AND source.space=target.space)
        )
        SELECT o.*,a.native,
          (SELECT coalesce(recent.occurred_at,recent.observed_at) FROM events recent WHERE recent.entry_id=?1 AND recent.account_id=o.account
           AND json_extract(recent.envelope,'$.kind')='message' AND NOT EXISTS(SELECT 1 FROM invalidated_sources erased WHERE erased.source=recent.id)
           ORDER BY coalesce(recent.occurred_at,recent.observed_at) DESC,recent.id DESC LIMIT 1) AS recent_time,
          (SELECT recent.id FROM events recent WHERE recent.entry_id=?1 AND recent.account_id=o.account
           AND json_extract(recent.envelope,'$.kind')='message' AND NOT EXISTS(SELECT 1 FROM invalidated_sources erased WHERE erased.source=recent.id) ORDER BY coalesce(recent.occurred_at,recent.observed_at) DESC,recent.id DESC LIMIT 1) AS recent
        FROM observed o JOIN entries route_scope ON route_scope.id=?1 JOIN accounts a ON a.id=o.account JOIN host_installations i ON i.plugin=?2 AND i.platform=a.platform AND i.namespace=a.namespace
        JOIN events original ON original.id=o.source LEFT JOIN assignments actor ON actor.id=original.actor_stage
        LEFT JOIN assignments stage ON stage.id=o.assignment
        WHERE length(o.name)>0
          AND (route_scope.space IS NOT NULL OR o.account IN(SELECT account_id FROM assignments WHERE id IN(route_scope.actor_stage,route_scope.bot_stage)))
          AND json_extract(original.envelope,'$.kind')='message'
          AND (o.assignment IS NULL OR stage.status='active') AND (original.actor_stage IS NULL OR actor.status='active')
          AND NOT EXISTS(SELECT 1 FROM invalidated_sources erased WHERE erased.source=o.source)
        ORDER BY recent_time DESC,recent DESC,o.account,o.source DESC")
        .bind(entry).bind(plugin).fetch_all(&mut *db).await?;
    // A name never selects the installation's own Bot; an explicit account still does.
    let sender: Option<String> = sqlx::query_scalar(
        "SELECT b.account_id FROM host_installations i JOIN assignments b ON b.id=i.bot_stage WHERE i.plugin=?",
    )
    .bind(plugin)
    .fetch_optional(&mut *db)
    .await?;
    let mut names = BTreeMap::new();
    let mut observed_accounts = BTreeMap::new();
    for row in rows {
        let observed: &str = row.get("name");
        let name = if row.get::<bool, _>("mention") {
            observed.strip_prefix('@').unwrap_or(observed)
        } else {
            observed
        };
        let label = clean_name(name);
        let account: String = row.get("account");
        if label.is_empty()
            || (!requested_names.contains(&label) && !requested_accounts.contains(&account))
        {
            continue;
        }
        let target = Target {
            account,
            native: row.get("native"),
            label: label.clone(),
            assignment: row.get("assignment"),
            source: row.get("source"),
        };
        observed_accounts
            .entry(target.account.clone())
            .or_insert_with(|| target.clone());
        if sender.as_ref() != Some(&target.account) {
            names.entry(label).or_insert(target);
        }
    }
    let mut accounts = BTreeMap::new();
    if !requested_accounts.is_empty() {
        let rows = sqlx::query(
            "SELECT a.id,a.native,s.id AS assignment,coalesce(x.source,(SELECT event FROM notification_publications WHERE agent_execution=x.id),(SELECT min(event) FROM main_dependencies WHERE execution=x.id)) AS source
             FROM json_each(?1) requested JOIN accounts a ON a.id=requested.value
             JOIN host_installations i ON i.plugin=?2 AND i.platform=a.platform AND i.namespace=a.namespace
             JOIN executions x ON x.id=?3 LEFT JOIN assignments s ON s.account_id=a.id AND s.status='active'")
            .bind(serde_json::to_string(&requested_accounts)?).bind(plugin).bind(execution).fetch_all(&mut *db).await?;
        for row in rows {
            let account: String = row.get("id");
            let selected = observed_accounts.get(&account).cloned();
            accounts.insert(
                account.clone(),
                selected.unwrap_or(Target {
                    account,
                    native: row.get("native"),
                    label: "未识别成员".into(),
                    assignment: row.get("assignment"),
                    source: row.try_get("source")?,
                }),
            );
        }
    }
    Ok(render(text, &positions, (&names, &accounts), |_| None))
}

pub(crate) async fn check(
    db: &mut SqliteConnection,
    plugin: &str,
    mentions: &[Mention],
) -> Result<()> {
    let identities: BTreeSet<_> = mentions
        .iter()
        .map(|m| (&m.account, &m.native, &m.assignment, m.source))
        .collect();
    for (account, native, assignment, source) in identities {
        check_identity(db, plugin, account, native, assignment.as_deref(), source).await?;
    }
    Ok(())
}

pub(crate) async fn check_page(
    db: &mut SqliteConnection,
    plugin: &str,
    annotations: &[u8],
    admitted_identities: Option<&str>,
) -> Result<()> {
    let identities: Vec<(String, String, Option<String>, i64)> = match admitted_identities {
        Some(original) => serde_json::from_str(original)?,
        None => {
            let rows: Vec<String> = sqlx::query_scalar(
                "SELECT DISTINCT json_extract(value,'$.account','$.native','$.assignment','$.source')
                 FROM json_each(?)",
            )
            .bind(annotations)
            .fetch_all(&mut *db)
            .await?;
            rows.iter()
                .map(|row| serde_json::from_str(row))
                .collect::<std::result::Result<_, _>>()?
        }
    };
    for (account, native, assignment, source) in identities {
        check_identity(db, plugin, &account, &native, assignment.as_deref(), source).await?;
    }
    Ok(())
}

async fn check_identity(
    db: &mut SqliteConnection,
    plugin: &str,
    account: &str,
    native: &str,
    assignment: Option<&str>,
    source: i64,
) -> Result<()> {
    let valid: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM accounts a JOIN host_installations i ON i.plugin=?1 AND i.platform=a.platform AND i.namespace=a.namespace
             JOIN events e ON e.id=?5 LEFT JOIN assignments actor ON actor.id=e.actor_stage
             WHERE a.id=?2 AND a.native=?3 AND (e.actor_stage IS NULL OR actor.status='active')
             AND (?4 IS NULL AND NOT EXISTS(SELECT 1 FROM assignments s WHERE s.account_id=a.id AND s.status='active')
                  OR EXISTS(SELECT 1 FROM assignments s WHERE s.id=?4 AND s.account_id=a.id AND s.status='active'))
             AND NOT EXISTS(SELECT 1 FROM invalidated_sources erased WHERE erased.source=e.id))")
            .bind(plugin).bind(account).bind(native).bind(assignment).bind(source).fetch_one(&mut *db).await?;
    if !valid {
        return Err("original mention account, stage or source changed".into());
    }
    Ok(())
}

pub(crate) fn decode(args: &Value) -> Result<Vec<Mention>> {
    Ok(args
        .get("mentions")
        .map(|value| serde_json::from_value(value.clone()))
        .transpose()?
        .unwrap_or_default())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fixed_legacy_mentions_preserve_rendered_text_and_utf8_ranges() {
        let oracle: Value = serde_json::from_str(include_str!(
            "../../fixtures/social/v4-native-mentions.json"
        ))
        .unwrap();
        assert_eq!(
            oracle["baseline"],
            "329ca7c487414d2f54ddd98ff4727446ed2446cd"
        );
        let first = Target {
            account: "00000000-0000-4000-8000-000000000001".into(),
            native: "ou_original".into(),
            label: "小雪".into(),
            assignment: Some("stage-original".into()),
            source: 1,
        };
        let second = Target {
            account: "00000000-0000-4000-8000-000000000002".into(),
            native: "ou_second".into(),
            label: "小雪子".into(),
            assignment: Some("stage-second".into()),
            source: 2,
        };
        let names = BTreeMap::from([
            (first.label.clone(), first.clone()),
            (second.label.clone(), second),
        ]);
        let accounts = BTreeMap::from([(first.account.clone(), first)]);
        for case in oracle["cases"].as_array().unwrap() {
            let raw = case["input"].as_str().unwrap();
            let (body, mentions) = render(raw, &positions(raw), (&names, &accounts), |_| None);
            assert_eq!(body, case["text"], "{raw}");
            assert_eq!(
                serde_json::to_value(mentions).unwrap(),
                case["mentions"],
                "{raw}"
            );
        }
        for case in oracle["sanitized_names"].as_array().unwrap() {
            assert_eq!(clean_name(case["input"].as_str().unwrap()), case["result"]);
        }
    }
}
