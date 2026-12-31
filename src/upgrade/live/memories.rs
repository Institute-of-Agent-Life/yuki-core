//! Memories with their evidence, and what Dream and the owner made of them.
use super::{Import, Row, Step, stamp};
use crate::{
    Result,
    memory::{evidence, scope::hash},
};
use chrono::{DateTime, SecondsFormat, Utc};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::collections::{BTreeMap, HashMap, HashSet};

/// What a memory rests on, as far as this store can say.
struct Ground {
    /// The Host's message, or the conversation alone when the message was not taken over.
    event: Option<i64>,
    entry: String,
    author: Option<String>,
    quote: String,
    explicit: Option<&'static str>,
    group: bool,
    key: String,
}
/// Each conversation here with its group or its person.
type Homes = HashMap<String, (Option<String>, Option<String>)>;
struct Subject {
    kind: String,
    person: Option<String>,
    space: Option<String>,
    visibility: &'static str,
    visible_in: Option<String>,
}

/// The form `memory::temporal` keeps a validity bound in.
fn moment(milliseconds: i64) -> Option<String> {
    let form = if milliseconds % 1000 == 0 {
        SecondsFormat::Secs
    } else {
        SecondsFormat::Micros
    };
    DateTime::<Utc>::from_timestamp_millis(milliseconds)
        .map(|time| time.to_rfc3339_opts(form, false))
}

fn authority(row: &Row) -> Option<&'static str> {
    if row.string("source_type") == "explicit" || row.string("authority") == "explicit" {
        Some("explicit")
    } else if row.string("authority") == "third_party" {
        Some("third_party")
    } else {
        None
    }
}

impl Import {
    pub(super) async fn memories(&mut self, db: &mut SqliteConnection) -> Result<()> {
        let mut receipts = HashMap::new();
        for row in self.rows("memory_tool_receipts", "").await? {
            if let (Some(id), Some(event)) = (row.number("id"), row.number("trigger_event_id")) {
                receipts.insert(id, event);
            }
        }
        let mut grounds = BTreeMap::<i64, Vec<Row>>::new();
        for row in self.rows("memory_evidence", "ORDER BY id").await? {
            grounds
                .entry(row.number("fact_id").unwrap_or(0))
                .or_default()
                .push(row);
        }
        let facts = self.rows("memory_facts", "ORDER BY id").await?;
        let homes: Homes = self
            .places
            .values()
            .map(|place| {
                (
                    place.entry.clone(),
                    (place.group.clone(), place.person.clone()),
                )
            })
            .collect();
        let mut successors = Vec::new();
        for row in &facts {
            let number = row
                .number("id")
                .ok_or_else(|| crate::refused("memory_facts.id cannot be read"))?;
            let rows = grounds.remove(&number).unwrap_or_default();
            if self.fact_withheld(row, &rows, &receipts) {
                for _ in &rows {
                    self.count("memory_evidence", "withheld_forgotten_here");
                }
                self.count("memory_facts", "withheld_forgotten_here");
                continue;
            }
            let given = json!([
                row.string("content"),
                row.text("title"),
                row.string("status"),
                row.string("conflict_state"),
                row.string("memory_key"),
                row.number("importance"),
                row.string("category"),
                row.text("valid_from"),
                row.text("valid_until")
            ]);
            let step = self
                .step(db, "memory_facts", &number.to_string(), &given, || {
                    format!("memory {number}")
                })
                .await?;
            match step {
                Step::Insert => {
                    if self
                        .add_fact(db, row, number, (&rows, &receipts, &homes), &given)
                        .await?
                        && let Some(old) = row.number("supersedes_id")
                    {
                        successors.push((number, old, authority(row)));
                    }
                }
                Step::Follow(target) => {
                    self.revise(db, row, number, &target).await?;
                    self.more_evidence(db, number, &target, &rows, &receipts)
                        .await?;
                    self.remember("memory_facts", &number.to_string(), &target, &given);
                    self.count("memory_facts", "updated");
                    if let Some(old) = row.number("supersedes_id") {
                        successors.push((number, old, authority(row)));
                    }
                }
                Step::Keep(target) => {
                    self.known_fact(db, number, &target).await?;
                    self.more_evidence(db, number, &target, &rows, &receipts)
                        .await?;
                    self.count("memory_facts", "unchanged");
                }
                Step::Gone => self.count("memory_facts", "erased_here"),
            }
        }
        for (new, old, authority) in successors {
            self.successor(db, new, old, authority).await?;
        }
        Ok(())
    }

    async fn known_fact(
        &mut self,
        db: &mut SqliteConnection,
        number: i64,
        target: &str,
    ) -> Result<()> {
        let here: Option<i64> =
            sqlx::query_scalar("SELECT number FROM memory_facts WHERE id=? AND status<>'erased'")
                .bind(target)
                .fetch_optional(db)
                .await?;
        if let Some(here) = here {
            self.facts.insert(number, (target.to_owned(), here));
        }
        Ok(())
    }

