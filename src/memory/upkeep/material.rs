//! What each item's one model call reads. Every row is chosen here from the item's own conversation or partition;
//! the plugin names items and never sees this text.
use super::{Place, audience::Audience, facts, sent};
use crate::{
    Result,
    memory::{layers, profiles, rank, scope},
};
use chrono::DateTime;
use serde_json::{Map, Value, json};
use sqlx::{Row, SqliteConnection};
use std::collections::{BTreeMap, HashMap};

pub(crate) struct Prepared {
    pub input: Value,
    /// What the aliases in the input stand for.
    pub aliases: Value,
    /// Facts the input was made from, by number.
    pub facts: Vec<i64>,
    /// Messages it rests on, those behind Yuki's own replies included.
    pub events: Vec<i64>,
    /// Those whose words it holds.
    pub said: Vec<i64>,
    /// Yuki's own replies whose words it holds, by their number.
    pub replies: Vec<i64>,
    /// The conversation the call is accounted to.
    pub entry: String,
}
pub(super) enum Outcome {
    Ready(Box<Prepared>),
    /// There is nothing to ask a model.
    Skip(&'static str),
}
use Outcome::{Ready, Skip};

pub(super) struct Message {
    pub event: i64,
    pub entry: String,
    pub space: Option<String>,
    /// Who said it, as written: a merge of two people moves nothing they said before.
    pub person: String,
    pub name: String,
    pub text: String,
    pub at: Option<i64>,
}

fn size(value: &Value) -> usize {
    value.to_string().chars().count()
}
pub(super) fn cut(text: &str, length: usize) -> String {
    text.chars().take(length).collect()
}
fn line(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}
fn local(at: Option<i64>, zone: &str) -> Result<Option<String>> {
    let zone: chrono_tz::Tz = zone.parse()?;
    Ok(at.and_then(DateTime::from_timestamp_millis).map(|at| {
        at.with_timezone(&zone)
            .format("%Y-%m-%dT%H:%M%:z")
            .to_string()
    }))
}
fn millis(at: &str) -> Option<i64> {
    DateTime::parse_from_rfc3339(at)
        .ok()
        .map(|at| at.timestamp_millis())
}
fn numbers(value: &Value) -> Vec<i64> {
    value
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_i64)
        .collect()
}

/// Messages with their conversation, their account's period and who wrote them.
pub(super) const SAID: &str =
    "events e JOIN entries n ON n.id=e.entry_id JOIN assignments s ON s.id=e.actor_stage
 JOIN persons p ON p.id=e.raw_actor JOIN persons r ON r.id=coalesce(p.current_root,p.id)";
/// Those reflection may read at all: what an import brought, and what was here before this reader, never is.
pub(super) const OURS: &str =
    "NOT EXISTS(SELECT 1 FROM memory_upkeep_taken t WHERE e.id>t.after AND e.id<=t.through)";
/// Those a call may read now, as an ordinary conversation reads them: something said, not a command, in a conversation
/// that is open, from an account that is still that person's, by somebody who is still here.
pub(super) fn readable() -> String {
    format!(
        "json_extract(e.envelope,'$.kind')='message' AND {STANDS} AND NOT {}",
        crate::context::event::command("e.id")
    )
}
/// Whether what somebody did may be read at all now, of the rows `SAID` names. What rests on a message is judged by the
/// same words as the message itself (`facts::gone`).
pub(super) const STANDS: &str = "n.closed_at IS NULL AND s.status='active' AND p.enabled AND r.enabled AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)";
/// One readable message, as the model is shown it.
pub(super) async fn message(db: &mut SqliteConnection, event: i64) -> Result<Option<Message>> {
    let row = sqlx::query(&format!(
        "SELECT e.entry_id,e.envelope,e.occurred_at,n.space,a.native,p.id AS person FROM {SAID} JOIN accounts a ON a.id=e.account_id
         WHERE e.id=? AND {}",
        readable()
    ))
    .bind(event)
    .fetch_optional(&mut *db)
    .await?;
    let Some(row) = row else { return Ok(None) };
    let envelope: String = row.try_get("envelope")?;
    let mut text = crate::context::event::shown_text(db, event, &envelope)
        .await?
        .trim()
        .to_owned();
    if text.is_empty() {
        let speech: Vec<String> = sqlx::query_scalar(
            "SELECT text FROM history_transcripts WHERE source=? ORDER BY segment LIMIT 1",
        )
        .bind(event)
        .fetch_all(&mut *db)
        .await?;
        text = speech.join("\n").trim().to_owned();
    }
    let frame: Value = serde_json::from_str(&envelope)?;
    let name = ["card", "nickname"]
        .iter()
        .filter_map(|key| frame["sender"][*key].as_str())
        .map(str::trim)
        .find(|name| !name.is_empty())
        .map_or_else(|| row.try_get::<String, _>("native"), |n| Ok(n.to_owned()))?;
    Ok(Some(Message {
        event,
        entry: row.try_get("entry_id")?,
        space: row.try_get("space")?,
        person: row.try_get("person")?,
        name,
        text,
        at: row.try_get("occurred_at")?,
    }))
}

pub(super) async fn prepare(
    db: &mut SqliteConnection,
    kind: &str,
    subject: &Value,
    here: &Place<'_>,
) -> Result<Outcome> {
    match kind {
        "reflect" => reflect(db, subject, here.zone).await,
        "distill" => distill(db, subject, here).await,
        "cluster" => cluster(db, subject, here.zone).await,
        "resident" => resident(db, subject, here.zone).await,
        "episodes" => episodes(db, subject, here.zone).await,
        "profile" => profile(db, subject, here.zone).await,
        _ => Err("unknown upkeep item".into()),
    }
}

/// The newest conversation one of these facts rests on.
async fn entry_of(db: &mut SqliteConnection, facts: &[i64]) -> Result<Option<String>> {
    Ok(sqlx::query_scalar("SELECT e.entry FROM memory_evidence e JOIN memory_facts f ON f.id=e.fact WHERE f.number IN(SELECT value FROM json_each(?)) ORDER BY e.id DESC LIMIT 1")
        .bind(serde_json::to_string(facts)?).fetch_optional(db).await?)
}
/// The open conversation of a group, or of a person as written.
async fn entry_at(
    db: &mut SqliteConnection,
    space: Option<&str>,
    person: Option<&str>,
) -> Result<Option<String>> {
    Ok(sqlx::query_scalar(
        "SELECT n.id FROM entries n LEFT JOIN assignments s ON s.id=n.actor_stage
         WHERE n.closed_at IS NULL AND CASE WHEN ?1 IS NULL THEN n.scope='private' AND s.original_person=?2 AND s.status='active' ELSE n.space=?1 END
         ORDER BY n.id LIMIT 1",
    )
    .bind(space)
    .bind(person)
    .fetch_optional(db)
    .await?)
}

