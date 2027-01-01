//! Whom a run acts for (upstream `runtime/work_source.py`): the author of the message behind it, or behind the run
//! that delegated it. A private turn nobody wrote, a plugin's notice, a wake or a schedule of Yuki's own, uses the
//! rights of the person whose chat it is, as they are now; what it makes stays Yuki's. A group turn of that kind acts
//! for nobody, and so does a notice the watchdog opened.
use crate::Result;
use sqlx::SqliteConnection;

pub(crate) struct Person {
    pub root: String,
    pub admin: bool,
}

pub(crate) async fn person(db: &mut SqliteConnection, execution: &str) -> Result<Option<Person>> {
    let found: Option<(String, bool)> = sqlx::query_as(
        "WITH RECURSIVE lineage(id,n) AS(SELECT ?1,0 UNION ALL SELECT o.parent,l.n+1 FROM lineage l
           JOIN executions x ON x.id=l.id JOIN main_origins o ON o.ref=x.origin WHERE o.parent IS NOT NULL)
         SELECT root.id,root.admin FROM executions x LEFT JOIN main_origins o ON o.ref=x.origin
         LEFT JOIN notification_publications notice ON notice.origin=x.origin
         LEFT JOIN entries chat ON chat.id=o.conversation AND chat.scope='private'
         LEFT JOIN assignments met ON met.id=chat.actor_stage AND met.status='active'
         JOIN persons p ON p.enabled AND p.id=CASE WHEN x.source IS NOT NULL THEN x.original_actor
           WHEN notice.id IS NOT NULL AND chat.id IS NOT NULL THEN notice.target_person
           WHEN o.kind IN('self','schedule') AND o.ref NOT LIKE 'proactive:%' THEN met.original_person END
         JOIN persons root ON root.id=coalesce(p.current_root,p.id) AND root.enabled
         WHERE x.id=(SELECT id FROM lineage ORDER BY n DESC LIMIT 1)",
    )
    .bind(execution)
    .fetch_optional(db)
    .await?;
    Ok(found.map(|(root, admin)| Person { root, admin }))
}

/// The person a private notice was published to and their chat, when the run is that notice's or was delegated from it.
pub(crate) async fn recipient(
    db: &mut SqliteConnection,
    execution: &str,
) -> Result<Option<(String, String)>> {
    Ok(sqlx::query_as(
        "WITH RECURSIVE lineage(id) AS(SELECT ?1 UNION SELECT o.parent FROM lineage l
           JOIN executions x ON x.id=l.id JOIN main_origins o ON o.ref=x.origin WHERE o.parent IS NOT NULL)
         SELECT notice.target_person,notice.entry FROM lineage l JOIN executions x ON x.id=l.id
         JOIN notification_publications notice ON notice.origin=x.origin
         JOIN entries chat ON chat.id=notice.entry AND chat.scope='private' WHERE notice.target_person IS NOT NULL LIMIT 1",
    )
    .bind(execution)
    .fetch_optional(db)
    .await?)
}
