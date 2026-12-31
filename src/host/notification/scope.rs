use super::{Ended, Policy};
use crate::Result;
use serde_json::Value;
use sqlx::{Row, SqliteConnection};

pub(super) struct Target {
    pub entry: String,
    pub receiver: String,
    pub person: Option<String>,
    pub space: Option<String>,
    pub window: i64,
}

pub(super) async fn policy(db: &mut SqliteConnection, plugin: &str) -> Result<(String, Policy)> {
    let (revision, body): (String, String) = sqlx::query_as(
        "SELECT p.revision,p.body FROM host_notification_policies p
         JOIN host_installations i ON i.plugin=p.plugin AND i.revision=p.revision
         JOIN notification_publishers publisher ON publisher.plugin=i.plugin
         JOIN accounts account ON account.id=publisher.account AND account.namespace=i.namespace
         WHERE p.plugin=? AND i.enabled
         AND EXISTS(SELECT 1 FROM json_each(i.grants) WHERE value='notification.publish')
         AND EXISTS(SELECT 1 FROM json_each(i.grants) WHERE value='forget.owner')",
    )
    .bind(plugin)
    .fetch_one(&mut *db)
    .await?;
    let mut policy: Policy = serde_json::from_str(&body)?;
    policy.targets = sqlx::query_as::<_, (String, String)>(
        "SELECT entry,receiver FROM notification_target_scope WHERE plugin=?",
    )
    .bind(plugin)
    .fetch_all(db)
    .await?
    .into_iter()
    .collect();
    Ok((revision, policy))
}

pub(super) async fn entry(db: &mut SqliteConnection, policy: &Policy, id: &str) -> Result<Target> {
    let receiver = policy
        .targets
        .get(id)
        .ok_or(Ended("target_grant_revoked"))?;
    let row = sqlx::query(
        "SELECT e.scope,e.space,e.bot_stage,a.original_person,a.status,
                e.closed_at IS NOT NULL AS over,r.enabled AS root_enabled,
                b.platform,b.namespace
         FROM entries e JOIN assignments bot ON bot.id=? AND bot.kind='self' AND bot.status='active'
         JOIN accounts b ON b.id=bot.account_id
         LEFT JOIN assignments a ON a.id=e.actor_stage
         LEFT JOIN persons p ON p.id=a.original_person LEFT JOIN persons r ON r.id=coalesce(p.current_root,p.id)
         WHERE e.id=?",
    )
    .bind(receiver)
    .bind(id)
    .fetch_one(&mut *db)
    .await?;
    if row.get("over") {
        return Err(Ended("canonical_owner_mismatch").into());
    }
    let person: Option<String> = row.get("original_person");
    let space: Option<String> = row.get("space");
    if row.get::<&str, _>("scope") == "private" {
        if row.get::<Option<&str>, _>("bot_stage") != Some(receiver)
            || row.get::<Option<&str>, _>("status") != Some("active")
        {
            return Err(Ended("canonical_owner_mismatch").into());
        }
        // Whoever the person has become may be told; their earlier name's own pause is no matter.
        if row.get::<Option<bool>, _>("root_enabled") != Some(true) {
            return Err(Ended("canonical_owner_disabled").into());
        }
    } else {
        let space = space.as_deref().ok_or("original group required")?;
        let (platform, namespace): (String, String) = (row.get("platform"), row.get("namespace"));
        if platform != "qq"
            && crate::ingress::group_recovery::closed(db, Some(space), receiver).await?
        {
            return Err(crate::ingress::group_recovery::Closed.into());
        }
        // A QQ group however its entry spelled it, an older bare value included.
        let qq = if platform == "qq" {
            crate::ingress::group_recovery::Group::parse(space, &platform, &namespace)?
        } else {
            None
        };
        if let Some(group) = &qq {
            if group.namespace != namespace {
                return Err("notification receiver outside original group namespace".into());
            }
        } else {
            let address: (String, String, String) = serde_json::from_str(space)?;
            if address.0 != platform || address.1 != namespace {
                return Err("notification receiver outside original group namespace".into());
            }
        }
        if let Some(group) = qq {
            let route =
                super::super::participation::qq_route(db, &group.namespace, &group.native).await?;
            if route.as_ref().is_some_and(|(_, _, enabled)| !enabled) {
                return Err(crate::ingress::group_recovery::Closed.into());
            }
            if route.is_none_or(|(stage, _, _)| stage != *receiver) {
                return Err("original notification group route unavailable".into());
            }
        }
    }
    Ok(Target {
        entry: id.into(),
        receiver: receiver.clone(),
        person,
        space,
        window: sqlx::query_scalar(
            "SELECT coalesce((SELECT generation FROM main_windows WHERE conversation=?),1)",
        )
        .bind(id)
        .fetch_one(&mut *db)
        .await?,
    })
}

pub(super) async fn select(
    db: &mut SqliteConnection,
    policy: &Policy,
    request: &Value,
) -> Result<Target> {
    let kind = request["target_type"]
        .as_str()
        .ok_or("notification target kind required")?;
    let identity = request["target_id"]
        .as_str()
        .ok_or("notification target identity required")?;
    let selected = request["conversation_id"].as_str();
    let mut found = None;
    for id in policy.targets.keys() {
        if selected.is_some_and(|selected| selected != id) {
            continue;
        }
        let mut matches: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM entries e LEFT JOIN assignments a ON a.id=e.actor_stage
             LEFT JOIN persons owner ON owner.id=a.original_person
             LEFT JOIN persons requested ON requested.id=?3
             LEFT JOIN persons current ON current.id=coalesce(requested.current_root,requested.id)
             WHERE e.id=?1 AND ((?2='group' AND e.scope='group' AND e.space=?3)
                 OR (?2='private' AND e.scope='private' AND current.enabled
                     AND coalesce(owner.current_root,owner.id)=current.id)))",
        )
        .bind(id)
        .bind(kind)
        .bind(identity)
        .fetch_one(&mut *db)
        .await?;
        if !matches && kind == "group" {
            matches = same_group(db, id, identity, &policy.targets[id]).await?;
        }
        if matches {
            if found.is_some() {
                return Err(
                    "notification target requires an explicit original conversation".into(),
                );
            }
            found = Some(id.clone());
        }
    }
    entry(
        db,
        policy,
        &found.ok_or("notification target outside installed grant")?,
    )
    .await
}

/// Whether a group target names the QQ group of the entry `id`, however either spelled it.
async fn same_group(
    db: &mut SqliteConnection,
    id: &str,
    identity: &str,
    receiver: &str,
) -> Result<bool> {
    use crate::ingress::group_recovery::{Group, receiver as received};
    let space: Option<Option<String>> =
        sqlx::query_scalar("SELECT space FROM entries WHERE id=? AND scope='group'")
            .bind(id)
            .fetch_optional(&mut *db)
            .await?;
    let (Some(Some(space)), Some((platform, namespace))) = (space, received(db, receiver).await?)
    else {
        return Ok(false);
    };
    if platform != "qq" {
        return Ok(false);
    }
    let group = |space: &str| Group::parse(space, &platform, &namespace).ok().flatten();
    Ok(group(&space).is_some_and(|stored| group(identity) == Some(stored)))
}