struct Text {
    body: String,
    title: Option<String>,
    category: Option<String>,
    day: String,
    recorded: String,
}
async fn texts(
    db: &mut SqliteConnection,
    wanted: &[i64],
    zone: &str,
) -> Result<HashMap<i64, Text>> {
    let mut found = HashMap::new();
    for row in sqlx::query(
        "SELECT f.number,v.body,f.title,d.category,
          strftime('%Y-%m-%dT%H:%M:%SZ',(SELECT created_at FROM memory_versions WHERE fact=f.id AND revision=1)) AS created,
          strftime('%Y-%m-%dT%H:%M:%SZ',d.valid_from) AS since
         FROM memory_facts f JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision LEFT JOIN extract_fact_details d ON d.fact=f.id
         WHERE f.status='active' AND v.body IS NOT NULL AND f.number IN(SELECT value FROM json_each(?))",
    )
    .bind(serde_json::to_string(wanted)?)
    .fetch_all(db)
    .await?
    {
        let created: Option<String> = row.try_get("created")?;
        let since: Option<String> = row.try_get("since")?;
        let at = since.or_else(|| created.clone());
        let day = local(at.as_deref().and_then(millis), zone)?;
        found.insert(
            row.try_get("number")?,
            Text {
                body: line(row.try_get("body")?),
                title: row.try_get("title")?,
                category: row.try_get("category")?,
                day: cut(day.as_deref().unwrap_or_default(), 10),
                recorded: cut(created.as_deref().unwrap_or_default(), 10),
            },
        );
    }
    Ok(found)
}

// ------------------------------------------------------------------ reflection

async fn reflect(db: &mut SqliteConnection, subject: &Value, zone: &str) -> Result<Outcome> {
    let settings = &crate::settings::get().reflection;
    let entry = subject["entry"].as_str().ok_or("conversation required")?;
    let after = subject["after"].as_i64().ok_or("cursor required")?;
    let read: Option<i64> =
        sqlx::query_scalar("SELECT through FROM memory_upkeep_cursors WHERE entry=?")
            .bind(entry)
            .fetch_optional(&mut *db)
            .await?;
    if read.is_some_and(|read| read > after) {
        // Another run read these messages since this batch failed.
        return Ok(Skip("read_since"));
    }
    let ids: Vec<i64> = sqlx::query_scalar(&format!(
        "SELECT e.id FROM {SAID} WHERE e.entry_id=? AND e.id>? AND {} AND {OURS} ORDER BY e.id LIMIT ?",
        readable()
    ))
    .bind(entry)
    .bind(after)
    .bind(i64::try_from(settings.max_events)?)
    .fetch_all(&mut *db)
    .await?;
    let Some(&first) = ids.first() else {
        return Ok(Skip("nothing_new"));
    };
    let barred = sent::barred(db, "reflect").await?;
    let mut said = vec![];
    let (mut rows, mut aliases, mut events, mut through) = (vec![], Map::new(), vec![], after);
    let mut room = settings.max_characters;
    let mut space = None;
    let mut waiting = false;
    for id in ids {
        if barred.event_waits(id) {
            // Whether it was read is not known yet: the mark stops before it.
            waiting = true;
            break;
        }
        if barred.event(id) {
            through = id;
            continue;
        }
        let Some(message) = message(db, id).await? else {
            through = id;
            continue;
        };
        space.clone_from(&message.space);
        if message.text.is_empty() {
            through = id;
            continue;
        }
        let head = format!("{}: ", message.name);
        let shown = cut(&format!("{head}{}", message.text), settings.max_characters);
        // Only the words that were shown can be cited.
        let quote = shown.strip_prefix(&head).unwrap_or_default();
        let cost = shown.chars().count();
        if cost > room && !rows.is_empty() {
            break;
        }
        room = room.saturating_sub(cost);
        through = id;
        let alias = format!("event_{}", rows.len() + 1);
        rows.push(json!({"ref":alias,"occurred_at":local(message.at, zone)?,"direction":"inbound","author_kind":"human","rendered":shown}));
        aliases.insert(alias, json!({"event":id,"quote":cut(quote, 1000)}));
        events.push(id);
        said.push(id);
    }
    if rows.is_empty() {
        super::advance(db, entry, through).await?;
        return Ok(Skip(if waiting {
            "not_readable_now"
        } else {
            "nothing_said"
        }));
    }
    // What came just before, and Yuki's own replies in between: readable, never evidence.
    enum Behind {
        Message(i64),
        /// One of Yuki's replies, and the messages it was made from.
        Reply(i64, Vec<i64>),
    }
    let mut context: Vec<(i64, String, Behind)> = vec![];
    let earlier: Vec<i64> = sqlx::query_scalar(&format!(
        "SELECT e.id FROM {SAID} WHERE e.entry_id=? AND e.id<? AND {} AND {OURS} ORDER BY e.id DESC LIMIT 4",
        readable()
    ))
    .bind(entry)
    .bind(first)
    .fetch_all(&mut *db)
    .await?;
    for id in earlier {
        if !barred.event(id)
            && let Some(message) = message(db, id).await?
            && !message.text.is_empty()
        {
            context.push((
                message.at.unwrap_or_default(),
                format!("{}: {}", message.name, message.text),
                Behind::Message(id),
            ));
        }
    }
    let replies: Vec<(i64, String, String, i64)> = sqlx::query_as(&format!(
        "SELECT o.id,o.namespace,o.body,o.observed_at FROM social_outbound o WHERE o.entry=?1 AND NOT o.recalled
          AND o.observed_at>=(SELECT observed_at FROM events WHERE id=?2) AND o.observed_at<=(SELECT observed_at FROM events WHERE id=?3)+600000
          AND NOT EXISTS(SELECT 1 FROM executions x JOIN invalidated_sources i ON i.source=x.source WHERE x.id=o.namespace)
          AND NOT EXISTS(SELECT 1 FROM main_dependencies d JOIN invalidated_sources i ON i.source=d.event WHERE d.execution=o.namespace)
          AND NOT EXISTS(SELECT 1 FROM executions x WHERE x.id=o.namespace AND x.source IS NOT NULL AND {})
         ORDER BY o.id DESC LIMIT 40",
        crate::context::event::command("x.source")
    ))
    .bind(entry)
    .bind(first)
    .bind(through)
    .fetch_all(&mut *db)
    .await?;
    for (reply, execution, body, at) in replies {
        let text = crate::history::outbound_text(&body)?;
        if text.trim().is_empty() || barred.reply(reply) {
            continue;
        }
        let behind: Vec<i64> = sqlx::query_scalar(
            "SELECT e.id FROM events e WHERE e.raw_actor IS NOT NULL AND e.id IN(SELECT source FROM executions WHERE id=?1
              UNION SELECT event FROM main_dependencies WHERE execution=?1)",
        )
        .bind(&execution)
        .fetch_all(&mut *db)
        .await?;
        context.push((at, text, Behind::Reply(reply, behind)));
    }
    // The newest of it, in the 2000 characters upstream gives context.
    context.sort_by_key(|row| std::cmp::Reverse(row.0));
    let mut left = 2000usize;
    let mut shown = vec![];
    for (at, text, own) in context {
        if left == 0 {
            break;
        }
        let text = cut(&text, left);
        left -= text.chars().count();
        shown.push((at, text, own));
    }
    shown.reverse();
    let (mut background, mut replies) = (vec![], vec![]);
    for (index, (at, text, source)) in shown.into_iter().enumerate() {
        let (direction, author) = match source {
            Behind::Reply(reply, behind) => {
                replies.push(reply);
                events.extend(behind);
                ("outbound", "yuki")
            }
            Behind::Message(event) => {
                said.push(event);
                events.push(event);
                ("inbound", "human")
            }
        };
        background.push(json!({"ref":format!("context_{}", index + 1),"occurred_at":local(Some(at), zone)?,"direction":direction,"author_kind":author,"rendered":text}));
    }
    events.sort_unstable();
    events.dedup();
    let scope = if space.is_some() { "group" } else { "private" };
    Ok(Ready(Box::new(Prepared {
        input: json!({"source_kind":"conversation","scope_type":scope,"context_events":background,"events":rows,"tool_receipts":[]}),
        aliases: json!({"events":aliases,"through":through,"entry":entry,"visibility":scope}),
        facts: vec![],
        events,
        said,
        replies,
        entry: entry.into(),
    })))
}

