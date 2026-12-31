//! Memories with their evidence, and what Dream and the owner made of them.
use super::{Fact, Import, Names, Row, may_stay, stamp};
use crate::{
    Result,
    memory::{evidence, scope::hash},
};
use chrono::{DateTime, SecondsFormat, Utc};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::collections::{BTreeMap, HashMap, HashSet};

/// How many memories are read at a time, each with its evidence.
const PAGE: i64 = 500;

/// What a memory rests on: a message here, or what a tool made of some.
struct Ground {
    /// The message a person said it in; none when Yuki or a tool did.
    event: Option<i64>,
    /// Every message its words can be from: the one it names, and all that a tool read.
    events: Vec<i64>,
    /// Yuki's own thought about that message, in her words.
    reflected: bool,
    place: u32,
    author: Option<String>,
    quote: String,
    explicit: Option<&'static str>,
    group: bool,
    key: String,
}
/// What a tool answered: the message that made Yuki ask it, whose conversation that was, and every message
/// the answer was made from.
struct Receipt {
    trigger: i64,
    person: Option<String>,
    space: Option<String>,
    events: Vec<i64>,
}
/// None when a receipt cannot be read, or says of no message that it was the trigger.
type Receipts = HashMap<i64, Option<Receipt>>;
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
        let receipts = self.receipts().await?;
        let mut successors = Vec::new();
        let mut after = 0;
        loop {
            let facts = self
                .rows(
                    "memory_facts",
                    &format!("WHERE id>{after} ORDER BY id LIMIT {PAGE}"),
                )
                .await?;
            let Some(last) = facts.last().and_then(|row| row.number("id")) else {
                break;
            };
            let mut evidence = BTreeMap::<i64, Vec<Row>>::new();
            for row in self
                .rows(
                    "memory_evidence",
                    &format!("WHERE fact_id>{after} AND fact_id<={last} ORDER BY id"),
                )
                .await?
            {
                evidence
                    .entry(row.number("fact_id").unwrap_or(0))
                    .or_default()
                    .push(row);
            }
            after = last;
            for row in &facts {
                let number = row
                    .number("id")
                    .ok_or_else(|| crate::refused("memory_facts.id cannot be read"))?;
                let rows = evidence.remove(&number).unwrap_or_default();
                match self.admit_fact(row, &rows, &receipts) {
                    Ok((grounds, subject, from)) => {
                        let names = self.names(&from);
                        let words = self.stands(db, row, &grounds, &names).await?;
                        self.add_fact(db, row, number, &grounds, subject, (&from, names), words)
                            .await?;
                        if let Some(old) = row.number("supersedes_id") {
                            successors.push((number, old, authority(row)));
                        }
                    }
                    Err(why) => {
                        self.leave("memory_facts", why, number);
                        for _ in &rows {
                            self.count("memory_evidence", "left_out_with_their_memory");
                        }
                    }
                }
            }
        }
        for (new, old, authority) in successors {
            self.successor(db, new, old, authority).await?;
        }
        Ok(())
    }

    async fn receipts(&mut self) -> Result<Receipts> {
        let mut found = HashMap::new();
        if !self.has("memory_tool_receipts", "id") {
            return Ok(found);
        }
        let listed = if self.has("memory_tool_receipts", "source_event_ids_json") {
            "source_event_ids_json"
        } else {
            "'[]'"
        };
        // The receipt, its trigger, the person or group it is for, and what else was read.
        type Line = (
            i64,
            Option<i64>,
            Option<String>,
            Option<String>,
            Option<String>,
        );
        let rows: Vec<Line> = sqlx::query_as(&format!(
            "SELECT id,trigger_event_id,canonical_person_id,canonical_space_id,{listed} FROM memory_tool_receipts"
        ))
        .fetch_all(&mut self.source)
        .await?;
        for (id, trigger, person, space, listed) in rows {
            let listed = serde_json::from_str::<Vec<i64>>(listed.as_deref().unwrap_or("[]")).ok();
            let receipt = trigger.zip(listed).map(|(trigger, mut events)| {
                events.push(trigger);
                events.sort_unstable();
                events.dedup();
                Receipt {
                    trigger,
                    person,
                    space,
                    events,
                }
            });
            found.insert(id, receipt);
        }
        Ok(found)
    }

    /// Whether a memory may come: it was not under review, and every message it was made from is here.
    /// One that lost a source stays behind whole, because its words may be that source's.
    fn admit_fact(
        &self,
        row: &Row,
        rows: &[Row],
        receipts: &Receipts,
    ) -> std::result::Result<(Vec<Ground>, Subject, Vec<i64>), &'static str> {
        if row.string("review_state") == "quarantined" {
            return Err("left_out_under_review_there");
        }
        // A memory rests on something said here. One without any evidence is not shown by the Host.
        if rows.is_empty() {
            return Err("left_out_no_evidence");
        }
        let mut grounds = Vec::new();
        let mut from = Vec::new();
        for row in rows {
            const GONE: &str = "left_out_a_source_is_not_here";
            let direct = row.number("event_id");
            let receipt = match row.number("tool_receipt_id") {
                Some(id) => Some(receipts.get(&id).and_then(Option::as_ref).ok_or(GONE)?),
                None => None,
            };
            let mut events = receipt.map_or_else(Vec::new, |receipt| receipt.events.clone());
            events.extend(direct);
            if !self.sources(&events) {
                return Err(GONE);
            }
            // Where it was learnt is where Yuki was asked, whatever the tool read somewhere else.
            let place = direct
                .or(receipt.map(|receipt| receipt.trigger))
                .ok_or(GONE)?;
            let said = self.said[&place];
            if receipt.is_some_and(|receipt| !self.asked_there(receipt)) {
                return Err("left_out_its_tool_ran_for_somebody_else");
            }
            grounds.push(Ground {
                event: direct.filter(|_| said.person.is_some()),
                events: events.clone(),
                reflected: row.string("relation") == "agent_reflection",
                place: said.place,
                author: self.speaker(said).map(str::to_owned),
                quote: row.string("excerpt"),
                explicit: match row.string("authority").as_str() {
                    "explicit" => Some("explicit"),
                    "third_party" => Some("third_party"),
                    _ => None,
                },
                group: row.string("relation") == "group_statement",
                key: row.key("id"),
            });
            for event in events {
                let said = self.said[&event];
                from.push(event);
                from.extend(said.cause);
                from.extend(said.answered);
            }
        }
        from.sort_unstable();
        from.dedup();
        let subject = self
            .subject(row, &grounds)
            .ok_or("left_out_its_person_or_group_is_not_here")?;
        Ok((grounds, subject, from))
    }

    /// Whether a tool's receipt was written for the person or group of the message that triggered it.
    fn asked_there(&self, receipt: &Receipt) -> bool {
        let place = self.place(self.said[&receipt.trigger]);
        match (&receipt.person, &receipt.space, &place.group) {
            (Some(person), None, None) => place
                .person
                .as_deref()
                .is_some_and(|owner| self.same(owner, person)),
            (None, Some(space), Some(group)) => self
                .spaces
                .get(space)
                .is_some_and(|groups| groups.contains(group)),
            _ => false,
        }
    }

    /// Whether the words of a memory may come with it. Withdrawn or expired ones do not, and where somebody was
    /// taken out of a message, neither do words that are not proven to be still in it. A quotation that is
    /// not found anywhere else costs only the quotation.
    async fn stands(
        &mut self,
        db: &mut SqliteConnection,
        row: &Row,
        grounds: &[Ground],
        names: &Names,
    ) -> Result<bool> {
        if row.string("status") == "invalidated" {
            return Ok(false);
        }
        if row.text("valid_until").is_some()
            && row
                .time("valid_until")
                .is_none_or(|until| until <= super::now())
        {
            self.count("memory_facts", "also_had_expired");
            return Ok(false);
        }
        for ground in grounds {
            if !ground.events.iter().any(|event| self.cut.contains(event)) {
                continue;
            }
            let mut proven = false;
            for event in &ground.events {
                proven |=
                    evidence::quoted_before(db, *event, &ground.quote, self.character.as_deref())
                        .await?
                        .is_some();
            }
            if !proven {
                self.count(
                    "memory_facts",
                    "also_kept_no_word_its_quotation_left_with_somebody_forgotten",
                );
                return Ok(false);
            }
        }
        let words = ["title", "prompt_before_title", "content"].map(|name| row.string(name));
        if !words.iter().all(|words| may_stay(names, words)) {
            self.count("memory_facts", "also_named_somebody_who_was_forgotten");
            return Ok(false);
        }
        Ok(true)
    }

    /// Who a memory is about and who may see it. None when this store has no such place.
    fn subject(&self, row: &Row, grounds: &[Ground]) -> Option<Subject> {
        let kind = row.string("scope_type");
        let person = match row.text("canonical_subject_person_id") {
            Some(person) => Some(self.roots.get_key_value(person)?.0.clone()),
            None => None,
        };
        // A space reached over several groups is several groups here; the evidence says which.
        let group = |space: &str| {
            let keys = self.spaces.get(space)?;
            if let [only] = keys.as_slice() {
                return Some(only.clone());
            }
            let seen: HashSet<_> = grounds
                .iter()
                .filter_map(|ground| self.places[ground.place as usize].group.as_ref())
                .filter(|key| keys.contains(key))
                .collect();
            let mut seen = seen.into_iter();
            match (seen.next(), seen.next()) {
                (Some(only), None) => Some(only.clone()),
                _ => None,
            }
        };
        let space = match row.text("canonical_subject_space_id") {
            Some(space) => Some(group(space)?),
            None => None,
        };
        // A conversation of that audience: the one it was learnt in, or any other.
        let entry = |fits: &dyn Fn(&super::Place) -> bool| {
            grounds
                .iter()
                .map(|ground| &self.places[ground.place as usize])
                .find(|place| fits(place))
                .or_else(|| self.places.iter().find(|place| fits(place)))
                .map(|place| place.entry.clone())
        };
        let (visibility, visible_in) = match row.text("visibility_type") {
            _ if kind != "self" => ("subject", None),
            Some("global") => ("global", None),
            Some("private") => {
                let person = row.text("canonical_visibility_person_id")?;
                (
                    "private",
                    Some(entry(&|place| {
                        place.group.is_none()
                            && place
                                .person
                                .as_deref()
                                .is_some_and(|owner| self.same(owner, person))
                    })?),
                )
            }
            Some("group") => {
                let key = group(row.text("canonical_visibility_space_id")?)?;
                (
                    "group",
                    Some(entry(&|place| place.group.as_ref() == Some(&key))?),
                )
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

    #[allow(clippy::too_many_arguments)]
    async fn add_fact(
        &mut self,
        db: &mut SqliteConnection,
        row: &Row,
        number: i64,
        grounds: &[Ground],
        subject: Subject,
        (from, names): (&[i64], Names),
        words: bool,
    ) -> Result<()> {
        let status = row.string("status");
        // The Host keeps a retraction, so one whose words may not come stays as one that has none in any
        // version.
        let revision = if words { 1 } else { 2 };
        let origin = format!("python-upgrade:memory:{number}");
        let home = self.places[grounds[0].place as usize].entry.clone();
        // Forgetting the author of any of these messages erases what rests on it.
        let execution = self.execution(db, &origin, &home, from).await?;
        let id = crate::identity::new_id(db).await?;
        sqlx::query(
            "INSERT INTO memory_facts(number,id,kind,person,space,visibility,visibility_entry,fact_key,created_execution,revision,status,title,prompt_before_title)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        )
        .bind(number)
        .bind(&id)
        .bind(&subject.kind)
        .bind(&subject.person)
        .bind(&subject.space)
        .bind(subject.visibility)
        .bind(&subject.visible_in)
        .bind(if !words {
            format!("withdrawn-{number}")
        } else if may_stay(&names, &row.string("memory_key")) {
            row.string("memory_key")
        } else {
            format!("memory-{number}")
        })
        .bind(&execution)
        .bind(revision)
        .bind(if words && status == "active" { "active" } else { "retracted" })
        .bind(row.text("title").filter(|_| words))
        .bind(row.text("prompt_before_title").filter(|_| words))
        .execute(&mut *db)
        .await?;
        self.details(db, row, &id, words, &names).await?;
        for at in 1..=revision {
            let time = if at == 1 { "created_at" } else { "updated_at" };
            sqlx::query("INSERT INTO memory_versions(fact,revision,body,confidence,execution,created_at) VALUES(?,?,?,?,?,coalesce(?,CURRENT_TIMESTAMP))")
                .bind(&id)
                .bind(at)
                .bind(words.then(|| row.string("content")))
                .bind(row.0.get("confidence").and_then(Value::as_f64))
                .bind(&execution)
                .bind(row.time(time).and_then(stamp))
                .execute(&mut *db)
                .await?;
            // Nothing starts because a memory was taken over: no vector is bought for any version,
            // whatever becomes active later.
            sqlx::query("INSERT INTO upgrade_vector_holds(fact,revision) VALUES(?,?)")
                .bind(&id)
                .bind(at)
                .execute(&mut *db)
                .await?;
        }
        let mut whole = true;
        for ground in grounds {
            if words {
                whole &= self.evidence(db, &id, &execution, ground).await?;
            } else {
                self.count("memory_evidence", "left_out_with_a_withdrawn_memory");
            }
        }
        if !whole {
            self.leave(
                "memory_facts",
                "also_lost_a_quotation_no_message_has",
                number,
            );
        }
        if let Some(authority) = authority(row) {
            sqlx::query("INSERT INTO memory_attributions(fact,authority) VALUES(?,?)")
                .bind(&id)
                .bind(authority)
                .execute(&mut *db)
                .await?;
        }
        if words {
            self.contest(db, row, &id).await?;
        }
        if words && row.string("kind") == "episode" {
            // One that Python Yuki had or had not read yet is not read again.
            sqlx::query("INSERT INTO memory_distill_results(review,episode,episode_revision,fact,revision) VALUES('python-upgrade:'||?1||':1',?1,1,?1,1)")
                .bind(&id)
                .execute(&mut *db)
                .await?;
        }
        self.facts.insert(number, Fact { id, names, words });
        self.count(
            "memory_facts",
            if words {
                "added"
            } else {
                "added_without_its_withdrawn_words"
            },
        );
        Ok(())
    }

    async fn details(
        &mut self,
        db: &mut SqliteConnection,
        row: &Row,
        id: &str,
        words: bool,
        names: &Names,
    ) -> Result<()> {
        sqlx::query(
            "INSERT INTO extract_fact_details(fact,category,kind,importance,temporal_mode,valid_from,valid_until) VALUES(?,?,?,?,?,?,?)
             ON CONFLICT(fact) DO UPDATE SET category=excluded.category,kind=excluded.kind,importance=excluded.importance,
             temporal_mode=excluded.temporal_mode,valid_from=excluded.valid_from,valid_until=excluded.valid_until",
        )
        .bind(id)
        .bind(
            row.text("category")
                .filter(|category| words && may_stay(names, category)),
        )
        .bind(row.text("kind"))
        .bind(row.number("importance"))
        .bind(if row.text("valid_until").is_some() { "temporary" } else { "persistent" })
        .bind(row.time("valid_from").and_then(moment))
        .bind(row.time("valid_until").and_then(moment))
        .execute(db)
        .await?;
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
    ) -> Result<bool> {
        let mut proof = None;
        if let Some(event) = ground.event
            && let Some(words) =
                evidence::quoted_before(db, event, &ground.quote, self.character.as_deref()).await?
        {
            proof = evidence::find_quote(db, event, &words).await?;
        }
        let (kind, key, version, event) = match (ground.event, &proof) {
            (Some(event), Some(proof)) => (
                "event",
                event.to_string(),
                proof.version.clone(),
                Some(event),
            ),
            // The words are not in the message as it stands here, so they do not come. The row still says who
            // and where, and its version matches nothing.
            (Some(event), None) => (
                "event",
                event.to_string(),
                hash(&json!(["python-upgrade", ground.key])),
                Some(event),
            ),
            // No operation has this name, so nothing can be quoted from it.
            (None, _) => (
                "tool",
                json!([execution, format!("python-evidence:{}", ground.key)]).to_string(),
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
        .bind(&self.places[ground.place as usize].entry)
        .bind(&ground.author)
        .bind(event)
        .bind(proof.as_ref().map(|proof| &proof.quote))
        .bind(ground.explicit)
        .bind(ground.group.then_some("group_statement"))
        .execute(db)
        .await?;
        self.count("memory_evidence", what);
        Ok(proof.is_some() || ground.event.is_none() || ground.reflected)
    }

    /// A correction points at what it replaced.
    async fn successor(
        &mut self,
        db: &mut SqliteConnection,
        new: i64,
        old: i64,
        authority: Option<&'static str>,
    ) -> Result<()> {
        let (Some(new_id), Some(old_id)) = (
            self.facts.get(&new).map(|fact| fact.id.clone()),
            self.facts.get(&old).map(|fact| fact.id.clone()),
        ) else {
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

    /// Whether a memory is here with its words.
    fn told(&self, number: &Value) -> Option<i64> {
        let number = number.as_i64()?;
        self.facts.get(&number)?.words.then_some(number)
    }
    /// The numbers of a list. None when the words of one of them did not come.
    fn numbers(&self, list: &Value) -> Option<Vec<i64>> {
        list.as_array()?
            .iter()
            .map(|number| self.told(number))
            .collect()
    }
    /// The same, without the ones that are not here.
    fn present(&self, list: &Value) -> Vec<i64> {
        list.as_array()
            .into_iter()
            .flatten()
            .filter_map(|number| self.told(number))
            .collect()
    }
    /// Whoever was taken out of the messages these memories were made from.
    fn names_in<'a>(&self, numbers: impl IntoIterator<Item = &'a i64>) -> Names {
        numbers
            .into_iter()
            .filter_map(|number| self.facts.get(number))
            .flat_map(|fact| fact.names.iter().cloned())
            .collect()
    }
    /// A sentence written from memories stays only when the words of all of them are here: it may repeat
    /// them, and what they were made from. Says too whether one did not stay.
    fn sentences(&self, raw: Option<Value>, topics: bool) -> (Value, bool) {
        let all = match raw {
            Some(Value::Array(all)) => all,
            _ => Vec::new(),
        };
        let kept: Vec<_> = all
            .iter()
            .filter_map(|item| {
                let numbers = self.numbers(&item["fact_ids"])?;
                let text = item["text"].as_str()?;
                if numbers.is_empty() || !may_stay(&self.names_in(&numbers), text) {
                    return None;
                }
                let mut kept = json!({"text":item["text"],"fact_ids":numbers});
                if !topics {
                    kept["section"] = item["section"].clone();
                }
                Some(kept)
            })
            .collect();
        let lost = kept.len() < all.len();
        (json!(kept), lost)
    }
    fn impressions(&self, raw: &Value) -> Vec<Value> {
        raw.as_array()
            .into_iter()
            .flatten()
            .filter_map(|item| {
                let number = self.told(&item["fact_id"])?;
                may_stay(&self.names_in([&number]), &item.to_string()).then(|| item.clone())
            })
            .collect()
    }

    /// Answers with the nights Python Yuki dreamt in, or began to.
    pub(super) async fn layers(&mut self, db: &mut SqliteConnection) -> Result<Vec<String>> {
        let at = stamp(super::now()).ok_or_else(|| crate::refused("the clock cannot be read"))?;
        let nights = self.published(db).await?;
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
            let list = row.json("fact_ids_json").unwrap_or(json!([]));
            sqlx::query("INSERT INTO memory_resident_sets(owner_kind,owner_space,fact_numbers,source,considered_through,revision,selected_at,created_at,updated_at,prompt_before) VALUES(?,?,?,?,?,?,?,?,?,?)")
                .bind(kind)
                .bind(&space)
                .bind(json!(self.present(&list)).to_string())
                .bind(row.string("source"))
                .bind(row.number("considered_through_fact_id").unwrap_or(0))
                .bind(row.number("revision").unwrap_or(1))
                .bind(row.time("selected_at").and_then(stamp))
                .bind(row.time("created_at").and_then(stamp).unwrap_or_else(|| at.clone()))
                .bind(row.time("updated_at").and_then(stamp).unwrap_or_else(|| at.clone()))
                .bind(row.json("prompt_before_json").map(|list| json!(self.present(&list)).to_string()))
                .execute(&mut *db)
                .await?;
            self.count("memory_resident_sets", "added");
        }
        self.episodes(db, &at).await?;
        self.profiles(db, &at).await?;
        self.members(db, &at).await?;
        Ok(nights)
    }

    pub(super) fn only_group(&self, row: &Row, name: &str) -> Option<String> {
        match self.spaces.get(row.text(name)?).map(Vec::as_slice) {
            Some([only]) => Some(only.clone()),
            _ => None,
        }
    }

    async fn episodes(&mut self, db: &mut SqliteConnection, at: &str) -> Result<()> {
        for row in self.rows("memory_episode_indexes", "ORDER BY id").await? {
            let kind = row.string("owner_kind");
            let owner = if kind == "private" {
                row.text("owner_person_id")
                    .filter(|person| self.roots.contains_key(*person))
                    .map(str::to_owned)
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
            let recent = row.json("recent_fact_ids_json").unwrap_or(json!([]));
            let memorable = row.json("memorable_json").unwrap_or(json!([]));
            // "null": the row was made after the last publication, so no prompt shows it yet.
            let before = row.json("prompt_before_json").map(|saved| {
                if saved.is_null() {
                    return saved;
                }
                json!({"window":self.present(&saved["window"]),"memorable":self.impressions(&saved["memorable"]),
                    "months":saved["months"],"through":saved["through_fact_id"].as_i64().unwrap_or(0),"as_of":saved["as_of"]})
            });
            sqlx::query("INSERT INTO memory_episode_indexes(owner_kind,owner_id,recent,memorable,months,through,locked,revision,as_of,created_at,updated_at,prompt_before) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)")
                .bind(&kind)
                .bind(&owner)
                .bind(json!(self.present(&recent)).to_string())
                .bind(json!(self.impressions(&memorable)).to_string())
                .bind(row.json("month_counts_json").unwrap_or(json!({})).to_string())
                .bind(row.number("through_fact_id").unwrap_or(0))
                .bind(row.is("locked"))
                .bind(row.number("revision").unwrap_or(1))
                .bind(row.time("as_of").and_then(stamp))
                .bind(row.time("created_at").and_then(stamp).unwrap_or_else(|| at.into()))
                .bind(row.time("updated_at").and_then(stamp).unwrap_or_else(|| at.into()))
                .bind(before.map(|saved| saved.to_string()))
                .execute(&mut *db)
                .await?;
            self.count("memory_episode_indexes", "added");
        }
        Ok(())
    }

    async fn profiles(&mut self, db: &mut SqliteConnection, at: &str) -> Result<()> {
        for row in self.rows("memory_profiles", "ORDER BY id").await? {
            let person = row.string("person_id");
            if !self.roots.contains_key(&person) {
                self.leave("memory_profiles", "left_out_owner_unknown", row.key("id"));
                continue;
            }
            let audience = row.string("audience");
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
            let written = self
                .rows(
                    "memory_profile_versions",
                    &format!(
                        "WHERE profile_id={} ORDER BY version",
                        row.number("id").unwrap_or(0)
                    ),
                )
                .await?;
            // Why a version was written can repeat the line it removed, so from the first line that did
            // not come on, no reason does.
            let mut lost = false;
            // It can also name whoever was taken out of a message behind any line there was so far.
            let mut names = Names::new();
            for version in &written {
                let (entries, some) = self.sentences(version.json("entries_json"), false);
                let (topics, more) = self.sentences(version.json("topics_json"), true);
                lost |= some || more;
                for list in ["entries_json", "topics_json"] {
                    let lines = version.json(list);
                    let lines = lines.as_ref().and_then(Value::as_array);
                    let cited: Vec<i64> = lines
                        .into_iter()
                        .flatten()
                        .filter_map(|line| line["fact_ids"].as_array())
                        .flatten()
                        .filter_map(Value::as_i64)
                        .collect();
                    names.extend(self.names_in(&cited));
                }
                sqlx::query("INSERT INTO memory_profile_versions(person,audience,version,entries,topics,source,reason,created_at) VALUES(?,?,?,?,?,?,?,?)")
                    .bind(&person)
                    .bind(&audience)
                    .bind(version.number("version"))
                    .bind(entries.to_string())
                    .bind(topics.to_string())
                    .bind(version.string("source"))
                    .bind(
                        version
                            .text("reason")
                            .filter(|reason| !lost && may_stay(&names, reason))
                            .unwrap_or("python-upgrade"),
                    )
                    .bind(version.time("created_at").and_then(stamp).unwrap_or_else(|| at.into()))
                    .execute(&mut *db)
                    .await?;
                self.count("memory_profile_versions", "taken_over");
            }
            self.count("memory_profiles", "added");
        }
        Ok(())
    }

    /// The people a group's prompt introduces.
    async fn members(&mut self, db: &mut SqliteConnection, at: &str) -> Result<()> {
        for row in self
            .rows("memory_space_members", "ORDER BY space_id,position")
            .await?
        {
            let person = row.string("person_id");
            let Some(space) = self
                .only_group(&row, "space_id")
                .filter(|_| self.roots.contains_key(&person))
            else {
                self.leave(
                    "memory_space_members",
                    "left_out_group_unknown",
                    row.string("space_id"),
                );
                continue;
            };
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
            let Some(space) = self.only_group(&row, "space_id") else {
                self.count("memory_prompt_members", "left_out_group_unknown");
                continue;
            };
            let people: Vec<String> = row
                .json("person_ids_json")
                .as_ref()
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
                .filter(|person| self.roots.contains_key(*person))
                .map(str::to_owned)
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
    async fn published(&mut self, db: &mut SqliteConnection) -> Result<Vec<String>> {
        let mut nights = Vec::new();
        for run in self.rows("memory_dream_runs", "ORDER BY id").await? {
            self.count("memory_dream_runs", "the_last_published_one_is_taken_over");
            nights.extend(run.text("scheduled_slot").map(str::to_owned));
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
            return Ok(nights);
        };
        let snapshot = run.number("snapshot_max_fact_id").unwrap_or(0);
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
            return Ok(nights);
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
            let Some(fact) = self.facts.get(&number) else {
                continue;
            };
            let active = row.string("from_status") == "active"
                && row.string("from_conflict_state") != "contested";
            sqlx::query("INSERT INTO memory_fact_state_events(fact,revision,was_active) SELECT id,revision,? FROM memory_facts WHERE id=?")
                .bind(active)
                .bind(&fact.id)
                .execute(&mut *db)
                .await?;
        }
        Ok(nights)
    }
}
