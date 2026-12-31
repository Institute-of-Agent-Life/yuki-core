//! What a member somebody mentions without a name is called: what they were called where they last spoke here, else
//! their own name anywhere, as upstream's `identity/ingress.py` has it. It is kept with the message it was read for.
use super::admit::{Frame, Kind, Segment};
use crate::{Result, social::native_content::clean_name};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::collections::BTreeMap;

async fn called(conn: &mut SqliteConnection, entry: &str, account: &str) -> Result<String> {
    let name: Option<Option<String>> = sqlx::query_scalar(
        "SELECT coalesce(
           (SELECT coalesce(nullif(trim(json_extract(e.envelope,'$.sender.card')),''),nullif(trim(json_extract(e.envelope,'$.sender.nickname')),''))
            FROM qq_social_names n JOIN events e ON e.id=n.source AND e.account_id=n.account
            WHERE n.entry=?1 AND n.account=a.id AND n.name<>'' ORDER BY n.occurred DESC,n.source DESC LIMIT 1),
           (SELECT nullif(trim(json_extract(e.envelope,'$.sender.nickname')),'')
            FROM qq_social_names n JOIN events e ON e.id=n.source AND e.account_id=n.account
            WHERE n.account=a.id AND n.name<>'' AND n.name=json_extract(e.envelope,'$.sender.nickname')
            ORDER BY n.occurred DESC,n.source DESC LIMIT 1))
         FROM accounts a WHERE a.id=?2 AND a.platform='qq'
          AND NOT EXISTS(SELECT 1 FROM assignments s WHERE s.account_id=a.id AND s.kind='self')",
    )
    .bind(entry)
    .bind(account)
    .fetch_optional(conn)
    .await?;
    Ok(clean_name(name.flatten().as_deref().unwrap_or("")))
}

/// The message and its mentions with the names it lacked, or None when it lacks none that is known.
pub(super) async fn named(
    conn: &mut SqliteConnection,
    entry: Option<&str>,
    frame: &Frame,
    mentions: &Value,
) -> Result<Option<(Frame, Value)>> {
    let Some(entry) = entry.filter(|_| frame.kind == Kind::Message) else {
        return Ok(None);
    };
    let mut names: BTreeMap<String, String> = BTreeMap::new();
    let mut frame = frame.clone();
    let mut mentions = mentions.clone();
    let mut found = false;
    let segments = frame
        .segments
        .iter_mut()
        .filter_map(|segment| match segment {
            Segment::Mention { account, label, .. } => Some((account.clone(), label)),
            _ => None,
        });
    for (position, (account, label)) in segments.enumerate() {
        let Some(account) = account.filter(|_| label.is_empty()) else {
            continue;
        };
        if !names.contains_key(&account) {
            let name = called(conn, entry, &account).await?;
            names.insert(account.clone(), name);
        }
        let name = &names[&account];
        if name.is_empty() {
            continue;
        }
        label.clone_from(name);
        if let Some(mention) = mentions.get_mut(position) {
            mention["label"] = json!(name);
        }
        found = true;
    }
    Ok(found.then_some((frame, mentions)))
}