// ------------------------------------------------------------------ distillation

struct Known {
    fact: facts::Fact,
    subject: String,
    locked: bool,
}

/// Unread episodes of one conversation, by number.
pub(super) async fn unread(
    db: &mut SqliteConnection,
    wanted: &[i64],
) -> Result<Vec<(i64, String, i64)>> {
    Ok(sqlx::query_as(
        "SELECT number,id,revision FROM memory_distill_pending WHERE number IN(SELECT value FROM json_each(?)) ORDER BY number",
    )
    .bind(serde_json::to_string(wanted)?)
    .fetch_all(db)
    .await?)
}

fn episode_row(text: &Text, at: &str) -> Value {
    json!({"title":text.title,"at":at,"content":text.body})
}

#[allow(clippy::too_many_lines)]
async fn distill(db: &mut SqliteConnection, subject: &Value, here: &Place<'_>) -> Result<Outcome> {
    let (name, zone) = (here.name, here.zone);
    let dream = &crate::settings::get().dream;
    let maximum = dream.characters;
    let space = subject["space"].as_str();
    let person = subject["person"].as_str();
    let entry = subject["entry"].as_str().ok_or("conversation required")?;
    let place = Audience::of(space, person).ok_or("conversation required")?;
    if !facts::self_on(db, &numbers(&subject["facts"])).await? {
        return Ok(Skip("self_memory_off"));
    }
    let barred = sent::barred(db, "distill").await?;
    let pending = unread(db, &numbers(&subject["facts"])).await?;
    let all: Vec<i64> = pending.iter().map(|row| row.0).collect();
    let words = texts(db, &all, zone).await?;
    let rests = layers::origins(db, all.iter().copied()).await?;
    let gone = facts::gone(db, &all).await?;
    let mut input = json!({"self_name":name,"conversation":if space.is_some() {"group"} else {"private"},
        "people":[],"new_episodes":[],"messages":[],"earlier_episodes":[],"memories":[]});
    let (mut read, mut silent) = (vec![], vec![]);
    // Those that wait: they may be readable again, or are never sent a second time.
    let mut waiting = 0;
    let mut quoted: BTreeMap<i64, Vec<i64>> = BTreeMap::new();
    let mut people: Vec<(String, String)> = vec![];
    let mut cited: Vec<Message> = vec![];
    'episodes: for (number, id, revision) in pending {
        let Some(text) = words.get(&number) else {
            continue;
        };
        if !place.whole(rests.get(&number)) {
            // It tells of another conversation too, and always will: nobody is asked about it.
            silent.push(json!([number, revision]));
            continue;
        }
        if gone.contains(&number) || barred.fact(number) {
            waiting += 1;
            continue;
        }
        let events: Vec<i64> = sqlx::query_scalar(
            "SELECT DISTINCT e.event FROM memory_evidence e JOIN events v ON v.id=e.event WHERE e.fact=? AND e.kind='event'
              AND e.quote IS NOT NULL AND v.raw_actor IS NOT NULL ORDER BY e.event",
        )
        .bind(&id)
        .fetch_all(&mut *db)
        .await?;
        let mut added = vec![];
        let mut refs = vec![];
        let mut hidden = false;
        for event in &events {
            let event = *event;
            if barred.event(event) {
                hidden = true;
                continue;
            }
            if let Some(at) = cited.iter().position(|m| m.event == event) {
                refs.push(format!("event_{}", at + 1));
                continue;
            }
            let Some(mut message) = message(db, event).await? else {
                // The episode tells what one message said that may not be read now.
                waiting += 1;
                continue 'episodes;
            };
            message.text = cut(&message.text, dream.excerpt);
            if message.entry == entry && !message.text.trim().is_empty() {
                refs.push(format!("event_{}", cited.len() + added.len() + 1));
                added.push(message);
            }
        }
        // Without a person's words there is nothing to know about anyone.
        if refs.is_empty() {
            if hidden {
                waiting += 1;
            } else {
                silent.push(json!([number, revision]));
            }
            continue;
        }
        let mut persons = people.clone();
        for message in &added {
            if !persons.iter().any(|(root, _)| *root == message.person) {
                persons.push((message.person.clone(), message.name.clone()));
            }
        }
        let mut row = episode_row(text, &text.day);
        row["messages"] = json!(refs);
        let mut trial = input.clone();
        trial["new_episodes"]
            .as_array_mut()
            .ok_or("episodes")?
            .push(row);
        trial["people"] = persons
            .iter()
            .enumerate()
            .map(|(n, (_, name))| json!({"ref":format!("person_{}", n + 1),"name":name}))
            .collect();
        let rows = trial["messages"].as_array_mut().ok_or("messages")?;
        for (n, message) in added.iter().enumerate() {
            let speaker = persons
                .iter()
                .position(|(root, _)| *root == message.person)
                .ok_or("speaker")?;
            rows.push(json!({"ref":format!("event_{}", cited.len() + n + 1),"speaker":format!("person_{}", speaker + 1),"text":message.text}));
        }
        // What does not fit waits for the next night.
        if size(&trial) > maximum {
            continue;
        }
        input = trial;
        people = persons;
        cited.extend(added);
        for event in events {
            quoted.entry(event).or_default().push(number);
        }
        read.push((number, id, revision));
    }
    if read.is_empty() {
        super::apply::close_unread(db, &silent).await?;
        return Ok(Skip(if waiting > 0 {
            "not_readable_now"
        } else if silent.is_empty() {
            "input_too_large"
        } else {
            "nothing_said"
        }));
    }
    let mut known = known(db, space, person, &people).await?;
    known.retain(|k| !barred.fact(k.fact.number));
    let earlier: Vec<i64> = sqlx::query_scalar(
        "SELECT f.number FROM memory_facts f JOIN extract_fact_details d ON d.fact=f.id AND d.kind='episode'
         JOIN entries n ON n.id=f.visibility_entry LEFT JOIN assignments s ON s.id=n.actor_stage LEFT JOIN persons p ON p.id=s.original_person
         WHERE f.kind='self' AND f.status='active' AND f.number NOT IN(SELECT value FROM json_each(?1))
          AND f.id NOT IN(SELECT fact FROM memory_distill_unread)
          AND CASE WHEN ?2 IS NULL THEN f.visibility='private' AND p.id=?3 ELSE f.visibility='group' AND n.space=?2 END
         ORDER BY f.number DESC LIMIT 400",
    )
    .bind(serde_json::to_string(&all)?)
    .bind(space)
    .bind(person)
    .fetch_all(&mut *db)
    .await?;
    let origins = layers::origins(db, earlier.iter().copied()).await?;
    let gone = facts::gone(db, &earlier).await?;
    let earlier: Vec<i64> = earlier
        .into_iter()
        .filter(|number| {
            place.whole(origins.get(number)) && !gone.contains(number) && !barred.fact(*number)
        })
        .collect();
    let past = texts(db, &earlier, zone).await?;
    let fresh: HashMap<i64, String> = read
        .iter()
        .filter_map(|(number, _, _)| Some((*number, words.get(number)?.body.clone())))
        .collect();
    let mut others: HashMap<i64, String> = known
        .iter()
        .map(|k| (k.fact.number, k.fact.body.clone()))
        .collect();
    others.extend(
        past.iter()
            .map(|(number, text)| (*number, text.body.clone())),
    );
    let close = relevance(db, &fresh, &others, here.vectors).await?;
    let rank = |number: i64| {
        (
            std::cmp::Reverse((close.get(&number).copied().unwrap_or_default() * 1e9) as i64),
            std::cmp::Reverse(number),
        )
    };
    let mut ordered: Vec<&Known> = known.iter().collect();
    ordered.sort_by_key(|k| rank(k.fact.number));
    let mut room = maximum.saturating_sub(size(&input)).min(maximum / 2);
    let mut kept = vec![];
    for item in ordered {
        let cost = size(&memory_row("memory_100", item)) + 1;
        if cost > room {
            break;
        }
        room -= cost;
        kept.push(item);
    }
    kept.sort_by_key(|k| k.fact.number);
    let mut memories = Map::new();
    let mut used: Vec<i64> = read.iter().map(|row| row.0).collect();
    let rows = input["memories"].as_array_mut().ok_or("memories")?;
    for (n, item) in kept.iter().enumerate() {
        let alias = format!("memory_{}", n + 1);
        rows.push(memory_row(&alias, item));
        memories.insert(alias, json!({"number":item.fact.number,"signature":item.fact.signature,"subject":item.subject,"locked":item.locked}));
        used.push(item.fact.number);
    }
    let mut related: Vec<(&i64, &Text)> = past.iter().collect();
    related.sort_by_key(|(number, _)| rank(**number));
    let mut room = maximum.saturating_sub(size(&input));
    let mut shown = vec![];
    for (number, text) in related {
        let row = episode_row(text, &text.day);
        let cost = size(&row) + 1;
        if cost > room {
            break;
        }
        room -= cost;
        shown.push((*number, row));
    }
    shown.sort_by_key(|row| row.0);
    used.extend(shown.iter().map(|row| row.0));
    input["earlier_episodes"] = shown.into_iter().map(|row| row.1).collect();
    let events: Vec<i64> = cited.iter().map(|m| m.event).collect();
    let sources: Map<String, Value> = cited
        .iter()
        .enumerate()
        .map(|(n, m)| {
            (
                format!("event_{}", n + 1),
                json!({"event":m.event,"quote":m.text,"person":m.person,"episodes":quoted.get(&m.event)}),
            )
        })
        .collect();
    let persons: Map<String, Value> = people
        .iter()
        .enumerate()
        .map(|(n, (root, _))| (format!("person_{}", n + 1), json!(root)))
        .collect();
    let mut closing = silent;
    closing.extend(
        read.iter()
            .map(|(number, _, revision)| json!([number, revision])),
    );
    Ok(Ready(Box::new(Prepared {
        input,
        aliases: json!({"episodes":closing,"events":sources,"people":persons,"memories":memories,"space":space}),
        facts: used,
        said: events.clone(),
        events,
        replies: vec![],
        entry: entry.into(),
    })))
}

