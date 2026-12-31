use super::{Change, Ended, retry, scope};
use crate::{
    Result,
    gateway::qq,
    host::{Hub, personal},
    store::Store,
};
use sqlx::{Row, SqliteConnection};
use std::{collections::HashMap, sync::Arc, time::Duration};
use tokio::{sync::watch, time::Instant};

/// A schedule a notice's turn made is no longer the notice's: it keeps neither its grant nor its window
/// (upstream `recover_automation_source`).
pub(crate) async fn authorize(db: &mut SqliteConnection, execution: &str) -> Result<()> {
    let rows = sqlx::query(
        "WITH RECURSIVE family(id) AS(SELECT ? UNION SELECT o.parent FROM family f
         JOIN executions x ON x.id=f.id JOIN main_origins o ON o.ref=x.origin WHERE o.parent IS NOT NULL AND o.kind!='schedule')
         SELECT p.*,x.id AS family_execution FROM family f JOIN executions x ON x.id=f.id
         JOIN notification_publications p ON p.origin=x.origin",
    ).bind(execution).fetch_all(&mut *db).await?;
    for row in rows {
        let (_, policy) = scope::policy(db, row.get("plugin")).await?;
        let target = scope::entry(db, &policy, row.get("entry")).await?;
        if target.receiver != row.get::<String, _>("receiver")
            || target.window != row.get::<i64, _>("window")
            || row.get::<&str, _>("state") != "published"
            || (!policy.agent
                && row.get::<Option<&str>, _>("agent_execution")
                    == Some(row.get("family_execution")))
        {
            return Err("original notification grant or publication unavailable".into());
        }
        let revoked: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM notification_sources s JOIN events e ON e.id=s.source
             LEFT JOIN persons p ON p.id=e.raw_actor LEFT JOIN persons r ON r.id=coalesce(p.current_root,p.id)
             WHERE s.publication=? AND ((e.raw_actor IS NOT NULL AND (NOT r.enabled OR (NOT p.enabled AND p.current_root IS NULL)))
               OR EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)))",
        ).bind(row.get::<&str, _>("id")).fetch_one(&mut *db).await?;
        if revoked {
            return Err(Ended("canonical_owner_disabled").into());
        }
    }
    Ok(())
}

pub(crate) async fn binding(
    db: &mut SqliteConnection,
    execution: &str,
) -> Result<Option<(String, String, String)>> {
    let found = sqlx::query_as(
        "WITH RECURSIVE family(id) AS(SELECT ? UNION SELECT o.parent FROM family f
         JOIN executions x ON x.id=f.id JOIN main_origins o ON o.ref=x.origin WHERE o.parent IS NOT NULL AND o.kind!='schedule')
         SELECT p.origin,p.entry,p.receiver FROM family f JOIN executions x ON x.id=f.id
         JOIN notification_publications p ON p.origin=x.origin LIMIT 1",
    ).bind(execution).fetch_optional(&mut *db).await?;
    if found.is_some() {
        authorize(db, execution).await?;
    }
    Ok(found)
}

pub(crate) async fn qq_route(
    db: &mut SqliteConnection,
    execution: &str,
) -> Result<Option<crate::social::send::Route>> {
    let Some((_, entry, receiver)) = binding(db, execution).await? else {
        return Ok(None);
    };
    let row = sqlx::query(
        "SELECT e.scope,e.space,e.actor_stage,a.original_person,h.native,b.platform,b.namespace,
                coalesce((SELECT generation FROM main_windows WHERE conversation=e.id),1) AS window
         FROM entries e JOIN assignments bot ON bot.id=? JOIN accounts b ON b.id=bot.account_id
         LEFT JOIN assignments a ON a.id=e.actor_stage LEFT JOIN accounts h ON h.id=a.account_id
         WHERE e.id=?",
    )
    .bind(&receiver)
    .bind(&entry)
    .fetch_one(&mut *db)
    .await?;
    if row.get::<&str, _>("platform") != "qq" {
        return Ok(None);
    }
    let group = row.get::<&str, _>("scope") == "group";
    let (target, revision) = if group {
        let group = crate::ingress::group_recovery::Group::parse(
            row.get("space"),
            row.get("platform"),
            row.get("namespace"),
        )?
        .ok_or("notification group receiver unavailable")?;
        let route = super::super::participation::qq_route(db, &group.namespace, &group.native)
            .await?
            .ok_or("notification group receiver unavailable")?;
        (group.id()?, Some(route.1))
    } else {
        (row.get::<&str, _>("native").parse()?, None)
    };
    Ok(Some(crate::social::send::Route {
        entry,
        stage: receiver,
        target,
        private_stage: row.get("actor_stage"),
        group,
        window: row.get("window"),
        revision,
    }))
}

