//! Who answers a group, and which Bot reaches a person first, once the Bot that did is gone: upstream's
//! `identity/routing.py`, the store's half. Nothing here overwrites a route that changed after it was read.
use super::group_recovery::{self, Route};
use crate::Result;
use serde_json::{Value, json};
use sqlx::SqliteConnection;

/// What the Bots online said about one group. `before` is the route they were asked under.
pub struct Takeover {
    pub namespace: String,
    pub group: String,
    pub before: Option<Route>,
    /// The one Bot in the group, or None when several are.
    pub winner: Option<String>,
}

/// Whether no Bot hears this group until an administrator enables it.
pub(crate) async fn paused(
    conn: &mut SqliteConnection,
    namespace: &str,
    group: &str,
) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM recovered_groups WHERE namespace=? AND native_group=? AND paused)",
    )
    .bind(namespace)
    .bind(group)
    .fetch_one(conn)
    .await?)
}

/// Whether this Bot is still the one that hears a group it heard a moment ago.
pub(crate) async fn hears(
    conn: &mut SqliteConnection,
    namespace: &str,
    group: &str,
    stage: &str,
) -> Result<bool> {
    // The Bot is its account: one registered anew has another assignment, and the route follows later.
    Ok(sqlx::query_scalar(
        "SELECT NOT EXISTS(SELECT 1 FROM recovered_groups r
           LEFT JOIN participation_qq_groups p ON p.namespace=r.namespace AND p.native_group=r.native_group
           LEFT JOIN assignments held ON held.id=coalesce(r.stage,p.stage)
           LEFT JOIN assignments own ON own.id=?3
          WHERE r.namespace=?1 AND r.native_group=?2 AND (r.paused OR held.account_id<>own.account_id))",
    )
    .bind(namespace)
    .bind(group)
    .bind(stage)
    .fetch_one(conn)
    .await?)
}

pub async fn group(conn: &mut SqliteConnection, t: &Takeover) -> Result<Value> {
    if group_recovery::route(conn, &t.namespace, &t.group).await? != t.before {
        return Ok(json!("conflict"));
    }
    if t.before.as_ref().is_some_and(|(_, _, enabled)| !enabled)
        || paused(conn, &t.namespace, &t.group).await?
    {
        return Ok(json!("paused"));
    }
    let Some(winner) = &t.winner else {
        sqlx::query(
            "INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision,paused,switched) VALUES(?,?,NULL,1,1,1,0)
             ON CONFLICT(namespace,native_group) DO UPDATE SET paused=1,revision=recovered_groups.revision+1",
        )
        .bind(&t.namespace)
        .bind(&t.group)
        .execute(conn)
        .await?;
        return Ok(json!("ambiguous"));
    };
    if !group_recovery::receives(conn, winner).await? {
        return Ok(json!("conflict"));
    }
    // The Bot the configuration names needs no pin.
    sqlx::query(
        "INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision,switched)
         SELECT ?1,?2,CASE WHEN EXISTS(SELECT 1 FROM participation_qq_groups WHERE namespace=?1 AND native_group=?2 AND stage=?3)
                THEN NULL ELSE ?3 END,1,1,0
         WHERE true ON CONFLICT(namespace,native_group) DO UPDATE SET stage=excluded.stage,revision=recovered_groups.revision+1",
    )
    .bind(&t.namespace)
    .bind(&t.group)
    .bind(winner)
    .execute(conn)
    .await?;
    Ok(json!("taken"))
}

/// A person, the private conversation their first contact goes to, and the revision of the contact it replaces.
pub type Contact = (String, String, Option<String>);

/// The people whose first contact goes to another of their private conversations: those who have exactly one account
/// and Bot online between them, and no contact yet or one that is offline. One who turned contact off is left alone.
/// `online` is a JSON list of the stages of the Bots that are.
pub(crate) async fn people(conn: &mut SqliteConnection, online: &str) -> Result<Vec<Contact>> {
    Ok(sqlx::query_as(
        "WITH pairs AS(SELECT root.id AS person,a.id AS actor,b.id AS bot FROM assignments a
            JOIN persons o ON o.id=a.original_person AND o.enabled
            JOIN persons root ON root.id=coalesce(o.current_root,o.id) AND root.enabled
            JOIN accounts h ON h.id=a.account_id AND h.platform='qq'
            JOIN assignments b ON b.kind='self' AND b.status='active' AND b.id IN(SELECT value FROM json_each(?1))
            JOIN accounts c ON c.id=b.account_id AND c.platform=h.platform AND c.namespace=h.namespace
           WHERE a.kind='person' AND a.status='active'),
         one AS(SELECT person,min(actor) AS actor,min(bot) AS bot FROM pairs GROUP BY person HAVING count(*)=1)
         SELECT one.person,min(e.id),r.revision FROM one
          JOIN entries e ON e.scope='private' AND e.closed_at IS NULL AND e.actor_stage=one.actor AND e.bot_stage=one.bot
          LEFT JOIN proactive_routes r ON r.person=one.person LEFT JOIN entries old ON old.id=r.entry
         WHERE r.person IS NULL OR (r.enabled AND (old.actor_stage<>one.actor OR old.bot_stage<>one.bot))
         GROUP BY one.person ORDER BY one.person",
    )
    .bind(online)
    .fetch_all(conn)
    .await?)
}

/// `asked` is what `people` found for the Bots that are online. Read again in the one writer's transaction: a contact
/// that changed meanwhile, whoever changed it, is kept.
pub async fn contact(
    conn: &mut SqliteConnection,
    online: &str,
    asked: &[Contact],
) -> Result<Value> {
    let mut moved = people(conn, online).await?;
    moved.retain(|contact| asked.contains(contact));
    for (person, entry, _) in &moved {
        let revision = crate::identity::new_id(conn).await?;
        sqlx::query(
            "INSERT INTO proactive_routes(person,entry,revision,enabled) VALUES(?,?,?,1)
             ON CONFLICT(person) DO UPDATE SET entry=excluded.entry,revision=excluded.revision",
        )
        .bind(person)
        .bind(entry)
        .bind(revision)
        .execute(&mut *conn)
        .await?;
    }
    Ok(json!(moved.len()))
}