fn memory_row(alias: &str, item: &Known) -> Value {
    let mut row =
        json!({"ref":alias,"subject":item.subject,"kind":item.fact.sort,"content":item.fact.body});
    if item.fact.kind == "person_group" {
        row["this_group_only"] = json!(true);
    }
    if item.locked {
        row["locked"] = json!(true);
    }
    row
}

/// The facts and preferences this conversation may see about its people, its group and Yuki, and whether a result may
/// rewrite each. A group sees of a person only what they said themselves in it; a private chat only what was said there.
async fn known(
    db: &mut SqliteConnection,
    space: Option<&str>,
    person: Option<&str>,
    people: &[(String, String)],
) -> Result<Vec<Known>> {
    let place = Audience::of(space, person).ok_or("conversation required")?;
    let persons: Vec<&str> = people.iter().map(|(person, _)| person.as_str()).collect();
    let found: Vec<i64> = sqlx::query_scalar(
        "SELECT f.number FROM memory_facts f LEFT JOIN extract_fact_details d ON d.fact=f.id
         LEFT JOIN entries n ON n.id=f.visibility_entry LEFT JOIN assignments s ON s.id=n.actor_stage
         WHERE f.status='active' AND coalesce(d.kind,'fact') IN('fact','preference') AND (
          (f.kind='person' AND f.person IN(SELECT value FROM json_each(?1)))
          OR (f.kind='person_group' AND f.space=?2 AND f.person IN(SELECT value FROM json_each(?1)))
          OR (f.kind='group' AND f.space=?2)
          OR (f.kind='self' AND (f.visibility='global' OR (f.visibility='group' AND n.space=?2)
           OR (f.visibility='private' AND ?2 IS NULL AND s.original_person=?3))))",
    )
    .bind(serde_json::to_string(&persons)?)
    .bind(space)
    .bind(person)
    .fetch_all(&mut *db)
    .await?;
    let origins = layers::origins(db, found.iter().copied()).await?;
    let mut known = vec![];
    for (number, fact) in facts::load(db, Some(&found)).await? {
        let everybody = fact.kind == "self" && fact.visibility == "global";
        if !place.admits(fact.person.as_deref(), everybody, origins.get(&number)) {
            continue;
        }
        let subject = match (&fact.person, fact.kind.as_str()) {
            (Some(person), _) => {
                let Some(at) = people.iter().position(|(p, _)| p == person) else {
                    continue;
                };
                format!("person_{}", at + 1)
            }
            (None, "self") => "self".into(),
            _ => "group".into(),
        };
        let locked = fact.fixed();
        known.push(Known {
            fact,
            subject,
            locked,
        });
    }
    Ok(known)
}