    /// Evidence the previous image added since. It can only narrow who may see the memory.
    async fn more_evidence(
        &mut self,
        db: &mut SqliteConnection,
        number: i64,
        fact: &str,
        rows: &[Row],
        receipts: &HashMap<i64, i64>,
    ) -> Result<()> {
        if !self.facts.contains_key(&number) {
            return Ok(());
        }
        let Some(grounds) = self.grounds(rows, receipts).await? else {
            self.leave(
                "memory_facts",
                "also_has_evidence_without_a_conversation_here",
                number,
            );
            return Ok(());
        };
        let execution: String =
            sqlx::query_scalar("SELECT created_execution FROM memory_facts WHERE id=?")
                .bind(fact)
                .fetch_one(&mut *db)
                .await?;
        for ground in &grounds {
            let here: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM memory_evidence WHERE fact=?1 AND (event=?2 OR (?2 IS NULL AND source_key=?3)))",
            )
            .bind(fact)
            .bind(ground.event)
            .bind(place_key(&execution, &ground.key))
            .fetch_one(&mut *db)
            .await?;
            if here {
                self.count("memory_evidence", "unchanged");
                continue;
            }
            self.depend(db, &execution, ground).await?;
            self.evidence(db, fact, &execution, ground).await?;
            self.changed = true;
        }
        Ok(())
    }

    /// Forgetting the author of a message erases what rests on it.
    async fn depend(
        &mut self,
        db: &mut SqliteConnection,
        execution: &str,
        ground: &Ground,
    ) -> Result<()> {
        if let Some(event) = ground.event {
            sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
                .bind(execution)
                .bind(event)
                .execute(db)
                .await?;
        }
        Ok(())
    }

    /// Whether forgetting somebody here would have erased this memory.
    fn fact_withheld(&self, row: &Row, rows: &[Row], receipts: &HashMap<i64, i64>) -> bool {
        [
            "canonical_subject_person_id",
            "canonical_visibility_person_id",
        ]
        .iter()
        .any(|name| {
            row.text(name)
                .is_some_and(|person| self.withheld.contains(person))
        }) || rows.iter().any(|row| {
            source_event(row, receipts).is_some_and(|event| self.erased.contains(&event))
        })
    }

    async fn grounds(
        &mut self,
        rows: &[Row],
        receipts: &HashMap<i64, i64>,
    ) -> Result<Option<Vec<Ground>>> {
        let mut found = Vec::new();
        for row in rows {
            let event = source_event(row, receipts);
            let said = event.and_then(|event| self.said.get(&event)).cloned();
            let explicit = match row.string("authority").as_str() {
                "explicit" => Some("explicit"),
                "third_party" => Some("third_party"),
                _ => None,
            };
            let direct = row.number("event_id").is_some();
            let (event, entry, author) = match said {
                Some(said) => (
                    Some(said.id).filter(|_| direct && said.message && said.person.is_some()),
                    said.entry,
                    said.person,
                ),
                // The message stayed behind. Its conversation still limits who may see the memory.
                None => {
                    let conversation: Option<String> = match event {
                        Some(event) => sqlx::query_scalar(
                            "SELECT canonical_conversation_id FROM chat_events WHERE id=?",
                        )
                        .bind(event)
                        .fetch_optional(&mut self.source)
                        .await?
                        .flatten(),
                        None => None,
                    };
                    match conversation.and_then(|id| self.places.get(&id)) {
                        Some(place) => (None, place.entry.clone(), None),
                        // Unknown, so nothing says who may see it.
                        None => return Ok(None),
                    }
                }
            };
            found.push(Ground {
                event,
                entry,
                author,
                quote: row.string("excerpt"),
                explicit,
                group: row.string("relation") == "group_statement",
                key: row.key("id"),
            });
        }
        Ok(Some(found))
    }

    /// Who a memory is about and who may see it. None when this store has no such place.
    fn subject(&self, row: &Row, grounds: &[Ground], homes: &Homes) -> Option<Subject> {
        let kind = row.string("scope_type");
        let person = match row.text("canonical_subject_person_id") {
            Some(person) => Some(self.persons.get(person)?.clone()),
            None => None,
        };
        // A space reached over several groups is several groups here; the evidence says which.
        let group = |space: &str| {
            let keys = self.spaces.get(space)?;
            if let [only] = keys.as_slice() {
                return Some(only.clone());
            }
            let mut seen: Vec<_> = grounds
                .iter()
                .filter_map(|ground| homes.get(&ground.entry)?.0.clone())
                .filter(|key| keys.contains(key))
                .collect();
            seen.sort();
            seen.dedup();
            match seen.as_slice() {
                [only] => Some(only.clone()),
                _ => None,
            }
        };
        let space = match row.text("canonical_subject_space_id") {
            Some(space) => Some(group(space)?),
            None => None,
        };
        let (visibility, visible_in) = match row.text("visibility_type") {
            _ if kind != "self" => ("subject", None),
            Some("global") => ("global", None),
            Some("private") => {
                let person = self
                    .persons
                    .get(row.text("canonical_visibility_person_id")?)?;
                let own = |entry: &String| {
                    homes
                        .get(entry)
                        .is_some_and(|(_, owner)| owner.as_ref() == Some(person))
                };
                let entry = grounds
                    .iter()
                    .map(|ground| &ground.entry)
                    .find(|entry| own(entry))
                    .or_else(|| {
                        let mut entries: Vec<_> = homes.keys().filter(|entry| own(entry)).collect();
                        entries.sort();
                        entries.first().copied()
                    })?;
                ("private", Some(entry.clone()))
            }
            Some("group") => {
                let key = group(row.text("canonical_visibility_space_id")?)?;
                let mut entries: Vec<_> = homes
                    .iter()
                    .filter(|(_, (group, _))| group.as_ref() == Some(&key))
                    .map(|(entry, _)| entry)
                    .collect();
                entries.sort();
                let entry = grounds
                    .iter()
                    .map(|ground| &ground.entry)
                    .find(|entry| entries.contains(entry))
                    .or(entries.first().copied())?;
                ("group", Some(entry.clone()))
            }
            _ => return None,
        };
        Some(Subject {
            kind,
            person,
            space,
            visibility,
            visible_in,
        })
    }

    async fn add_fact(
        &mut self,
        db: &mut SqliteConnection,
        row: &Row,
        number: i64,
        (rows, receipts, homes): (&[Row], &HashMap<i64, i64>, &Homes),
        given: &Value,
    ) -> Result<bool> {
        let Some(grounds) = self.grounds(rows, receipts).await? else {
            self.leave(
                "memory_facts",
                "left_out_its_source_has_no_conversation_here",
                number,
            );
            return Ok(false);
        };
        let Some(subject) = self.subject(row, &grounds, homes) else {
            self.leave(
                "memory_facts",
                "left_out_its_person_or_group_is_not_here",
                number,
            );
            return Ok(false);
        };
        // A memory rests on something said here. One without any evidence is not shown by the Host.
        let Some(home) = grounds.first().map(|ground| ground.entry.clone()) else {
            self.leave("memory_facts", "left_out_no_evidence", number);
            return Ok(false);
        };
        let status = row.string("status");
        let live = status == "active";
        let revision = if status == "invalidated" { 2 } else { 1 };
        let origin = format!("python-upgrade:memory:{number}");
        let execution = self.execution(db, &origin, &home).await?;
        for ground in &grounds {
            self.depend(db, &execution, ground).await?;
        }
        let id = crate::identity::new_id(db).await?;
        // The number stays unless the Host has given it to a memory of its own since.
        let here: i64 = sqlx::query_scalar(
            "INSERT INTO memory_facts(number,id,kind,person,space,visibility,visibility_entry,fact_key,created_execution,revision,status,title,prompt_before_title)
             VALUES(CASE WHEN EXISTS(SELECT 1 FROM memory_facts WHERE number=?1) THEN NULL ELSE ?1 END,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13) RETURNING number",
        )
        .bind(number)
        .bind(&id)
        .bind(&subject.kind)
        .bind(&subject.person)
        .bind(&subject.space)
        .bind(subject.visibility)
        .bind(&subject.visible_in)
        .bind(row.string("memory_key"))
        .bind(&execution)
        .bind(revision)
        .bind(if live { "active" } else { "retracted" })
        .bind(row.text("title"))
        .bind(row.0.get("prompt_before_title").and_then(Value::as_str))
        .fetch_one(&mut *db)
        .await?;
        if here != number {
            self.leave(
                "memory_facts",
                "also_got_a_new_number",
                format!("{number}->{here}"),
            );
        }
        self.details(db, row, &id).await?;
        let created = row.time("created_at").and_then(stamp);
        for at in 1..=revision {
            // A retraction is a revision without words.
            sqlx::query("INSERT INTO memory_versions(fact,revision,body,confidence,execution,created_at) VALUES(?,?,?,?,?,coalesce(?,CURRENT_TIMESTAMP))")
                .bind(&id)
                .bind(at)
                .bind((at == 1).then(|| row.string("content")))
                .bind(row.0.get("confidence").and_then(Value::as_f64))
                .bind(&execution)
                .bind(if at == 1 { created.clone() } else { row.time("updated_at").and_then(stamp) })
                .execute(&mut *db)
                .await?;
        }
        for ground in &grounds {
            self.evidence(db, &id, &execution, ground).await?;
        }
        if let Some(authority) = authority(row) {
            sqlx::query("INSERT INTO memory_attributions(fact,authority) VALUES(?,?)")
                .bind(&id)
                .bind(authority)
                .execute(&mut *db)
                .await?;
        }
        self.contest(db, row, &id).await?;
        if live {
            self.quiet(db, row, &id, revision).await?;
        }
        self.facts.insert(number, (id.clone(), here));
        self.remember("memory_facts", &number.to_string(), &id, given);
        self.count("memory_facts", "added");
        Ok(true)
    }

    async fn details(&mut self, db: &mut SqliteConnection, row: &Row, id: &str) -> Result<()> {
        sqlx::query(
            "INSERT INTO extract_fact_details(fact,category,kind,importance,temporal_mode,valid_from,valid_until) VALUES(?,?,?,?,?,?,?)
             ON CONFLICT(fact) DO UPDATE SET category=excluded.category,kind=excluded.kind,importance=excluded.importance,
             temporal_mode=excluded.temporal_mode,valid_from=excluded.valid_from,valid_until=excluded.valid_until",
        )
        .bind(id)
        .bind(row.text("category"))
        .bind(row.text("kind"))
        .bind(row.number("importance"))
        .bind(if row.text("valid_until").is_some() { "temporary" } else { "persistent" })
        .bind(row.time("valid_from").and_then(moment))
        .bind(row.time("valid_until").and_then(moment))
        .execute(db)
        .await?;
        Ok(())
    }

    /// Nothing starts because a memory was taken over: no vector is bought for it, and an episode that
    /// Python Yuki had or had not read yet is not read again.
    async fn quiet(
        &mut self,
        db: &mut SqliteConnection,
        row: &Row,
        id: &str,
        revision: i64,
    ) -> Result<()> {
        sqlx::query("INSERT INTO upgrade_vector_holds(fact,revision) VALUES(?1,?2) ON CONFLICT(fact) DO UPDATE SET revision=?2")
            .bind(id)
            .bind(revision)
            .execute(&mut *db)
            .await?;
        if row.string("kind") == "episode" {
            sqlx::query("INSERT INTO memory_distill_results(review,episode,episode_revision,fact,revision) VALUES('python-upgrade:'||?1||':'||?2,?1,?2,?1,?2)")
                .bind(id)
                .bind(revision)
                .execute(&mut *db)
                .await?;
        }
        Ok(())
    }

    async fn contest(&mut self, db: &mut SqliteConnection, row: &Row, id: &str) -> Result<()> {
        let role = match (
            row.string("status").as_str(),
            row.string("conflict_state").as_str(),
        ) {
            ("contested", _) => "alternative",
            ("active", "contested") => "original",
            _ => return Ok(()),
        };
        sqlx::query("INSERT OR REPLACE INTO memory_conflict_flags(fact,role) VALUES(?,?)")
            .bind(id)
            .bind(role)
            .execute(db)
            .await?;
        Ok(())
    }

    async fn evidence(
        &mut self,
        db: &mut SqliteConnection,
        fact: &str,
        execution: &str,
        ground: &Ground,
    ) -> Result<()> {
        let mut proof = None;
        if let Some(event) = ground.event
            && !ground.quote.trim().is_empty()
        {
            proof = evidence::find_quote(db, event, &ground.quote).await?;
        }
        let (kind, key, version, event) = match (ground.event, &proof) {
            (Some(event), Some(proof)) => (
                "event",
                event.to_string(),
                proof.version.clone(),
                Some(event),
            ),
            // The words are not in the message as it stands here. The row still says who and where; it is
            // never offered as a quotation, because its version matches nothing.
            (Some(event), None) => (
                "event",
                event.to_string(),
                hash(&json!(["python-upgrade", ground.key])),
                Some(event),
            ),
            (None, _) => (
                "tool",
                place_key(execution, &ground.key),
                hash(&json!(["python-upgrade", ground.key])),
                None,
            ),
        };
        let what = match (&proof, ground.event) {
            (Some(_), _) => "taken_over",
            (None, Some(_)) => "taken_over_words_not_found_in_the_message",
            (None, None) => "taken_over_as_a_place_only",
        };
        sqlx::query(
            "INSERT OR IGNORE INTO memory_evidence(fact,kind,source_key,source_version,entry,author,event,quote,attribution,relation)
             VALUES(?,?,?,?,?,?,?,?,?,?)",
        )
        .bind(fact)
        .bind(kind)
        .bind(key)
        .bind(version)
        .bind(&ground.entry)
        .bind(&ground.author)
        .bind(event)
        .bind(event.map(|_| &ground.quote))
        .bind(ground.explicit)
        .bind(ground.group.then_some("group_statement"))
        .execute(db)
        .await?;
        self.count("memory_evidence", what);
        Ok(())
    }

    /// A memory only the previous image changed becomes a new revision here.
    async fn revise(
        &mut self,
        db: &mut SqliteConnection,
        row: &Row,
        number: i64,
        target: &str,
    ) -> Result<()> {
        let (here, revision, execution, body): (i64, i64, String, Option<String>) = sqlx::query_as(
            "SELECT f.number,f.revision,f.created_execution,(SELECT body FROM memory_versions v WHERE v.fact=f.id AND v.revision=f.revision) FROM memory_facts f WHERE f.id=?",
        )
        .bind(target)
        .fetch_one(&mut *db)
        .await?;
        let status = row.string("status");
        let live = status == "active";
        let content = (status != "invalidated").then(|| row.string("content"));
        let next = if content == body {
            revision
        } else {
            revision + 1
        };
        self.details(db, row, target).await?;
        sqlx::query("DELETE FROM memory_conflict_flags WHERE fact=?")
            .bind(target)
            .execute(&mut *db)
            .await?;
        sqlx::query("UPDATE memory_facts SET revision=?,status=?,title=?,fact_key=? WHERE id=?")
            .bind(next)
            .bind(if live { "active" } else { "retracted" })
            .bind(row.text("title"))
            .bind(row.string("memory_key"))
            .bind(target)
            .execute(&mut *db)
            .await?;
        if next != revision {
            sqlx::query("INSERT INTO memory_versions(fact,revision,body,confidence,execution,created_at) VALUES(?,?,?,?,?,coalesce(?,CURRENT_TIMESTAMP))")
                .bind(target)
                .bind(next)
                .bind(content)
                .bind(row.0.get("confidence").and_then(Value::as_f64))
                .bind(execution)
                .bind(row.time("updated_at").and_then(stamp))
                .execute(&mut *db)
                .await?;
        }
        self.contest(db, row, target).await?;
        if live && next != revision {
            self.quiet(db, row, target, next).await?;
        }
        self.facts.insert(number, (target.to_owned(), here));
        Ok(())
    }

    /// A correction points at what it replaced.
    async fn successor(
        &mut self,
        db: &mut SqliteConnection,
        new: i64,
        old: i64,
        authority: Option<&'static str>,
    ) -> Result<()> {
        let (Some((new_id, _)), Some((old_id, _))) =
            (self.facts.get(&new).cloned(), self.facts.get(&old).cloned())
        else {
            self.leave(
                "memory_facts",
                "also_replaces_one_that_is_not_there",
                format!("{new}->{old}"),
            );
            return Ok(());
        };
        let retired: bool = sqlx::query_scalar(
            "SELECT f.status='retracted' AND NOT EXISTS(SELECT 1 FROM memory_attributions WHERE supersedes=f.id)
             AND NOT EXISTS(SELECT 1 FROM memory_equivalences WHERE source=f.id)
             AND NOT EXISTS(SELECT 1 FROM memory_conflict_flags WHERE fact=f.id) FROM memory_facts f WHERE f.id=?",
        )
        .bind(&old_id)
        .fetch_one(&mut *db)
        .await?;
        if !retired || new_id == old_id {
            return Ok(());
        }
        if authority.is_some() {
            sqlx::query(
                "UPDATE memory_attributions SET supersedes=? WHERE fact=? AND supersedes IS NULL",
            )
            .bind(&old_id)
            .bind(&new_id)
            .execute(&mut *db)
            .await?;
        } else {
            sqlx::query(
                "INSERT INTO memory_equivalences(source,target,source_revision,target_revision,execution,operation)
                 SELECT o.id,n.id,o.revision,n.revision,o.created_execution,'python-upgrade:'||n.number FROM memory_facts o,memory_facts n WHERE o.id=? AND n.id=?",
            )
            .bind(&old_id)
            .bind(&new_id)
            .execute(&mut *db)
            .await?;
        }
        self.count("memory_facts", "also_linked_to_the_one_it_replaced");
        Ok(())
    }

    /// The numbers of a list as they are here. None when one of them was not taken over.
    fn numbers(&self, list: &Value) -> Option<Vec<i64>> {
        list.as_array()?
            .iter()
            .map(|number| self.facts.get(&number.as_i64()?).map(|fact| fact.1))
            .collect()
    }
    /// The same, without the ones that are not here.
    fn present(&self, list: &Value) -> Vec<i64> {
        list.as_array()
            .into_iter()
            .flatten()
            .filter_map(|number| self.facts.get(&number.as_i64()?).map(|fact| fact.1))
            .collect()
    }
    /// A sentence written from memories stays only when all of them are here: it may repeat their words.
    fn sentences(&self, raw: Option<Value>, topics: bool) -> Value {
        json!(
            raw.as_ref()
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
                .filter_map(|item| {
                    let numbers = self.numbers(&item["fact_ids"])?;
                    if numbers.is_empty() || !item["text"].is_string() {
                        return None;
                    }
                    let mut kept = json!({"text":item["text"],"fact_ids":numbers});
                    if !topics {
                        kept["section"] = item["section"].clone();
                    }
                    Some(kept)
                })
                .collect::<Vec<_>>()
        )
    }
    fn impressions(&self, raw: &Value) -> Vec<Value> {
        raw.as_array()
            .into_iter()
            .flatten()
            .filter_map(|item| {
                let mut item = item.clone();
                item["fact_id"] = json!(self.facts.get(&item["fact_id"].as_i64()?)?.1);
                Some(item)
            })
            .collect()
    }
    fn through(&self, number: Option<i64>) -> i64 {
        let number = number.unwrap_or(0);
        if self.fresh {
            return number;
        }
        self.facts
            .iter()
            .filter(|(source, _)| **source <= number)
            .map(|(_, (_, here))| *here)
            .max()
            .unwrap_or(0)
    }

    /// Whether to write a row Dream or the owner keeps. Dream's own later choice here stands; two
    /// different choices by an owner stop the upgrade.
    async fn layer(
        &mut self,
        db: &mut SqliteConnection,
        table: &'static str,
        source: &str,
        target: &str,
        given: &Value,
        owner: bool,
    ) -> Result<bool> {
        let before = self.conflicts.len();
        let step = self
            .step(db, table, source, given, || format!("{table} of {target}"))
            .await?;
        if self.conflicts.len() > before && !owner {
            self.conflicts.truncate(before);
            self.count(table, "kept_what_this_store_chose_since");
            return Ok(false);
        }
        Ok(match step {
            Step::Insert => {
                let here = super::held(db, table, target).await?.is_some();
                self.count(
                    table,
                    if here {
                        "kept_what_this_store_chose_since"
                    } else {
                        "added"
                    },
                );
                !here
            }
            Step::Follow(_) => {
                self.count(table, "updated");
                true
            }
            Step::Keep(_) => {
                self.count(table, "unchanged");
                false
            }
            Step::Gone => {
                self.count(table, "erased_here");
                false
            }
        })
    }

    pub(super) async fn layers(&mut self, db: &mut SqliteConnection) -> Result<()> {
        let at = stamp(super::now()).ok_or_else(|| crate::refused("the clock cannot be read"))?;
        self.published(db).await?;
        for row in self.rows("memory_resident_sets", "ORDER BY id").await? {
            let space = match row.string("owner_kind").as_str() {
                "self" => None,
                _ => match self.only_group(&row, "owner_space_id") {
                    Some(space) => Some(space),
                    None => {
                        self.leave(
                            "memory_resident_sets",
                            "left_out_group_unknown",
                            row.key("id"),
                        );
                        continue;
                    }
                },
            };
            let kind = if space.is_some() { "space" } else { "self" };
            let target = format!("{kind}:{}", space.as_deref().unwrap_or_default());
            let list = row.json("fact_ids_json").unwrap_or(json!([]));
            let source = row.string("source");
            let given = json!([list, source]);
            if !self
                .layer(
                    db,
                    "memory_resident_sets",
                    &target,
                    &target,
                    &given,
                    source == "owner",
                )
                .await?
            {
                continue;
            }
            sqlx::query("DELETE FROM memory_resident_sets WHERE owner_kind=? AND owner_space IS ?")
                .bind(kind)
                .bind(&space)
                .execute(&mut *db)
                .await?;
            sqlx::query("INSERT INTO memory_resident_sets(owner_kind,owner_space,fact_numbers,source,considered_through,revision,selected_at,created_at,updated_at,prompt_before) VALUES(?,?,?,?,?,?,?,?,?,?)")
                .bind(kind)
                .bind(&space)
                .bind(json!(self.present(&list)).to_string())
                .bind(&source)
                .bind(self.through(row.number("considered_through_fact_id")))
                .bind(row.number("revision").unwrap_or(1))
                .bind(row.time("selected_at").and_then(stamp))
                .bind(row.time("created_at").and_then(stamp).unwrap_or_else(|| at.clone()))
                .bind(row.time("updated_at").and_then(stamp).unwrap_or_else(|| at.clone()))
                .bind(row.json("prompt_before_json").map(|list| json!(self.present(&list)).to_string()))
                .execute(&mut *db)
                .await?;
            self.remember("memory_resident_sets", &target, &target, &given);
        }
        self.episodes(db, &at).await?;
        self.profiles(db, &at).await?;
        self.members(db, &at).await
    }

    fn only_group(&self, row: &Row, name: &str) -> Option<String> {
        match self.spaces.get(row.text(name)?).map(Vec::as_slice) {
            Some([only]) => Some(only.clone()),
            _ => None,
        }
    }

    async fn episodes(&mut self, db: &mut SqliteConnection, at: &str) -> Result<()> {
        for row in self.rows("memory_episode_indexes", "ORDER BY id").await? {
            let kind = row.string("owner_kind");
            let owner = if kind == "private" {
                let person = row.string("owner_person_id");
                if self.withheld.contains(&person) {
                    self.count("memory_episode_indexes", "withheld_forgotten_here");
                    continue;
                }
                self.persons.get(&person).cloned()
            } else {
                self.only_group(&row, "owner_space_id")
            };
            let Some(owner) = owner else {
                self.leave(
                    "memory_episode_indexes",
                    "left_out_group_unknown",
                    row.key("id"),
                );
                continue;
            };
            let target = format!("{kind}:{owner}");
            let recent = row.json("recent_fact_ids_json").unwrap_or(json!([]));
            let memorable = row.json("memorable_json").unwrap_or(json!([]));
            let given = json!([recent, memorable, row.is("locked")]);
            if !self
                .layer(
                    db,
                    "memory_episode_indexes",
                    &target,
                    &target,
                    &given,
                    row.is("locked"),
                )
                .await?
            {
                continue;
            }
            // "null": the row was made after the last publication, so no prompt shows it yet.
            let before = row.json("prompt_before_json").map(|saved| {
                if saved.is_null() {
                    return saved;
                }
                json!({"window":self.present(&saved["window"]),"memorable":self.impressions(&saved["memorable"]),
                    "months":saved["months"],"through":self.through(saved["through_fact_id"].as_i64()),"as_of":saved["as_of"]})
            });
            sqlx::query("DELETE FROM memory_episode_indexes WHERE owner_kind=? AND owner_id=?")
                .bind(&kind)
                .bind(&owner)
                .execute(&mut *db)
                .await?;
            sqlx::query("INSERT INTO memory_episode_indexes(owner_kind,owner_id,recent,memorable,months,through,locked,revision,as_of,created_at,updated_at,prompt_before) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)")
                .bind(&kind)
                .bind(&owner)
                .bind(json!(self.present(&recent)).to_string())
                .bind(json!(self.impressions(&memorable)).to_string())
                .bind(row.json("month_counts_json").unwrap_or(json!({})).to_string())
                .bind(self.through(row.number("through_fact_id")))
                .bind(row.is("locked"))
                .bind(row.number("revision").unwrap_or(1))
                .bind(row.time("as_of").and_then(stamp))
                .bind(row.time("created_at").and_then(stamp).unwrap_or_else(|| at.into()))
                .bind(row.time("updated_at").and_then(stamp).unwrap_or_else(|| at.into()))
                .bind(before.map(|saved| saved.to_string()))
                .execute(&mut *db)
                .await?;
            self.remember("memory_episode_indexes", &target, &target, &given);
        }
        Ok(())
    }

    async fn profiles(&mut self, db: &mut SqliteConnection, at: &str) -> Result<()> {
        let mut versions = HashMap::<i64, Vec<Row>>::new();
        for row in self
            .rows("memory_profile_versions", "ORDER BY profile_id,version")
            .await?
        {
            versions
                .entry(row.number("profile_id").unwrap_or(0))
                .or_default()
                .push(row);
        }
        for row in self.rows("memory_profiles", "ORDER BY id").await? {
            let written = versions
                .remove(&row.number("id").unwrap_or(0))
                .unwrap_or_default();
            let person = row.string("person_id");
            let count = |run: &mut Self, what: &'static str| {
                for _ in &written {
                    run.count("memory_profile_versions", what);
                }
            };
            if self.withheld.contains(&person) {
                self.count("memory_profiles", "withheld_forgotten_here");
                count(self, "withheld_forgotten_here");
                continue;
            }
            let Some(person) = self.persons.get(&person).cloned() else {
                continue;
            };
            let audience = row.string("audience");
            let target = format!("{person}:{audience}");
            let given = json!([row.number("current_version"), row.is("locked")]);
            if !self
                .layer(
                    db,
                    "memory_profiles",
                    &target,
                    &target,
                    &given,
                    row.is("locked"),
                )
                .await?
            {
                count(self, "with_their_profile");
                continue;
            }
            for statement in [
                "DELETE FROM memory_profile_versions WHERE person=? AND audience=?",
                "DELETE FROM memory_profiles WHERE person=? AND audience=?",
            ] {
                sqlx::query(statement)
                    .bind(&person)
                    .bind(&audience)
                    .execute(&mut *db)
                    .await?;
            }
            sqlx::query("INSERT INTO memory_profiles(person,audience,version,prompt_before_version,signature,attempted_at,locked,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)")
                .bind(&person)
                .bind(&audience)
                .bind(row.number("current_version").unwrap_or(0))
                .bind(row.number("prompt_before_version"))
                .bind(row.text("considered_signature").filter(|signature| signature.len() == 64))
                .bind(row.time("attempted_at").and_then(stamp))
                .bind(row.is("locked"))
                .bind(row.time("created_at").and_then(stamp).unwrap_or_else(|| at.into()))
                .bind(row.time("updated_at").and_then(stamp).unwrap_or_else(|| at.into()))
                .execute(&mut *db)
                .await?;
            for version in &written {
                let entries = self.sentences(version.json("entries_json"), false);
                let topics = self.sentences(version.json("topics_json"), true);
                sqlx::query("INSERT INTO memory_profile_versions(person,audience,version,entries,topics,source,reason,created_at) VALUES(?,?,?,?,?,?,?,?)")
                    .bind(&person)
                    .bind(&audience)
                    .bind(version.number("version"))
                    .bind(entries.to_string())
                    .bind(topics.to_string())
                    .bind(version.string("source"))
                    .bind(version.text("reason").unwrap_or("python-upgrade"))
                    .bind(version.time("created_at").and_then(stamp).unwrap_or_else(|| at.into()))
                    .execute(&mut *db)
                    .await?;
                self.count("memory_profile_versions", "taken_over");
            }
            self.remember("memory_profiles", &target, &target, &given);
        }
        Ok(())
    }

    /// The people a group's prompt introduces. Only where the Host has not chosen yet.
    async fn members(&mut self, db: &mut SqliteConnection, at: &str) -> Result<()> {
        let taken: HashSet<String> = sqlx::query_scalar(
            "SELECT space FROM memory_space_members UNION SELECT space FROM memory_prompt_members",
        )
        .fetch_all(&mut *db)
        .await?
        .into_iter()
        .collect();
        for row in self
            .rows("memory_space_members", "ORDER BY space_id,position")
            .await?
        {
            let person = row.string("person_id");
            if self.withheld.contains(&person) {
                self.count("memory_space_members", "withheld_forgotten_here");
                continue;
            }
            let (Some(space), Some(person)) = (
                self.only_group(&row, "space_id"),
                self.persons.get(&person).cloned(),
            ) else {
                self.leave(
                    "memory_space_members",
                    "left_out_group_unknown",
                    row.string("space_id"),
                );
                continue;
            };
            if taken.contains(&space) {
                self.count("memory_space_members", "kept_what_this_store_chose_since");
                continue;
            }
            sqlx::query("INSERT OR IGNORE INTO memory_space_members(space,position,person,source,updated_at) VALUES(?,?,?,?,?)")
                .bind(space)
                .bind(row.number("position"))
                .bind(person)
                .bind(row.string("source"))
                .bind(row.time("updated_at").and_then(stamp).unwrap_or_else(|| at.into()))
                .execute(&mut *db)
                .await?;
            self.count("memory_space_members", "taken_over");
        }
        for row in self
            .rows("memory_prompt_members", "ORDER BY space_id")
            .await?
        {
            let Some(space) = self
                .only_group(&row, "space_id")
                .filter(|space| !taken.contains(space))
            else {
                self.count("memory_prompt_members", "kept_what_this_store_chose_since");
                continue;
            };
            let people: Vec<String> = row
                .json("person_ids_json")
                .as_ref()
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
                .filter_map(|id| id.as_str())
                .filter(|id| !self.withheld.contains(*id))
                .filter_map(|id| self.persons.get(id).cloned())
                .collect();
            sqlx::query("INSERT INTO memory_prompt_members(space,person_ids) VALUES(?,?)")
                .bind(space)
                .bind(json!(people).to_string())
                .execute(&mut *db)
                .await?;
            self.count("memory_prompt_members", "taken_over");
        }
        Ok(())
    }

    /// Prompts show what the last Dream published. That one ran in the previous image: what it had
    /// published counts as published here, and what changed after it waits for the next one.
    async fn published(&mut self, db: &mut SqliteConnection) -> Result<()> {
        for run in self.rows("memory_dream_runs", "").await? {
            self.count("memory_dream_runs", "the_last_published_one_is_taken_over");
            // A night the previous image ran, or began, is not run and paid for again.
            if let Some(slot) = run.text("scheduled_slot") {
                let id = crate::identity::new_id(db).await?;
                sqlx::query("INSERT INTO memory_upkeep_runs(id,plugin,kind,slot,state,phase,completed_at) VALUES(?,'python-upgrade','dream',?,'completed','finish',CURRENT_TIMESTAMP) ON CONFLICT DO NOTHING")
                    .bind(id)
                    .bind(slot)
                    .execute(&mut *db)
                    .await?;
            }
        }
        let any: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM memory_dream_runs)")
            .fetch_one(&mut *db)
            .await?;
        if any {
            return Ok(());
        }
        let marks = self.has("memory_dream_runs", "published_state_event_id");
        let rows = self
            .rows(
                "memory_dream_runs",
                if marks {
                    "WHERE published_state_event_id IS NOT NULL ORDER BY published_state_event_id DESC,id DESC LIMIT 1"
                } else {
                    // Before that mark, a finished run showed everything at once.
                    "WHERE status IN('completed','partial_failed') ORDER BY id DESC LIMIT 1"
                },
            )
            .await?;
        let Some(run) = rows.first() else {
            return Ok(());
        };
        let snapshot = self.through(run.number("snapshot_max_fact_id"));
        let done = run
            .time("published_at")
            .or(run.time("completed_at"))
            .or(run.time("updated_at"))
            .and_then(stamp)
            .ok_or_else(|| crate::refused("memory_dream_runs has no time"))?;
        let state: i64 =
            sqlx::query_scalar("SELECT coalesce(max(id),0) FROM memory_fact_state_events")
                .fetch_one(&mut *db)
                .await?;
        let id = crate::identity::new_id(db).await?;
        sqlx::query("INSERT INTO memory_dream_runs(id,snapshot,floor,mark,status,started_at,completed_at,published_state_event_id,published_at) VALUES(?1,?2,?2,?2,'completed',?3,?3,?4,?3)")
            .bind(&id)
            .bind(snapshot)
            .bind(&done)
            .bind(state)
            .execute(&mut *db)
            .await?;
        let Some(mark) = run.number("published_state_event_id") else {
            return Ok(());
        };
        let mut seen = HashSet::new();
        for row in self
            .rows(
                "memory_fact_state_events",
                &format!("WHERE id>{mark} ORDER BY id"),
            )
            .await?
        {
            let Some(number) = row.number("fact_id").filter(|number| seen.insert(*number)) else {
                continue;
            };
            let Some((fact, _)) = self.facts.get(&number) else {
                continue;
            };
            let active = row.string("from_status") == "active"
                && row.string("from_conflict_state") != "contested";
            sqlx::query("INSERT INTO memory_fact_state_events(fact,revision,was_active) SELECT id,revision,? FROM memory_facts WHERE id=?")
                .bind(active)
                .bind(fact)
                .execute(&mut *db)
                .await?;
        }
        Ok(())
    }
}

/// The key of evidence that is only a place: no operation has this name, so nothing can be quoted from it.
fn place_key(execution: &str, evidence: &str) -> String {
    json!([execution, format!("python-evidence:{evidence}")]).to_string()
}

/// The message an evidence row goes back to: its own, or the one that led to a tool's result.
fn source_event(row: &Row, receipts: &HashMap<i64, i64>) -> Option<i64> {
    row.number("event_id")
        .or_else(|| receipts.get(&row.number("tool_receipt_id")?).copied())
}
