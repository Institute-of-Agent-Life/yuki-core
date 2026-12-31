//! Which stored messages a forget may have to clean. One pass answers for every forget still due, so a store
//! with many of them is not read once for each.
use crate::Result;
use sqlx::SqliteConnection;
use std::collections::BTreeMap;

/// The rows one forget has to look at. Whether a mention was the person's is decided on the row itself.
#[derive(Default)]
pub(in crate::privacy) struct Due {
    pub(super) events: Vec<i64>,
    /// Yuki's own messages, by `social_outbound`.
    pub(super) sent: Vec<i64>,
    /// Planned parts of a message, by `social_parts`.
    pub(super) parts: Vec<i64>,
}

const PEOPLE: &str = "WITH person(watermark,id) AS MATERIALIZED (
   SELECT f.watermark,m.value FROM person_forgets f JOIN json_each(f.members) m
   WHERE f.watermark IN(SELECT value FROM json_each(?1))
 ), held(watermark,account,native) AS MATERIALIZED (
   SELECT DISTINCT p.watermark,a.id,a.native FROM person p JOIN assignments s ON s.original_person=p.id
   JOIN accounts a ON a.id=s.account_id
 )";
/// A mention that names one of them, or one nobody could attribute that stands on an account they held; and a quote of
/// words they wrote in a message that is not stored; and their ID, wherever it stands.
const EVENTS: &str = ", mention(event,original,account,native) AS MATERIALIZED (
   SELECT e.id,json_extract(m.value,'$.original'),json_extract(m.value,'$.account'),json_extract(m.value,'$.native')
   FROM events e JOIN json_each(e.mentions) m WHERE e.mentions<>'[]'
   AND (json_extract(m.value,'$.original') IS NOT NULL OR json_extract(m.value,'$.assignment') IS NULL)
 ), quote(event,native) AS MATERIALIZED (
   SELECT e.id,json_extract(part.value,'$.snapshot.author') FROM events e JOIN json_each(e.envelope,'$.segments') part
   WHERE instr(e.envelope,'snapshot')>0 AND json_extract(part.value,'$.type')='reply'
 ), named(watermark,event) AS (
   SELECT p.watermark,n.event FROM mention n JOIN person p ON p.id=n.original
   UNION SELECT h.watermark,n.event FROM mention n JOIN held h ON h.account=n.account WHERE n.original IS NULL
   UNION SELECT h.watermark,n.event FROM mention n JOIN held h ON h.native=n.native WHERE n.original IS NULL
   UNION SELECT h.watermark,q.event FROM quote q JOIN held h ON h.native=q.native
   UNION SELECT p.watermark,e.id FROM person p JOIN events e ON instr(e.envelope,p.id)>0
    AND json_extract(e.envelope,'$.kind') IN('message','edit','echo')
 )";

/// The numbers an OneBot message mentions, as text.
fn at(column: &str, table: &str) -> String {
    format!(
        "SELECT t.rowid AS id,CASE WHEN part.type='object' AND json_extract(part.value,'$.type')='at'
           THEN CAST(json_extract(part.value,'$.data.qq') AS TEXT) END AS native
         FROM {table} t JOIN json_each(t.{column},'$.message') part"
    )
}

pub(in crate::privacy) async fn due(
    db: &mut SqliteConnection,
    watermarks: &[i64],
) -> Result<BTreeMap<i64, Due>> {
    let mut found: BTreeMap<i64, Due> = watermarks.iter().map(|w| (*w, Due::default())).collect();
    if found.is_empty() {
        return Ok(found);
    }
    let list = serde_json::to_string(watermarks)?;
    let events = format!("{PEOPLE}{EVENTS} SELECT watermark,event FROM named ORDER BY 1,2");
    // A message taken over from Python Yuki keeps no mention in what was sent, only in its event.
    let sent = format!(
        "{PEOPLE}{EVENTS}, said AS MATERIALIZED ({})
         SELECT h.watermark,s.id FROM said s JOIN held h ON h.native=s.native
         UNION SELECT n.watermark,o.id FROM social_outbound o JOIN named n ON n.event=o.echo_event
         UNION SELECT p.watermark,o.id FROM person p JOIN social_outbound o ON instr(o.body,p.id)>0 ORDER BY 1,2",
        at("body", "social_outbound")
    );
    let parts = format!(
        "{PEOPLE}, said AS MATERIALIZED ({})
         SELECT h.watermark,s.id FROM said s JOIN held h ON h.native=s.native
         UNION SELECT p.watermark,t.rowid FROM person p JOIN social_parts t ON instr(t.params,p.id)>0 ORDER BY 1,2",
        at("params", "social_parts")
    );
    for (watermark, event) in rows(db, &events, &list).await? {
        found.entry(watermark).or_default().events.push(event);
    }
    for (watermark, outbound) in rows(db, &sent, &list).await? {
        found.entry(watermark).or_default().sent.push(outbound);
    }
    for (watermark, part) in rows(db, &parts, &list).await? {
        found.entry(watermark).or_default().parts.push(part);
    }
    Ok(found)
}

async fn rows(db: &mut SqliteConnection, query: &str, list: &str) -> Result<Vec<(i64, i64)>> {
    Ok(sqlx::query_as(query).bind(list).fetch_all(db).await?)
}