/// How close each candidate is to the new episodes: by stored vectors, or by text without them.
async fn relevance(
    db: &mut SqliteConnection,
    fresh: &HashMap<i64, String>,
    others: &HashMap<i64, String>,
    profile: Option<&str>,
) -> Result<HashMap<i64, f64>> {
    let wanted: Vec<i64> = fresh.keys().chain(others.keys()).copied().collect();
    let stored = vectors(db, profile, Some(&wanted)).await?;
    let sources: Vec<&Vec<f32>> = fresh.keys().filter_map(|n| stored.get(n)).collect();
    if sources.is_empty() {
        let mut texts: BTreeMap<i64, String> =
            others.iter().map(|(n, t)| (*n, t.clone())).collect();
        texts.extend(fresh.iter().map(|(n, t)| (*n, t.clone())));
        let near = rank::lexical::neighbors(&texts);
        return Ok(others
            .keys()
            .map(|n| {
                let best = near
                    .get(n)
                    .into_iter()
                    .flatten()
                    .filter(|(other, _)| fresh.contains_key(other))
                    .map(|(_, score)| *score)
                    .fold(0.0, f64::max);
                (*n, best)
            })
            .collect());
    }
    Ok(others
        .keys()
        .map(|n| {
            // Without a vector yet it was written just now, so it is worth a look.
            let best = stored.get(n).map_or(1.0, |vector| {
                sources
                    .iter()
                    .map(|source| super::dot(vector, source))
                    .fold(-1.0, f64::max)
            });
            (*n, best)
        })
        .collect())
}

/// The current normalized vectors of a profile. None, or a profile that has none yet, is no vector at all.
pub(super) async fn vectors(
    db: &mut SqliteConnection,
    profile: Option<&str>,
    wanted: Option<&[i64]>,
) -> Result<HashMap<i64, Vec<f32>>> {
    let Some(profile) = profile else {
        return Ok(HashMap::new());
    };
    let rows: Vec<(i64, Vec<u8>)> = sqlx::query_as(
        "SELECT f.number,v.vector FROM fact_vectors v JOIN memory_facts f ON f.id=v.fact AND f.revision=v.revision
         WHERE v.profile=?1 AND v.purpose='document' AND (?2 IS NULL OR f.number IN(SELECT value FROM json_each(?2)))",
    )
    .bind(profile)
    .bind(wanted.map(serde_json::to_string).transpose()?)
    .fetch_all(db)
    .await?;
    Ok(rows
        .into_iter()
        .filter_map(|(number, bytes)| Some((number, super::normalized(&bytes)?)))
        .collect())
}

// ------------------------------------------------------------------ consolidation

/// What a fact's evidence says, without the messages that may not be sent again. Adds those it quotes to `said`.
async fn evidence(
    db: &mut SqliteConnection,
    fact: &facts::Fact,
    zone: &str,
    barred: &sent::Barred,
    said: &mut Vec<i64>,
) -> Result<Vec<Value>> {
    let dream = &crate::settings::get().dream;
    /// The words, how they relate to the fact, when they were said and in which message.
    type Quote = (String, Option<String>, Option<i64>, Option<i64>);
    let mut rows: Vec<Quote> = sqlx::query_as(
        "SELECT v.quote,coalesce(v.relation,v.attribution),coalesce(e.occurred_at,e.observed_at),v.event FROM memory_evidence v
         LEFT JOIN events e ON e.id=v.event WHERE v.fact=? AND v.quote IS NOT NULL ORDER BY coalesce(e.occurred_at,e.observed_at,0),v.id",
    )
    .bind(&fact.id)
    .fetch_all(db)
    .await?;
    rows.retain(|row| row.3.is_none_or(|event| !barred.event(event)));
    select(rows, dream.evidence)
        .into_iter()
        .map(|(quote, relation, at, event)| {
            said.extend(event);
            Ok(json!({"occurred_at":local(at, zone)?,"relation":relation.unwrap_or_else(|| "direct".into()),"excerpt":cut(&quote, dream.excerpt)}))
        })
        .collect()
}
/// The oldest and the newest, then the newest between them.
fn select<T>(mut rows: Vec<T>, limit: usize) -> Vec<T> {
    let skip = rows.len().saturating_sub(limit);
    if skip > 0 {
        let from = usize::from(limit > 1);
        rows.drain(from..from + skip);
    }
    rows
}