pub(crate) async fn serve(
    hub: Arc<Hub>,
    store: Store,
    qq: qq::Hub,
    mut end: watch::Receiver<bool>,
) {
    let mut interval = tokio::time::interval(Duration::from_millis(250));
    // Those whose receiver is away, and when to look again: that is no attempt, and nothing is written of it.
    let mut waiting: HashMap<(String, i64), Instant> = HashMap::new();
    loop {
        tokio::select! { _=end.changed()=>break, _=interval.tick()=>{} }
        waiting.retain(|_, until| *until > Instant::now());
        // However many wait for one receiver, those behind them are reached.
        let mut after = (0_i64, -1_i64);
        loop {
            let rows = sqlx::query(
            "SELECT d.publication,d.ordinal,d.execution,d.operation,p.origin,p.event,o.payload
             FROM notification_deliveries d JOIN notification_publications p ON p.id=d.publication
             JOIN notification_outbox_control c ON c.publication=d.publication AND c.ordinal=d.ordinal
             JOIN operations o ON o.namespace=d.execution AND o.operation_id=d.operation
             WHERE d.state='pending' AND p.state='published' AND (p.event,d.ordinal)>(?,?)
             AND c.next_attempt<=CAST(unixepoch('subsec')*1000 AS INTEGER)
             ORDER BY p.event,d.ordinal LIMIT 32",
        ).bind(after.0).bind(after.1).fetch_all(store.readers()).await;
            let Ok(rows) = rows else { break };
            let Some(last) = rows.last() else { break };
            after = (last.get("event"), last.get("ordinal"));
            for row in rows {
                let key = (
                    row.get::<String, _>("publication"),
                    row.get::<i64, _>("ordinal"),
                );
                if *end.borrow() {
                    return;
                }
                if waiting.contains_key(&key) {
                    continue;
                }
                // One before it may have settled it since the page was read: a closed group or a revoked target ends all.
                if !pending(&store, &key).await.unwrap_or(false) {
                    continue;
                }
                let exec: &str = row.get("execution");
                let operation: &str = row.get("operation");
                let actor: &str = row.get("origin");
                let result = match hub.deliver(&store, exec, actor, operation).await {
                    Ok(Some(receipt)) => Ok(receipt),
                    Ok(None) => {
                        async {
                            let to = personal::delivery::route(
                                &mut *store.readers().acquire().await?,
                                exec,
                                operation,
                            )
                            .await?;
                            if to.is_some_and(|to| matches!(to.platform.as_str(), "app" | "acp")) {
                                return told(&store, exec, actor, operation).await;
                            }
                            crate::social::reachable(&store, &qq, exec, operation, actor).await?;
                            crate::media::prepare_host_delivery(
                                &store,
                                exec,
                                actor,
                                operation,
                                row.get("payload"),
                            )
                            .await?;
                            crate::social::deliver(&store, &qq, exec, operation, actor).await
                        }
                        .await
                    }
                    Err(error) => Err(error),
                };
                if let Err(error) = &result {
                    let category = if error.is::<crate::ingress::group_recovery::Closed>() {
                        Some("group_closed")
                    } else if let Some(Ended(category)) = error.downcast_ref::<Ended>() {
                        Some(*category)
                    } else if error.is::<crate::social::Offline>() {
                        Some("bot_unavailable")
                    } else if error.is::<qq::NotEnqueued>()
                        || error.to_string() == "original gateway delivery unavailable"
                    {
                        Some("gateway_disconnected")
                    } else {
                        None
                    };
                    let away = matches!(category, Some("bot_unavailable" | "gateway_disconnected"));
                    if away
                        && begun(&store, exec, operation)
                            .await
                            .is_ok_and(|begun| !begun)
                    {
                        waiting.insert(key, Instant::now() + Duration::from_secs(1));
                        continue;
                    }
                    if let Some(category) = category {
                        let _ = super::super::write(
                            &store,
                            super::super::Change::Notification(Change::Refused {
                                publication: row.get("publication"),
                                ordinal: row.get("ordinal"),
                                category: category.into(),
                            }),
                        )
                        .await;
                    }
                }
                if let Ok(result) = result
                    && let Some(state @ ("confirmed" | "failed" | "unknown")) =
                        result["state"].as_str()
                {
                    let _ = super::super::write(
                        &store,
                        super::super::Change::Notification(Change::Delivered {
                            publication: row.get("publication"),
                            ordinal: row.get("ordinal"),
                            state: state.into(),
                        }),
                    )
                    .await;
                }
            }
        }
    }
}

async fn pending(store: &Store, (publication, ordinal): &(String, i64)) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM notification_deliveries WHERE publication=? AND ordinal=? AND state='pending')",
    )
    .bind(publication)
    .bind(ordinal)
    .fetch_one(store.readers())
    .await?)
}

async fn begun(store: &Store, execution: &str, operation: &str) -> Result<bool> {
    let mut reader = store.readers().acquire().await?;
    Ok(!retry::untouched(&mut reader, execution, operation).await?)
}

/// An App or ACP conversation is told by Yuki herself, at once: what she says there and that it was said are one
/// commit, so a stop on either side of it leaves nothing to guess.
async fn told(
    store: &Store,
    exec: &str,
    actor: &str,
    operation: &str,
) -> Result<serde_json::Value> {
    #[cfg(test)]
    crate::store::tests::commit_barrier("notification-before-local").await;
    let receipt = personal::write(
        store,
        personal::Request::PublishWork(exec.into(), actor.into(), operation.into()),
    )
    .await?;
    #[cfg(test)]
    crate::store::tests::commit_barrier("notification-told-before-recorded").await;
    Ok(receipt)
}
