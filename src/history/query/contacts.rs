use super::reach;
use crate::Result;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
#[derive(Clone, Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Source {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) platform: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) scope: Option<String>,
}
impl Source {
    pub(crate) fn selected(&self) -> bool {
        self.platform.is_some() || self.scope.is_some()
    }
}
/// A person or group search: the one an internal ID names, or those a name or an account matches.
#[derive(Clone)]
pub(crate) struct Contacts {
    pub(crate) account: Option<String>,
    pub(crate) kind: String,
    pub(crate) target: Option<Target>,
    pub(crate) display_name: String,
    pub(crate) source: Option<Source>,
    pub(crate) limit: i64,
    pub(crate) cursor: Option<String>,
}
/// A conversation search: at most one internal ID selects the conversations.
#[derive(Default)]
pub(crate) struct Conversations {
    pub(crate) target: Option<Target>,
    pub(crate) source: Option<Source>,
    pub(crate) display_name: String,
    pub(crate) limit: i64,
    pub(crate) cursor: Option<String>,
}
#[derive(Clone, Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Target {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) conversation_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) person_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) space_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) binding_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) operation_id: Option<String>,
}
impl Target {
    /// The one supplied selector, or an error when none or several are.
    pub(crate) fn one(&self) -> Result<(&'static str, &str)> {
        let supplied = [
            ("conversation_id", &self.conversation_id),
            ("person_id", &self.person_id),
            ("space_id", &self.space_id),
            ("binding_id", &self.binding_id),
            ("operation_id", &self.operation_id),
        ]
        .into_iter()
        .filter_map(|(k, v)| v.as_deref().map(|s| (k, s)))
        .collect::<Vec<_>>();
        let [one] = supplied.as_slice() else {
            return Err("exactly one original conversation selector required".into());
        };
        Ok(*one)
    }
}
/// One conversation the reader may see, as the directory lists it.
pub(crate) struct Conversation {
    pub(crate) id: String,
    pub(crate) scope: String,
    pub(crate) person: Option<String>,
    pub(crate) space: Option<String>,
    pub(crate) binding: Option<String>,
    pub(crate) thread: Option<String>,
    pub(crate) platform: Option<String>,
    pub(crate) display_name: String,
    pub(crate) binding_status: Option<String>,
    pub(crate) presence_status: Option<String>,
}
impl Conversation {
    /// Only what is no longer current says so, and what is unknown is left out.
    fn value(&self) -> Value {
        let past = |status: &Option<String>| status.clone().filter(|status| status != "active");
        let mut row = json!({"conversation_id":self.id,"platform":self.platform,"scope":self.scope,
            "name":Some(&self.display_name).filter(|name| !name.is_empty()),"thread_id":self.thread,
            "binding_status":past(&self.binding_status),"presence_status":past(&self.presence_status)});
        if let Some(row) = row.as_object_mut() {
            row.retain(|_, value| !value.is_null());
        }
        row
    }
}
pub(crate) const PAGE: i64 = 20;
fn bounds(limit: i64, cursor: Option<&str>, source: Option<&Source>) -> Result<()> {
    if limit < 1
        || limit == i64::MAX
        || cursor.is_some_and(|c| !uuid(c))
        || source.is_some_and(|s| {
            s.scope
                .as_deref()
                .is_some_and(|c| !matches!(c, "private" | "group"))
        })
    {
        return Err("invalid contact page or source".into());
    }
    Ok(())
}
pub(crate) fn uuid(v: &str) -> bool {
    v.len() == 36
        && v.bytes().enumerate().all(|(i, c)| {
            if matches!(i, 8 | 13 | 18 | 23) {
                c == b'-'
            } else {
                c.is_ascii_hexdigit()
            }
        })
}
/// find_contacts for people and groups, over what the reader reaches.
pub(crate) async fn find_contacts(
    db: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    q: Contacts,
) -> Result<Value> {
    let s = reach(db, exec, actor).await?;
    let entries = serde_json::to_string(&s.entries)?;
    let cursor = match q.cursor.as_deref() {
        Some(value) => match value.split_once(':') {
            Some((kind @ ("person" | "group"), id)) if uuid(id) => Some((kind, id)),
            _ => return Err("invalid contact cursor".into()),
        },
        None => None,
    };
    bounds(q.limit, None, q.source.as_ref())?;
    let mut combined = Vec::new();
    let mut more = false;
    if let Some(target) = &q.target {
        combined.extend(targeted(db, &entries, s.whole, target, &q).await?);
    } else {
        for (kind, label) in [("person", "person"), ("space", "group")] {
            if (q.kind != "any" && q.kind != kind)
                || (kind == "person" && matches!(cursor, Some(("group", _))))
            {
                continue;
            }
            let query = Contacts {
                kind: kind.into(),
                cursor: cursor
                    .filter(|(start, _)| *start == label)
                    .map(|(_, id)| id.to_owned()),
                ..q.clone()
            };
            let (rows, rest) = contacts(db, &entries, query).await?;
            combined.extend(rows);
            if rest || combined.len() > q.limit as usize {
                more = true;
                break;
            }
        }
        combined.truncate(q.limit as usize);
    }
    let next = combined.last().filter(|_| more).map(|item| {
        format!(
            "{}:{}",
            item["type"].as_str().unwrap_or_default(),
            item["id"].as_str().unwrap_or_default()
        )
    });
    let empty = combined.is_empty();
    let mut page = json!({"items":combined,"has_more":more,"next_cursor":next});
    if empty {
        page["note"] = json!(
            "没有匹配。name 只匹配显示名、别名和群名，平台账号或群号用 account 精确查。也可去掉 platform、type 后再查。"
        );
    }
    Ok(page)
}
/// The one person or group an internal ID points at, read as itself: an ended account, a stopped Bot
/// or a disabled person hides none of its original conversations (upstream `social/contacts.py`).
async fn targeted(
    db: &mut SqliteConnection,
    entries: &str,
    whole: bool,
    target: &Target,
    q: &Contacts,
) -> Result<Option<Value>> {
    let (key, value) = target.one()?;
    if !uuid(value) {
        return Err("invalid original ID".into());
    }
    let (kind, id): (String, String) = sqlx::query_as(
        "SELECT 'person',?2 WHERE ?1='person_id' UNION ALL SELECT 'space',?2 WHERE ?1='space_id'
         UNION ALL SELECT 'person',a.original_person FROM entries d JOIN assignments a ON a.id=d.actor_stage
           WHERE ?1='conversation_id' AND d.id=?2 AND d.scope='private' AND a.original_person IS NOT NULL
         UNION ALL SELECT 'space',s.id FROM entries d JOIN contact_spaces s ON (s.space_key=d.space OR s.id=lower(d.space))
           WHERE ?1='conversation_id' AND d.id=?2 AND d.scope='group'
         UNION ALL SELECT 'person',original_person FROM assignments WHERE ?1='binding_id' AND id=?2 AND original_person IS NOT NULL
         UNION ALL SELECT 'space',subject FROM contact_space_bindings WHERE ?1='binding_id' AND id=?2 LIMIT 1",
    )
    .bind(key)
    .bind(value.to_ascii_lowercase())
    .fetch_optional(&mut *db)
    .await?
    .ok_or("target_not_found")?;
    let known: Option<(String, String)> = sqlx::query_as(if kind == "person" {
        "SELECT p.id,p.name FROM persons old JOIN persons p ON p.id=coalesce(old.current_root,old.id) WHERE old.id=?"
    } else {
        "SELECT id,name FROM contact_spaces WHERE id=?"
    })
    .bind(&id)
    .fetch_optional(&mut *db)
    .await?;
    let (id, name) = known.map_or((id, None), |(id, name)| (id, Some(name)));
    if kind == "person"
        && sqlx::query_scalar::<_, bool>("SELECT EXISTS(SELECT 1 FROM forgotten_people f WHERE f.person=?1 OR f.person IN(SELECT id FROM persons WHERE current_root=?1))")
            .bind(&id)
            .fetch_one(&mut *db)
            .await?
    {
        return Err("target_not_found".into());
    }
    let item = subject(db, entries, &kind, &id, name, q.source.as_ref()).await?;
    if !whole && item["conversations"].as_array().is_none_or(Vec::is_empty) {
        return Err("history_scope_denied".into());
    }
    Ok((q.kind == "any" || q.kind == kind).then_some(item))
}
/// A person or a group as find_contacts lists it: where it can be reached now, and every original
/// conversation with it that the reader reaches.
async fn subject(
    db: &mut SqliteConnection,
    entries: &str,
    kind: &str,
    id: &str,
    name: Option<String>,
    source: Option<&Source>,
) -> Result<Value> {
    let person = kind == "person";
    let platform = source.and_then(|s| s.platform.as_deref());
    let bindings: Vec<(String, String)> = sqlx::query_as(if person {
        "SELECT b.id,a.platform FROM assignments b JOIN persons p ON p.id=b.original_person JOIN accounts a ON a.id=b.account_id WHERE coalesce(p.current_root,p.id)=?1 AND b.status='active' AND (?2 IS NULL OR a.platform=?2) ORDER BY b.id"
    } else {
        "SELECT b.id,b.platform FROM contact_space_bindings b JOIN observed_space_bindings o ON o.subject=b.subject AND o.platform=b.platform AND o.namespace=b.namespace AND o.native=b.native WHERE b.subject=?1 AND (?2 IS NULL OR b.platform=?2) ORDER BY b.id"
    })
    .bind(id)
    .bind(platform)
    .fetch_all(&mut *db)
    .await?;
    let query = Conversations {
        target: Some(Target {
            person_id: person.then(|| id.to_owned()),
            space_id: (!person).then(|| id.to_owned()),
            ..Default::default()
        }),
        source: source.cloned(),
        limit: i64::MAX - 1,
        ..Default::default()
    };
    let (visible, _) = conversations(db, entries, query).await?;
    let bindings: Vec<_> = bindings
        .into_iter()
        .map(|(id, platform)| json!({"binding_id":id,"platform":platform}))
        .collect();
    let mut item = json!({
        "type": if person { "person" } else { "group" }, "id": id, "name": name, "entries": bindings,
        "conversations": visible.iter().map(Conversation::value).collect::<Vec<_>>()
    });
    if name.is_none()
        && let Some(item) = item.as_object_mut()
    {
        item.remove("name");
    }
    Ok(item)
}
async fn contacts(
    db: &mut SqliteConnection,
    entries: &str,
    mut q: Contacts,
) -> Result<(Vec<Value>, bool)> {
    bounds(q.limit, q.cursor.as_deref(), q.source.as_ref())?;
    q.cursor = q.cursor.map(|id| id.to_ascii_lowercase());
    let platform = q.source.as_ref().and_then(|s| s.platform.as_deref());
    let scope = q.source.as_ref().and_then(|s| s.scope.as_deref());
    // A person's number has one spelling here; a group's binding keeps the one it was observed with.
    let account = q.account.as_deref().map(|account| {
        if q.kind == "person" && platform.is_none_or(|platform| platform == "qq") {
            crate::identity::native("qq", account)
        } else {
            account
        }
    });
    let sql = if q.kind == "person" {
        "SELECT p.id,p.name FROM persons p WHERE p.enabled AND p.current_root IS NULL AND (?3 IS NULL OR p.id>?3) AND (?4 IS NULL OR ?4='private') AND (?7 IS NOT NULL OR EXISTS(SELECT 1 FROM events e JOIN persons author ON author.id=e.raw_actor WHERE coalesce(author.current_root,author.id)=p.id AND author.enabled AND e.entry_id IN(SELECT value FROM json_each(?1)) AND json_extract(e.envelope,'$.kind')='message' AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id))) AND (instr(lower(p.name),lower(?2))>0 OR EXISTS(SELECT 1 FROM person_names n JOIN persons former ON former.id=n.person WHERE coalesce(former.current_root,former.id)=p.id AND instr(lower(n.name),lower(?2))>0) OR EXISTS(SELECT 1 FROM events e JOIN persons old ON old.id=e.raw_actor WHERE coalesce(old.current_root,old.id)=p.id AND e.entry_id IN(SELECT value FROM json_each(?1)) AND (instr(lower(coalesce(json_extract(e.envelope,'$.sender.nickname'),'')),lower(?2))>0 OR instr(lower(coalesce(json_extract(e.envelope,'$.sender.card'),'')),lower(?2))>0) AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id))) AND ((?5 IS NULL AND ?7 IS NULL) OR EXISTS(
            SELECT 1 FROM assignments b JOIN persons old ON old.id=b.original_person
            JOIN accounts a ON a.id=b.account_id
            WHERE coalesce(old.current_root,old.id)=p.id AND old.enabled AND b.status='active'
              AND (?5 IS NULL OR a.platform=?5) AND (?7 IS NULL OR a.native=?7)
        )) ORDER BY p.id LIMIT ?6"
    } else {
        "SELECT s.id,s.name FROM contact_spaces s WHERE EXISTS(SELECT 1 FROM entries d WHERE (d.space=s.space_key OR lower(d.space)=s.id) AND d.closed_at IS NULL AND d.id IN(SELECT value FROM json_each(?1))) AND instr(lower(s.name),lower(?2))>0 AND (?3 IS NULL OR s.id>?3) AND (?4 IS NULL OR ?4='group') AND ((?5 IS NULL AND ?7 IS NULL) OR EXISTS(
            SELECT 1 FROM contact_space_bindings b JOIN observed_space_bindings o
              ON o.subject=b.subject AND o.platform=b.platform AND o.namespace=b.namespace AND o.native=b.native
            WHERE b.subject=s.id AND (?5 IS NULL OR b.platform=?5) AND (?7 IS NULL OR b.native=?7)
        )) ORDER BY s.id LIMIT ?6"
    };
    let rows = sqlx::query(sql)
        .bind(entries)
        .bind(&q.display_name)
        .bind(&q.cursor)
        .bind(scope)
        .bind(platform)
        .bind(q.limit + 1)
        .bind(account)
        .fetch_all(&mut *db)
        .await?;
    let more = rows.len() > q.limit as usize;
    let mut items = Vec::new();
    for r in rows.into_iter().take(q.limit as usize) {
        // An exact account identifies the current owner even before their first message.
        let (id, name): (String, String) = (r.get("id"), r.get("name"));
        items.push(subject(db, entries, &q.kind, &id, Some(name), q.source.as_ref()).await?);
    }
    Ok((items, more))
}
/// The conversations in `entries` that match, one page of them, and whether more follow.
pub(crate) async fn conversations(
    db: &mut SqliteConnection,
    entries: &str,
    mut q: Conversations,
) -> Result<(Vec<Conversation>, bool)> {
    bounds(q.limit, q.cursor.as_deref(), q.source.as_ref())?;
    q.cursor = q.cursor.map(|id| id.to_ascii_lowercase());
    let mut filter = ("all".to_string(), None);
    if let Some(t) = &q.target {
        let (key, value) = t.one()?;
        if !uuid(value) {
            return Err("invalid original ID".into());
        }
        filter = (key.to_string(), Some(value.to_ascii_lowercase()));
    }
    let sql = "SELECT d.*,coalesce(p.current_root,p.id) AS person,s.id AS space_id,coalesce(a.platform,cs.platform) AS platform,b.status AS binding_status,y.status AS presence_status,cs.id AS space_binding,CASE d.scope WHEN 'group' THEN coalesce(s.name,'') ELSE coalesce(nullif(b.display_name,''),p.name,'') END AS shown_name FROM entries d LEFT JOIN assignments b ON b.id=d.actor_stage LEFT JOIN persons p ON p.id=b.original_person LEFT JOIN accounts a ON a.id=b.account_id LEFT JOIN assignments y ON y.id=d.bot_stage LEFT JOIN contact_spaces s ON (s.space_key=d.space OR s.id=lower(d.space)) LEFT JOIN contact_space_bindings cs ON cs.subject=s.id AND d.space=s.space_key WHERE d.id IN(SELECT value FROM json_each(?1)) AND (?2 IS NULL OR d.id>?2) AND instr(lower(CASE d.scope WHEN 'group' THEN coalesce(s.name,'') ELSE coalesce(nullif(b.display_name,''),p.name,'') END),lower(?3))>0 AND (?4 IS NULL OR coalesce(a.platform,cs.platform)=?4) AND (?5 IS NULL OR d.scope=?5) AND (?6='all' OR (?6='conversation_id' AND d.id=?7) OR (?6='person_id' AND coalesce(p.current_root,p.id)=(SELECT coalesce(current_root,id) FROM persons WHERE id=?7)) OR (?6='space_id' AND s.id=?7) OR (?6='binding_id' AND ?7 IN(b.id,cs.id)) OR (?6='operation_id' AND EXISTS(SELECT 1 FROM social_outbound o WHERE o.entry=d.id AND o.child=?7 AND NOT o.recalled AND o.body!='{}'))) ORDER BY d.id LIMIT ?8";
    let rows = sqlx::query(sql)
        .bind(entries)
        .bind(&q.cursor)
        .bind(q.display_name)
        .bind(q.source.as_ref().and_then(|s| s.platform.as_deref()))
        .bind(q.source.as_ref().and_then(|s| s.scope.as_deref()))
        .bind(filter.0)
        .bind(filter.1)
        .bind(q.limit + 1)
        .fetch_all(db)
        .await?;
    let more = rows.len() > q.limit as usize;
    let items = rows
        .into_iter()
        .take(q.limit as usize)
        .map(|r| {
            let scope: String = r.get("scope");
            let private = scope == "private";
            Conversation {
                id: r.get("id"),
                person: r.get("person"),
                space: r.get("space_id"),
                binding: if private {
                    r.get("actor_stage")
                } else {
                    r.get("space_binding")
                },
                thread: r.get("topic"),
                platform: r.get("platform"),
                display_name: r.get("shown_name"),
                binding_status: r.get("binding_status"),
                presence_status: r.get("presence_status"),
                scope,
            }
        })
        .collect();
    Ok((items, more))
}

pub(crate) async fn bind_sources(
    db: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    value: &Value,
) -> Result<()> {
    let original = reach(db, exec, actor).await?;
    let named = |kind: &str| {
        let ids: Vec<_> = value["items"]
            .as_array()
            .into_iter()
            .flatten()
            .filter(|item| item["type"] == kind)
            .map(|item| item["id"].clone())
            .collect();
        json!(ids).to_string()
    };
    sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event)
      SELECT ?1,max(e.id) FROM events e LEFT JOIN persons p ON p.id=e.raw_actor JOIN entries d ON d.id=e.entry_id LEFT JOIN contact_spaces s ON (s.space_key=d.space OR s.id=lower(d.space))
      WHERE e.entry_id IN(SELECT value FROM json_each(?2)) AND json_extract(e.envelope,'$.kind')='message'
      AND (coalesce(p.current_root,p.id) IN(SELECT value FROM json_each(?3)) OR s.id IN(SELECT value FROM json_each(?4)))
      AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)
      GROUP BY coalesce(p.current_root,p.id),e.entry_id")
      .bind(exec).bind(serde_json::to_string(&original.entries)?).bind(named("person")).bind(named("group")).execute(db).await?;
    Ok(())
}