/// Shorten excerpts from the last fact back until the input fits; the facts' own text is never cut.
fn fit(input: &mut Value, maximum: usize) -> bool {
    loop {
        let over = size(input).saturating_sub(maximum);
        if over == 0 {
            return true;
        }
        let excerpt = input["memories"]
            .as_array_mut()
            .into_iter()
            .flatten()
            .rev()
            .flat_map(|row| {
                row["evidence"]
                    .as_array_mut()
                    .into_iter()
                    .flatten()
                    .rev()
                    .map(|item| &mut item["excerpt"])
            })
            .find(|excerpt| excerpt.as_str().is_some_and(|text| !text.is_empty()));
        let Some(excerpt) = excerpt else {
            return false;
        };
        let text = excerpt.as_str().unwrap_or_default().to_owned();
        *excerpt = json!(cut(&text, text.chars().count().saturating_sub(over)));
    }
}

async fn cluster(db: &mut SqliteConnection, subject: &Value, zone: &str) -> Result<Outcome> {
    let members = numbers(&subject["facts"]);
    let Some(facts) = facts::exactly(db, &members).await? else {
        return Ok(Skip("facts_changed"));
    };
    if subject["fingerprint"] != facts::fingerprint(&facts) {
        return Ok(Skip("facts_changed"));
    }
    let barred = sent::barred(db, "cluster").await?;
    if members.iter().any(|n| barred.fact(*n)) {
        return Ok(Skip("sent_before"));
    }
    let (mut rows, mut said) = (vec![], vec![]);
    let mut aliases = Map::new();
    for (n, fact) in facts.iter().enumerate() {
        let alias = format!("memory_{}", n + 1);
        aliases.insert(alias.clone(), json!(fact.number));
        let mut row = json!({"ref":alias,"kind":fact.sort,"memory_key":fact.key,"content":fact.body,"importance":fact.importance,
            "source_type":if fact.explicit {"explicit"} else {"automatic"},"authority":if fact.authority.is_empty() {"automatic"} else {&fact.authority},
            "status":if fact.contested {"contested"} else {"active"},"conflict_state":if fact.contested {"contested"} else {"clear"},
            "evidence":evidence(db, fact, zone, &barred, &mut said).await?});
        for (key, value) in [
            ("category", json!(fact.category)),
            ("confidence", json!(fact.confidence)),
            ("valid_from", json!(fact.from)),
            ("valid_until", json!(fact.until)),
        ] {
            if !value.is_null() {
                row[key] = value;
            }
        }
        rows.push(row);
    }
    let mut input = json!({"scope_type":facts[0].kind,"kind":facts[0].sort,"memories":rows});
    if facts[0].kind == "self" {
        input["visibility_type"] = json!(facts[0].visibility);
    }
    if !fit(&mut input, crate::settings::get().dream.characters) {
        return Ok(Skip("input_too_large"));
    }
    let Some(entry) = entry_of(db, &members).await? else {
        return Ok(Skip("no_evidence"));
    };
    Ok(Ready(Box::new(Prepared {
        input,
        aliases: json!({"facts":aliases,"fingerprint":subject["fingerprint"],"own":facts[0].kind == "self"}),
        facts: members,
        events: vec![],
        said,
        replies: vec![],
        entry,
    })))
}

// ------------------------------------------------------------------ selections

async fn resident(db: &mut SqliteConnection, subject: &Value, zone: &str) -> Result<Outcome> {
    let dream = &crate::settings::get().dream;
    let space = subject["space"].as_str().ok_or("group required")?;
    let (kept, unseen) = (numbers(&subject["kept"]), numbers(&subject["unseen"]));
    let pinned: Vec<i64> = sqlx::query_scalar(
        "SELECT f.number FROM memory_facts f LEFT JOIN memory_attributions a ON a.fact=f.id WHERE f.status='active' AND f.kind='group' AND f.space=?
          AND (a.authority='explicit' OR f.created_execution IN(SELECT execution FROM memory_command_events)) ORDER BY f.number",
    )
    .bind(space)
    .fetch_all(&mut *db)
    .await?;
    let barred = sent::barred(db, "resident").await?;
    let named: Vec<i64> = kept.iter().chain(&unseen).chain(&pinned).copied().collect();
    let gone = facts::gone(db, &named).await?;
    // What may not be sent again or not be read now keeps its place unasked.
    let quiet = |n: i64| barred.fact(n) || gone.contains(&n);
    let (stays, kept): (Vec<i64>, Vec<i64>) = kept.into_iter().partition(|n| quiet(*n));
    let pinned: Vec<i64> = pinned.into_iter().filter(|n| !quiet(*n)).collect();
    let every: Vec<i64> = kept.iter().chain(&unseen).chain(&pinned).copied().collect();
    let words = texts(db, &every, zone).await?;
    let row = |alias: String, text: &Text| json!({"ref":alias,"content":text.body,"category":text.category,"recorded_on":text.recorded});
    let list = |prefix: &str, ids: &[i64]| -> Vec<Value> {
        ids.iter()
            .enumerate()
            .filter_map(|(n, id)| Some(row(format!("{prefix}_{}", n + 1), words.get(id)?)))
            .collect()
    };
    let mut input = json!({"kept":list("kept", &kept),"pinned":list("pinned", &pinned),"new":[]});
    let (mut offered, mut new) = (vec![], vec![]);
    for id in &unseen {
        // The offered facts are a prefix of the unseen ones, so one that is gone ends it.
        let Some(text) = words.get(id) else { break };
        if barred.fact_waits(*id) {
            // So does one whose request nobody has heard the end of.
            break;
        }
        if quiet(*id) {
            // Passed over: nobody is asked about it again.
            offered.push(*id);
            continue;
        }
        let mut trial = input.clone();
        trial["new"]
            .as_array_mut()
            .ok_or("new")?
            .push(row(format!("new_{}", new.len() + 1), text));
        if !new.is_empty() && size(&trial) > dream.characters {
            break;
        }
        input = trial;
        offered.push(*id);
        new.push(*id);
    }
    if new.is_empty() {
        return Ok(Skip("nothing_offered"));
    }
    let mut aliases = Map::new();
    for (prefix, ids) in [("kept", &kept), ("new", &new)] {
        for (n, id) in ids.iter().enumerate() {
            aliases.insert(format!("{prefix}_{}", n + 1), json!(id));
        }
    }
    let Some(entry) = entry_at(db, Some(space), None).await? else {
        return Ok(Skip("no_conversation"));
    };
    Ok(Ready(Box::new(Prepared {
        input,
        aliases: json!({"facts":aliases,"offered":offered,"room":if stays.is_empty() {None} else {Some(10)},"stays":stays,"space":space}),
        facts: kept
            .into_iter()
            .chain(new)
            .chain(pinned)
            .filter(|n| words.contains_key(n))
            .collect(),
        events: vec![],
        said: vec![],
        replies: vec![],
        entry,
    })))
}

