//! Resolve a canonical target before a QQ part acquires dispatch rights.
use super::{
    content::{Canonical, Stored, stored_target},
    send::{self, Route},
};
use crate::{Result, history::query, tools::contract::Target};
use sqlx::SqliteConnection;

#[derive(Debug)]
pub(crate) struct Refused(pub &'static str);
impl std::fmt::Display for Refused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}
impl std::error::Error for Refused {}
impl Refused {
    /// What the model is told of it, in upstream's words (`social/agent_adapter.py`).
    pub(crate) fn told(&self) -> &'static str {
        match self.0 {
            "target_not_found" => "target 指向的会话、入口或主体不存在；先用 find_contacts 查找",
            "contact_not_allowed" => "该人物没有可联系的已知会话，未执行",
            "space_not_allowed" => "该群不可用，未执行",
            "group_unavailable" => "当前没有可访问该群的连接，未执行",
            "route_paused" => {
                "默认主动发送路由未配置或已暂停，本次未发送；不代表所有入口不可用，明确其他入口可用 find_contacts 查询后指定"
            }
            "binding_unavailable" => "指定入口无效或不属于目标，未执行",
            "reply_event_unavailable" => "reply_to 必须是目标会话中的消息事件 ID",
            _ => "无法送达这个目标，未发送。",
        }
    }
}

impl Canonical {
    pub(crate) fn validate(&self) -> Result<()> {
        if !matches!(self.kind.as_str(), "person" | "space")
            || !std::iter::once(&self.target_id)
                .chain(self.conversation_id.iter())
                .chain(self.binding_id.iter())
                .all(|v| query::contacts::uuid(v))
        {
            return Err(Refused("invalid canonical send target").into());
        }
        Ok(())
    }

    /// Resolve both the requested subject and the entry through the current identity graph.
    /// A conversation selector takes precedence over the optional binding, as in V4.
    /// The subject a one-key target names; a conversation or binding also pins that route.
    pub(crate) async fn resolve(db: &mut SqliteConnection, target: Target) -> Result<Self> {
        let pinned = |kind: &str, id: String| Canonical {
            kind: kind.into(),
            target_id: id,
            conversation_id: None,
            binding_id: None,
        };
        Ok(match target {
            Target::Person(id) => pinned("person", id),
            Target::Space(id) => pinned("space", id),
            Target::Conversation(id) => {
                let row: Option<(String, Option<String>)> = sqlx::query_as(
                    "SELECT d.scope,CASE d.scope WHEN 'private' THEN a.original_person ELSE s.id END FROM entries d
                     LEFT JOIN assignments a ON a.id=d.actor_stage LEFT JOIN contact_spaces s ON s.space_key=d.space OR s.id=lower(d.space)
                     WHERE d.id=lower(?) LIMIT 1",
                )
                .bind(&id)
                .fetch_optional(&mut *db)
                .await?;
                let Some((scope, Some(subject))) = row else {
                    return Err(Refused("target_not_found").into());
                };
                let mut c = pinned(if scope == "group" { "space" } else { "person" }, subject);
                c.conversation_id = Some(id);
                c
            }
            Target::Binding(id) => {
                // Only a person has bindings to send by (upstream `send_target`).
                let person: Option<String> = sqlx::query_scalar(
                    "SELECT original_person FROM assignments WHERE id=lower(?) AND kind='person'",
                )
                .bind(&id)
                .fetch_optional(&mut *db)
                .await?;
                let mut c = pinned("person", person.ok_or(Refused("binding_unavailable"))?);
                c.binding_id = Some(id);
                c
            }
            Target::Operation(_) | Target::Myself => {
                return Err(Refused("invalid canonical send target").into());
            }
        })
    }

    pub(crate) async fn matches(&self, db: &mut SqliteConnection, entry: &str) -> Result<bool> {
        self.validate()?;
        if self
            .conversation_id
            .as_ref()
            .is_some_and(|v| !v.eq_ignore_ascii_case(entry))
        {
            return Ok(false);
        }
        let binding = self
            .binding_id
            .as_ref()
            .filter(|_| self.conversation_id.is_none())
            .map(|b| b.to_ascii_lowercase());
        let sql = if self.kind == "person" {
            "SELECT EXISTS(SELECT 1 FROM entries e JOIN assignments a ON a.id=e.actor_stage AND a.kind='person' AND a.status='active'
              JOIN persons p ON p.id=a.original_person JOIN persons root ON root.id=coalesce(p.current_root,p.id) AND root.enabled
              JOIN persons target ON target.id=lower(?2) AND coalesce(target.current_root,target.id)=root.id
              WHERE e.id=?1 AND e.scope='private' AND e.closed_at IS NULL AND (?3 IS NULL OR a.id=?3))"
        } else {
            "SELECT EXISTS(SELECT 1 FROM entries e JOIN contact_spaces s ON s.space_key=e.space OR s.id=lower(e.space)
             JOIN contact_space_bindings b ON b.subject=s.id JOIN observed_space_bindings o USING(subject,platform,namespace,native)
             WHERE e.id=?1 AND e.scope='group' AND e.closed_at IS NULL AND s.id=lower(?2)
             AND json_valid(e.space) AND json_extract(e.space,'$[0]')=b.platform AND json_extract(e.space,'$[1]')=b.namespace AND json_extract(e.space,'$[2]')=b.native
             AND (?3 IS NULL OR b.id=?3))"
        };
        Ok(sqlx::query_scalar(sql)
            .bind(entry)
            .bind(&self.target_id)
            .bind(binding)
            .fetch_one(db)
            .await?)
    }
}

pub(crate) async fn select(
    db: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    op: &str,
) -> Result<(Route, Option<i64>)> {
    if let Some(dest) = crate::host::personal::delivery::route(db, exec, op).await? {
        crate::runtime::effects::authorize(db, exec, actor, true).await?;
        if dest.platform != "qq" {
            return Err(Refused("work_destination_unavailable").into());
        }
        let known = dest.known;
        return Ok((
            Route {
                entry: dest.entry,
                stage: dest.stage,
                target: dest.native.parse()?,
                group: dest.binding.is_none(),
                private_stage: dest.binding,
                window: dest.generation,
                revision: dest.revision,
            },
            known,
        ));
    }
    let home = send::route(db, exec, actor).await?;
    let raw:Option<String>=sqlx::query_scalar("SELECT json_extract(payload,'$.target') FROM operations WHERE namespace=? AND operation_id=? AND action='external' AND target='send'").bind(exec).bind(op).fetch_one(&mut *db).await?;
    let Some(raw) = raw else {
        return Ok((home, None));
    };
    let raw: serde_json::Value = serde_json::from_str(&raw)?;
    let target = match stored_target(Some(&raw))? {
        None => return Ok((home, None)),
        Some(Stored::Target(target)) => Canonical::resolve(db, target).await?,
        Some(Stored::Canonical(target)) => target,
        // A v63 legacy target only ever named the current conversation.
        Some(Stored::Legacy { kind, id }) => {
            let current = match kind.as_str() {
                "space" => home.group && id == home.entry,
                "person" if !home.group => {
                    Canonical {
                        kind,
                        target_id: id,
                        conversation_id: Some(home.entry.clone()),
                        binding_id: None,
                    }
                    .matches(db, &home.entry)
                    .await?
                }
                _ => false,
            };
            if current {
                return Ok((home, None));
            }
            return Err("target differs from original conversation".into());
        }
    };
    if target.matches(db, &home.entry).await? {
        return Ok((home, None));
    }
    // `delivery::route` has settled every other conversation a turn may write to.
    Err(Refused("target_entry_mismatch").into())
}