async fn episodes(db: &mut SqliteConnection, subject: &Value, zone: &str) -> Result<Outcome> {
    let dream = &crate::settings::get().dream;
    let owner = subject["owner"].as_str().ok_or("audience required")?;
    let offerable = numbers(&subject["offerable"]);
    let pool = numbers(&subject["pool"]);
    if !facts::self_on(db, &pool).await? {
        return Ok(Skip("self_memory_off"));
    }
    let words = texts(db, &pool, zone).await?;
    let barred = sent::barred(db, "episodes").await?;
    let gone = facts::gone(db, &pool).await?;
    let quiet = |n: i64| barred.fact(n) || gone.contains(&n);
    let build = |ids: &[i64]| {
        let mut ids: Vec<i64> = ids.to_vec();
        ids.sort_by_key(|id| (words.get(id).map(|t| t.day.clone()), *id));
        let rows: Vec<Value> = ids
            .iter()
            .enumerate()
            .filter_map(|(n, id)| {
                let text = words.get(id)?;
                Some(json!({"ref":format!("c_{}", n + 1),"title":text.title,"content":text.body,"date":text.day}))
            })
            .collect();
        (json!({"candidates":rows}), ids)
    };
    // An impression that may not be sent again or not be read now keeps its place unasked.
    let (stays, mut chosen): (Vec<i64>, Vec<i64>) = pool
        .iter()
        .copied()
        .filter(|n| !offerable.contains(n) && words.contains_key(n))
        .partition(|n| quiet(*n));
    let (mut offered, mut new) = (vec![], 0);
    let mut done = build(&chosen);
    for id in &offerable {
        if !words.contains_key(id) || barred.fact_waits(*id) {
            break;
        }
        if quiet(*id) {
            offered.push(*id);
            continue;
        }
        chosen.push(*id);
        let trial = build(&chosen);
        if new > 0 && size(&trial.0) > dream.characters {
            chosen.pop();
            break;
        }
        new += 1;
        offered.push(*id);
        done = trial;
    }
    if new == 0 {
        return Ok(Skip("nothing_offered"));
    }
    let aliases: Map<String, Value> = done
        .1
        .iter()
        .enumerate()
        .map(|(n, id)| (format!("c_{}", n + 1), json!(id)))
        .collect();
    let entry = match owner.split_once(':') {
        Some(("space", space)) => entry_at(db, Some(space), None).await?,
        Some((_, person)) => entry_at(db, None, Some(person)).await?,
        None => None,
    };
    let Some(entry) = entry else {
        return Ok(Skip("no_conversation"));
    };
    Ok(Ready(Box::new(Prepared {
        input: done.0,
        aliases: json!({"facts":aliases,"offered":offered,"room":subject["room"].as_u64().filter(|_| !stays.is_empty()),"stays":stays,"owner":owner}),
        facts: chosen,
        events: vec![],
        said: vec![],
        replies: vec![],
        entry,
    })))
}

async fn profile(db: &mut SqliteConnection, subject: &Value, zone: &str) -> Result<Outcome> {
    let person = subject["person_id"].as_str().ok_or("person required")?;
    let audience = subject["audience"].as_str().ok_or("audience required")?;
    let barred = sent::barred(db, &sent::purpose("profile", Some(audience))).await?;
    let all = numbers(&subject["facts"]);
    // What the two profiles rest on, their older lines included.
    let mut rests = all.clone();
    for audience in ["public", "private"] {
        rests.extend(
            profiles::shown(db, person, audience, &[], |_| false)
                .await?
                .2,
        );
    }
    let gone = facts::gone(db, &rests).await?;
    let hidden = |n: i64| barred.fact(n) || gone.contains(&n);
    // What may not be sent again or not be read now stays out, and so does every line that rests on it: those keep their
    // place unasked.
    let (unshown, offered): (Vec<i64>, Vec<i64>) = all.into_iter().partition(|n| hidden(*n));
    if offered.is_empty() {
        return Ok(Skip(if unshown.iter().any(|n| barred.fact(*n)) {
            "sent_before"
        } else {
            "not_readable_now"
        }));
    }
    let words = texts(db, &offered, zone).await?;
    if words.len() != offered.len() {
        return Ok(Skip("facts_changed"));
    }
    let mut used = offered.clone();
    let (current, topics, cited) = profiles::shown(db, person, audience, &offered, hidden).await?;
    used.extend(cited);
    let rows: Vec<Value> = offered
        .iter()
        .enumerate()
        .filter_map(|(n, id)| {
            let text = words.get(id)?;
            Some(json!({"ref":format!("f_{}", n + 1),"content":text.body,"category":text.category,"recorded_on":text.recorded}))
        })
        .collect();
    let mut input =
        json!({"audience":audience,"current":current,"current_topics":topics,"facts":rows});
    if audience == "private" {
        let asked: Vec<i64> = sqlx::query_scalar(
            "SELECT f.number FROM memory_facts f JOIN persons p ON p.id=f.person LEFT JOIN memory_attributions a ON a.fact=f.id
             WHERE f.status='active' AND coalesce(p.current_root,p.id)=? AND (a.authority='explicit' OR f.created_execution IN(SELECT execution FROM memory_command_events))",
        )
        .bind(person)
        .fetch_all(&mut *db)
        .await?;
        let origins = layers::origins(db, asked.iter().copied()).await?;
        // Only what they asked for in their own private chat: a group's stays with that group, and that of somebody
        // merged into them since with that somebody.
        let mut explicit: Vec<facts::Fact> = facts::load(db, Some(&asked))
            .await?
            .into_values()
            .filter(|fact| {
                !fact.contested
                    && !barred.fact(fact.number)
                    && Audience::Private(person).admits(
                        fact.person.as_deref(),
                        false,
                        origins.get(&fact.number),
                    )
            })
            .collect();
        explicit.sort_by_key(|fact| fact.number);
        used.extend(explicit.iter().map(|fact| fact.number));
        let mut reference: Vec<String> = explicit.iter().map(|fact| line(&fact.body)).collect();
        let (public, _, cited) = profiles::shown(db, person, "public", &[], hidden).await?;
        used.extend(cited);
        reference.extend(
            public
                .iter()
                .filter_map(|row| row["text"].as_str().map(str::to_owned)),
        );
        input["reference"] = reference
            .iter()
            .enumerate()
            .map(|(n, text)| json!({"ref":format!("ref_{}", n + 1),"content":text}))
            .collect();
    }
    used.sort_unstable();
    used.dedup();
    let entry = match entry_at(db, None, Some(person)).await? {
        Some(entry) => Some(entry),
        None => entry_of(db, &offered).await?,
    };
    let Some(entry) = entry else {
        return Ok(Skip("no_conversation"));
    };
    Ok(Ready(Box::new(Prepared {
        input,
        aliases: json!({"person_id":person,"audience":audience,"base_version":subject["version"],"signature":subject["signature"],"unshown":unshown,
            "reference":(audience == "private").then_some(person)}),
        facts: used,
        events: vec![],
        said: vec![],
        replies: vec![],
        entry,
    })))
}

/// What a request made of this holds, as it is recorded when it leaves.
pub(super) async fn holds(db: &mut SqliteConnection, prepared: &Prepared) -> Result<Value> {
    let facts: Vec<(String, i64, i64)> = sqlx::query_as(
        "SELECT 'fact',number,revision FROM memory_facts WHERE number IN(SELECT value FROM json_each(?))",
    )
    .bind(serde_json::to_string(&prepared.facts)?)
    .fetch_all(db)
    .await?;
    let plain = |what: &str, of: &[i64]| -> Vec<(String, i64, i64)> {
        of.iter().map(|n| (what.to_owned(), *n, 0)).collect()
    };
    Ok(json!(
        [
            facts,
            plain("event", &prepared.said),
            plain("reply", &prepared.replies)
        ]
        .concat()
    ))
}
/// Everything an open item was shown, as it stands now: each fact with its version, its title, its dates, its dispute, the
/// evidence that was shown and the people and conversations it rests on; each message with what it says and who may read
/// it; each reply of Yuki's; and the version of a profile it was given to read. Any change of it ends the item. None when
/// something of it may not be read at all: Yuki's own memory is off, or what a fact rests on is gone. No text can be told
/// from it.
pub(super) async fn state(db: &mut SqliteConnection, shown: &Value) -> Result<Option<String>> {
    let used = numbers(&shown["used"]);
    if !facts::self_on(db, &used).await? || !facts::gone(db, &used).await?.is_empty() {
        return Ok(None);
    }
    /// Number, revision and status; whether it is disputed and its people are here; what it rests on, what of that was
    /// shown, and the rest that is written about it.
    type Shown = (
        i64,
        i64,
        String,
        bool,
        bool,
        Option<String>,
        Option<String>,
        String,
    );
    // Only a consolidation is shown excerpts of the evidence itself.
    let quoted = shown["fingerprint"].is_string();
    let facts: Vec<Shown> = sqlx::query_as(
        "SELECT f.number,f.revision,f.status,EXISTS(SELECT 1 FROM memory_conflict_flags c WHERE c.fact=f.id),
          (p.id IS NULL OR (p.enabled AND r.enabled)) AND (peer.id IS NULL OR (peer.enabled AND host.enabled)),
          (SELECT group_concat(line) FROM (SELECT DISTINCT json_array(e.kind,e.entry,n.closed_at,s.status,e.author,v.actor_stage,vs.status,
             EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=v.id)) AS line FROM memory_evidence e JOIN entries n ON n.id=e.entry
             LEFT JOIN assignments s ON s.id=n.actor_stage LEFT JOIN events v ON v.id=e.event LEFT JOIN assignments vs ON vs.id=v.actor_stage
             WHERE e.fact=f.id ORDER BY line)),
          CASE WHEN ?2 THEN (SELECT group_concat(id) FROM (SELECT id FROM memory_evidence WHERE fact=f.id AND quote IS NOT NULL ORDER BY id)) END,
          json_array(f.fact_key,f.title,d.category,d.importance,d.valid_from,d.valid_until)
         FROM memory_facts f LEFT JOIN extract_fact_details d ON d.fact=f.id LEFT JOIN persons p ON p.id=f.person LEFT JOIN persons r ON r.id=coalesce(p.current_root,p.id)
         LEFT JOIN entries place ON place.id=f.visibility_entry LEFT JOIN assignments ps ON ps.id=place.actor_stage
         LEFT JOIN persons peer ON peer.id=ps.original_person LEFT JOIN persons host ON host.id=coalesce(peer.current_root,peer.id)
         WHERE f.number IN(SELECT value FROM json_each(?1)) ORDER BY f.number",
    )
    .bind(serde_json::to_string(&used)?)
    .bind(quoted)
    .fetch_all(&mut *db)
    .await?;
    let said: Vec<(i64, String, String, String)> = sqlx::query_as(&format!(
        "SELECT e.id,e.envelope,e.raw_actor,e.actor_stage FROM {SAID} WHERE e.id IN(SELECT value FROM json_each(?)) AND {} ORDER BY e.id",
        readable()
    ))
    .bind(shown["said"].to_string())
    .fetch_all(&mut *db)
    .await?;
    let replies: Vec<(i64, bool)> = sqlx::query_as(
        "SELECT id,recalled FROM social_outbound WHERE id IN(SELECT value FROM json_each(?)) ORDER BY id",
    )
    .bind(shown["replies"].to_string())
    .fetch_all(&mut *db)
    .await?;
    let read: Option<i64> = sqlx::query_scalar(
        "SELECT version FROM memory_profiles WHERE person=? AND audience='public'",
    )
    .bind(shown["reference"].as_str())
    .fetch_optional(db)
    .await?;
    Ok(Some(scope::hash(&json!([facts, said, replies, read]))))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn evidence_keeps_the_oldest_and_the_newest() {
        assert_eq!(select(vec![1, 2, 3, 4], 2), [1, 4]);
        assert_eq!(select(vec![1, 2, 3, 4], 3), [1, 3, 4]);
        assert_eq!(select(vec![1, 2, 3], 1), [3]);
        assert_eq!(select(vec![1, 2], 2), [1, 2]);
    }

    #[test]
    fn only_excerpts_are_shortened_and_the_last_ones_first() {
        let row = |text: &str| json!({"content":"whole","evidence":[{"excerpt":text}]});
        let mut input = json!({"memories":[row("first excerpt"),row("second excerpt")]});
        let maximum = size(&input) - 20;
        assert!(fit(&mut input, maximum));
        assert!(size(&input) <= maximum);
        assert_eq!(input["memories"][1]["evidence"][0]["excerpt"], "");
        assert!(
            "first excerpt".starts_with(
                input["memories"][0]["evidence"][0]["excerpt"]
                    .as_str()
                    .unwrap()
            )
        );
        assert_eq!(input["memories"][0]["content"], "whole");
        assert!(!fit(&mut input, 5));
    }
}
