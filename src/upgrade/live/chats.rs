//! Groups, conversations and every message in them, as the Host's own history.
use super::{Import, Place, Row, Said, Step, people::namespace};
use crate::{
    Result,
    ingress::admit::{Frame, Kind, Segment, Sender, Span},
    memory::scope::hash,
};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::collections::{BTreeMap, HashMap, HashSet};

/// How many messages are read at a time.
const PAGE: i64 = 500;
const MEDIA: [&str; 5] = ["image", "video", "file", "record", "audio"];

impl Import {
    pub(super) async fn groups(&mut self, db: &mut SqliteConnection) -> Result<()> {
        let spaces: HashMap<String, Row> = self
            .rows("spaces", "")
            .await?
            .into_iter()
            .map(|row| (row.string("id"), row))
            .collect();
        let ingest: HashMap<String, Row> = self
            .rows("space_binding_ingest_routes", "")
            .await?
            .into_iter()
            .map(|row| (row.string("space_binding_id"), row))
            .collect();
        let active: HashMap<String, Row> = self
            .rows("space_active_routes", "")
            .await?
            .into_iter()
            .map(|row| (row.string("space_binding_id"), row))
            .collect();
        for space in spaces.values() {
            self.count("spaces", "taken_over");
            if self.has("spaces", "require_mention") && !space.is("require_mention") {
                // The Host answers a group when it is addressed unless its settings say otherwise.
                self.leave(
                    "spaces",
                    "also_answered_without_a_mention_before",
                    space.string("id"),
                );
            }
            if space.is("autonomous_enabled") {
                self.leave(
                    "spaces",
                    "also_allowed_unasked_messages_before",
                    space.string("id"),
                );
            }
        }
        for row in self
            .rows("space_bindings", "ORDER BY first_seen_at,id")
            .await?
        {
            let id = row.string("id");
            let platform = row.string("platform");
            let native = row.string("external_space_id");
            let Some(space) = spaces.get(&row.string("space_id")) else {
                self.leave("space_bindings", "left_out_group_unknown", &id);
                continue;
            };
            let key = json!([platform, namespace(&platform), native]).to_string();
            self.groups.insert(id.clone(), key.clone());
            self.spaces
                .entry(row.string("space_id"))
                .or_default()
                .push(key.clone());
            let route = ingest.get(&id).or(active.get(&id));
            let stage = ingest
                .get(&id)
                .and_then(|row| row.text("ingest_presence_id"))
                .or(active.get(&id).and_then(|row| row.text("presence_id")))
                .and_then(|stage| self.stages.get(stage))
                .map(|stage| stage.id.clone());
            let enabled = space.is("enabled")
                && row.string("status") == "active"
                && !route.is_some_and(|route| route.is("paused"));
            let given = json!([enabled, stage]);
            let step = self
                .step(db, "space_bindings", &id, &given, || {
                    format!("the switch of the {platform} group {native}")
                })
                .await?;
            let write = match step {
                Step::Insert => {
                    let name = row
                        .text("display_name")
                        .or(space.text("name"))
                        .filter(|name| *name != native)
                        .unwrap_or_default();
                    // The first address keeps the group's own id.
                    sqlx::query(
                        "INSERT OR IGNORE INTO contact_spaces(id,space_key,name)
                         SELECT CASE WHEN EXISTS(SELECT 1 FROM contact_spaces WHERE id=?1) THEN ?2 ELSE ?1 END,?3,?4",
                    )
                    .bind(space.string("id"))
                    .bind(&id)
                    .bind(&key)
                    .bind(name)
                    .execute(&mut *db)
                    .await?;
                    sqlx::query(
                        "INSERT OR IGNORE INTO contact_space_bindings(subject,platform,namespace,native)
                         SELECT id,?2,?3,?4 FROM contact_spaces WHERE space_key=?1",
                    )
                    .bind(&key)
                    .bind(&platform)
                    .bind(namespace(&platform))
                    .bind(&native)
                    .execute(&mut *db)
                    .await?;
                    self.count("space_bindings", "added");
                    true
                }
                Step::Follow(_) => {
                    self.count("space_bindings", "updated");
                    true
                }
                Step::Keep(_) => {
                    self.count("space_bindings", "unchanged");
                    false
                }
                Step::Gone => {
                    self.count("space_bindings", "erased_here");
                    false
                }
            };
            if !write {
                continue;
            }
            if platform == "qq" {
                // Without a row here a Bot that has no `[qq]` answers no group. An upgrade adds one; it
                // replaces a switch only where nobody changed it here.
                sqlx::query(if self.known.contains_key(&("space_bindings", id.clone())) {
                    "INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision) VALUES('qq',?,?,?,1)
                     ON CONFLICT(namespace,native_group) DO UPDATE SET stage=excluded.stage,enabled=excluded.enabled,revision=revision+1"
                } else {
                    "INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision) VALUES('qq',?,?,?,1)
                     ON CONFLICT(namespace,native_group) DO NOTHING"
                })
                .bind(&native)
                .bind(&stage)
                .bind(enabled && stage.is_some())
                .execute(&mut *db)
                .await?;
                if enabled && stage.is_none() {
                    self.leave("space_bindings", "switched_off_its_bot_is_unknown", &native);
                }
            } else if !enabled {
                self.leave(
                    "space_bindings",
                    "switch_it_off_again_after_installing_its_platform",
                    &native,
                );
            }
            self.remember("space_bindings", &id, &key, &given);
        }
        Ok(())
    }

    /// The Bot of a conversation. Two candidates are never chosen between.
    async fn bot(&mut self, row: &Row, platform: &str) -> Result<Option<String>> {
        if let Some(stage) = row.text("entry_presence_id")
            && let Some(stage) = self.stages.get(stage)
        {
            return Ok(Some(stage.id.clone()));
        }
        let heard: Vec<String> = sqlx::query_scalar(
            "SELECT DISTINCT p FROM(SELECT ingress_presence_id AS p FROM chat_events WHERE canonical_conversation_id=?1
              UNION SELECT author_presence_id FROM chat_events WHERE canonical_conversation_id=?1) WHERE p IS NOT NULL",
        )
        .bind(row.string("id"))
        .fetch_all(&mut self.source)
        .await?;
        if let [only] = heard.as_slice() {
            return Ok(self.stages.get(only).map(|stage| stage.id.clone()));
        }
        let mut bots = self
            .stages
            .values()
            .filter(|stage| stage.person.is_none() && stage.platform == platform)
            .map(|stage| stage.id.clone());
        Ok(match (heard.is_empty(), bots.next(), bots.next()) {
            (true, Some(only), None) => Some(only),
            _ => None,
        })
    }

    pub(super) async fn places(&mut self, db: &mut SqliteConnection) -> Result<()> {
        // The newest conversation of a kind is the one that goes on.
        for row in self
            .rows(
                "canonical_conversations",
                "ORDER BY last_event_id DESC,created_at DESC,id",
            )
            .await?
        {
            let id = row.string("id");
            let topic = row
                .text("thread_id")
                .map(|topic| topic.trim().to_owned())
                .filter(|t| !t.is_empty());
            let (mut generation, mut floor) = (
                row.number("generation").unwrap_or(1).max(1),
                row.number("starts_after_event_id").unwrap_or(0),
            );
            let place = if row.string("kind") == "private" {
                if row
                    .text("person_id")
                    .is_some_and(|person| self.withheld.contains(person))
                {
                    self.closed.insert(id);
                    self.count("canonical_conversations", "withheld_forgotten_here");
                    continue;
                }
                let Some(actor) = row
                    .text("identity_binding_id")
                    .and_then(|stage| self.stages.get(stage))
                    .cloned()
                else {
                    self.leave("canonical_conversations", "left_out_account_unknown", &id);
                    continue;
                };
                let Some(bot) = self.bot(&row, &actor.platform).await? else {
                    self.unproven(&id, &actor.platform);
                    continue;
                };
                Place {
                    entry: id.clone(),
                    group: None,
                    topic,
                    actor: Some(actor.id),
                    bot: Some(bot),
                    person: actor.person,
                    generation,
                    floor,
                }
            } else {
                let group = match row.text("space_binding_id") {
                    Some(binding) => self.groups.get(binding).cloned(),
                    None => match self.spaces.get(&row.string("space_id")).map(Vec::as_slice) {
                        Some([only]) => Some(only.clone()),
                        _ => None,
                    },
                };
                let Some(group) = group else {
                    self.leave("canonical_conversations", "left_out_group_unknown", &id);
                    continue;
                };
                Place {
                    entry: id.clone(),
                    group: Some(group),
                    topic,
                    actor: None,
                    bot: None,
                    person: None,
                    generation,
                    floor,
                }
            };
            let given = json!([generation, floor]);
            let known = self
                .known
                .get(&("canonical_conversations", id.clone()))
                .map(|known| (known.target.clone(), known.given.clone()));
            let mut entry = known.as_ref().map(|known| known.0.clone());
            if entry.is_none() {
                entry = sqlx::query_scalar(
                    "SELECT id FROM entries WHERE closed_at IS NULL AND space IS ?1 AND actor_stage IS ?2 AND bot_stage IS ?3 AND topic IS ?4",
                )
                .bind(&place.group)
                .bind(&place.actor)
                .bind(&place.bot)
                .bind(&place.topic)
                .fetch_optional(&mut *db)
                .await?;
                // One the Host opened itself goes on; one of this import's own is the newer of two.
                if entry.is_some()
                    && self
                        .places
                        .values()
                        .any(|taken| Some(&taken.entry) == entry.as_ref())
                {
                    entry = None;
                    self.insert_place(
                        db,
                        &place,
                        Some(row.time("updated_at").unwrap_or_else(super::now)),
                    )
                    .await?;
                    self.count(
                        "canonical_conversations",
                        "added_closed_a_newer_one_goes_on",
                    );
                } else if entry.is_some() {
                    self.count("canonical_conversations", "already_here");
                } else {
                    let ended: Option<i64> = sqlx::query_scalar(
                        "SELECT max(ended_at) FROM assignments WHERE id IN(?,?) AND status='ended'",
                    )
                    .bind(&place.actor)
                    .bind(&place.bot)
                    .fetch_one(&mut *db)
                    .await?;
                    self.insert_place(db, &place, ended).await?;
                    self.count("canonical_conversations", "added");
                }
            } else {
                self.count("canonical_conversations", "unchanged");
            }
            let created = entry.is_none();
            let entry = entry.unwrap_or_else(|| id.clone());
            let current: Option<i64> =
                sqlx::query_scalar("SELECT generation FROM main_windows WHERE conversation=?")
                    .bind(&entry)
                    .fetch_optional(&mut *db)
                    .await?;
            if created {
                sqlx::query("INSERT INTO main_windows(conversation,generation) VALUES(?,?)")
                    .bind(&entry)
                    .bind(generation)
                    .execute(&mut *db)
                    .await?;
            } else {
                let here = current.unwrap_or(1);
                let reset = known
                    .as_ref()
                    .is_some_and(|(_, before)| before.as_deref() != Some(hash(&given).as_str()));
                if reset {
                    // `/ai new` in the previous image: what came before it stays out of the prompt here too.
                    sqlx::query("INSERT INTO main_windows(conversation,generation) VALUES(?1,?2) ON CONFLICT(conversation) DO UPDATE SET generation=?2")
                        .bind(&entry)
                        .bind(here + 1)
                        .execute(&mut *db)
                        .await?;
                    generation = here + 1;
                } else {
                    generation = here;
                    floor = 0;
                }
            }
            self.remember("canonical_conversations", &id, &entry, &given);
            self.places.insert(
                id,
                Place {
                    entry,
                    generation,
                    floor,
                    ..place
                },
            );
        }
        Ok(())
    }

    fn unproven(&mut self, id: &str, platform: &str) {
        if platform == "qq" && !self.accepted {
            self.conflicts.push(format!(
                "nothing says which QQ Bot conversation {id} was held with"
            ));
        }
        self.leave(
            "canonical_conversations",
            "left_out_its_bot_is_not_proven",
            id,
        );
    }

    async fn insert_place(
        &mut self,
        db: &mut SqliteConnection,
        place: &Place,
        closed: Option<i64>,
    ) -> Result<()> {
        sqlx::query("INSERT INTO entries(id,scope,actor_stage,bot_stage,space,topic,closed_at) VALUES(?,?,?,?,?,?,?)")
            .bind(&place.entry)
            .bind(if place.group.is_some() { "group" } else { "private" })
            .bind(&place.actor)
            .bind(&place.bot)
            .bind(&place.group)
            .bind(&place.topic)
            .bind(closed)
            .execute(&mut *db)
            .await?;
        Ok(())
    }

    pub(super) async fn messages(&mut self, db: &mut SqliteConnection) -> Result<()> {
        let mut after = 0;
        // Message keys and Yuki's locators this run used, so that a number a platform gave twice is told
        // from a message the Host already received itself.
        let mut used = HashSet::new();
        loop {
            let page = self
                .rows(
                    "chat_events",
                    &format!("WHERE id>{after} ORDER BY id LIMIT {PAGE}"),
                )
                .await?;
            let Some(last) = page.last().and_then(|row| row.number("id")) else {
                break;
            };
            after = last;
            for row in page {
                self.message(db, &row, &mut used).await?;
            }
        }
        // Where each conversation's current window began: its last message of an earlier one. The Host
        // keeps that place with a control, and a control's own message is not part of the history.
        let floors: HashMap<&str, (i64, i64)> = self
            .places
            .values()
            .filter(|place| place.floor > 0)
            .map(|place| (place.entry.as_str(), (place.floor, place.generation)))
            .collect();
        let mut starts = BTreeMap::<String, (i64, i64)>::new();
        for (id, said) in &self.said {
            if let Some((floor, generation)) = floors.get(said.entry.as_str())
                && id <= floor
            {
                let start = starts
                    .entry(said.entry.clone())
                    .or_insert((said.id, *generation));
                start.0 = start.0.max(said.id);
            }
        }
        for (entry, (event, generation)) in starts {
            sqlx::query("INSERT INTO main_controls(event,command,generation) VALUES(?1,'/ai new',?2) ON CONFLICT(event) DO UPDATE SET generation=?2")
                .bind(event)
                .bind(generation)
                .execute(&mut *db)
                .await?;
            let hides: bool = sqlx::query_scalar(
                "SELECT coalesce(json_extract(envelope,'$.kind')='message' AND ltrim(json_extract(envelope,'$.text')) NOT LIKE '/%',0) FROM events WHERE id=?",
            )
            .bind(event)
            .fetch_one(&mut *db)
            .await?;
            if hides {
                self.leave(
                    "chat_events",
                    "also_not_searchable_the_last_one_before_a_new_window",
                    entry,
                );
            }
        }
        Ok(())
    }

    async fn message(
        &mut self,
        db: &mut SqliteConnection,
        row: &Row,
        used: &mut HashSet<i64>,
    ) -> Result<()> {
        let id = row
            .number("id")
            .ok_or_else(|| crate::refused("chat_events.id cannot be read"))?;
        let conversation = row.string("canonical_conversation_id");
        let yuki = row.string("author_kind") == "yuki";
        let caused = row.number("caused_by_event_id");
        if row
            .text("author_person_id")
            .is_some_and(|person| self.withheld.contains(person))
            || self.closed.contains(&conversation)
            || (yuki && caused.is_some_and(|event| self.erased.contains(&event)))
        {
            self.erased.insert(id);
            self.count("chat_events", "withheld_forgotten_here");
            return Ok(());
        }
        let Some(place) = self.places.get(&conversation).cloned() else {
            self.leave("chat_events", "left_out_no_conversation", id);
            return Ok(());
        };
        let given = json!(row.string("canonical_event_id"));
        if let Some(known) = self.known.get(&("chat_events", id.to_string())) {
            let target: i64 = known.target.parse()?;
            if known.given.as_deref() != Some(hash(&given).as_str()) {
                self.conflicts.push(format!(
                    "message {id} of data/yuki.db is not the one taken over earlier"
                ));
                return Ok(());
            }
            let here: Option<(Option<String>, bool, bool)> = sqlx::query_as(
                "SELECT raw_actor,coalesce(json_extract(envelope,'$.kind')='message',0),EXISTS(SELECT 1 FROM invalidated_sources WHERE source=events.id) FROM events WHERE id=?",
            )
            .bind(target)
            .fetch_optional(&mut *db)
            .await?;
            match here {
                Some((person, message, false)) => {
                    let entry = place.entry.clone();
                    self.said.insert(
                        id,
                        Said {
                            id: target,
                            entry,
                            person,
                            message,
                        },
                    );
                    self.count("chat_events", "unchanged");
                }
                _ => {
                    self.erased.insert(id);
                    self.count("chat_events", "erased_here");
                }
            }
            return Ok(());
        }
        if row.string("event_kind") != "message" {
            self.leave("chat_events", "left_out_a_notice_from_outside", id);
            return Ok(());
        }
        if row.string("suppression_status") == "duplicate" {
            self.count("chat_events", "left_out_heard_twice");
            return Ok(());
        }
        let person = row.text("author_person_id").map(str::to_owned);
        if !yuki && person.is_none() {
            self.leave("chat_events", "left_out_author_is_not_a_person", id);
            return Ok(());
        }
        let Some(bot) = self.receiver(row, &place, yuki) else {
            if !self.accepted
                && place
                    .group
                    .as_deref()
                    .is_some_and(|g| g.starts_with("[\"qq\""))
            {
                self.conflicts
                    .push(format!("nothing says which QQ Bot received message {id}"));
            }
            self.leave("chat_events", "left_out_its_bot_is_not_proven", id);
            return Ok(());
        };
        let author = match &person {
            None => Some(bot.clone()),
            Some(person) => self.author(row, person, &place, &bot.platform),
        };
        let Some(author) = author else {
            self.leave("chat_events", "left_out_account_unknown", id);
            return Ok(());
        };
        let native = row.text("native_message_id").map(str::to_owned);
        let mut segments = self.segments(row);
        if let Some(reply) = row.text("reply_to_message_id")
            && !segments
                .iter()
                .any(|segment| matches!(segment, Segment::Reply { .. }))
        {
            segments.push(Segment::Reply {
                native_id: reply.into(),
                snapshot: None,
            });
        }
        let occurred = row.time("occurred_at");
        let observed = row
            .time("observed_at")
            .or(occurred)
            .ok_or_else(|| crate::refused("chat_events.observed_at cannot be read"))?;
        let source = match (&native, yuki) {
            (Some(native), false) => native.clone(),
            (Some(native), true) => format!("echo:{native}"),
            (None, _) => format!("python:{id}"),
        };
        // The key admission gives it, so that the platform sending it again finds this one.
        let (kind, scope) = match &place.group {
            Some(group) => ("group", group),
            None => ("private", if yuki { &bot.id } else { &author.id }),
        };
        let scope = serde_json::to_string(&(kind, scope, &place.topic, &bot.id))?;
        let mut frame = Frame {
            source,
            native_id: native.clone(),
            account: author.account.clone(),
            bot_stage: bot.id.clone(),
            space: place.group.clone(),
            topic: place.topic.clone(),
            occurred,
            observed,
            kind: if yuki { Kind::Echo } else { Kind::Message },
            segments,
            sender: (!yuki).then(|| Sender {
                nickname: row.text("sender_nickname").map(str::to_owned),
                card: row.text("sender_group_card").map(str::to_owned),
            }),
            reply_bot: None,
            answer_work_id: None,
            text: Some(row.string("content")),
            group_name: None,
        };
        let same: Option<i64> =
            sqlx::query_scalar("SELECT id FROM events WHERE source_scope=? AND source_key=?")
                .bind(&scope)
                .bind(&frame.source)
                .fetch_optional(&mut *db)
                .await?;
        match same {
            Some(here) if used.contains(&here) => frame.source = format!("python:{id}"),
            Some(here) => {
                // The Host received this message itself.
                self.said.insert(
                    id,
                    Said {
                        id: here,
                        entry: place.entry.clone(),
                        person: author.person.clone().filter(|_| !yuki),
                        message: !yuki,
                    },
                );
                self.count("chat_events", "already_here");
                self.remember("chat_events", &id.to_string(), &here.to_string(), &given);
                return Ok(());
            }
            None => {}
        }
        let mentions = self.mentions(&frame);
        let current = id > place.floor;
        let generation = if current {
            place.generation
        } else {
            (place.generation - 1).max(1)
        };
        let event: i64 = sqlx::query_scalar(
            "INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,occurred_at,observed_at,envelope,mentions,observed_generation)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id",
        )
        .bind(self.fresh.then_some(id))
        .bind(&scope)
        .bind(&frame.source)
        .bind(&place.entry)
        .bind(&author.account)
        .bind(author.person.as_ref().filter(|_| !yuki))
        .bind(&author.id)
        .bind(&bot.id)
        .bind(occurred)
        .bind(observed)
        .bind(serde_json::to_string(&frame)?)
        .bind(mentions.to_string())
        .bind(generation)
        .fetch_one(&mut *db)
        .await?;
        used.insert(event);
        if let Some(native) = &native {
            sqlx::query("INSERT INTO event_locators(event_id,receiver,native_id) VALUES(?,?,?)")
                .bind(event)
                .bind(&bot.id)
                .bind(native)
                .execute(&mut *db)
                .await?;
        }
        self.reply(db, row, event, &place.entry).await?;
        // A platform's link has expired by now, and nothing may be fetched because of an upgrade.
        sqlx::query(
            "UPDATE media_sources SET state='expired' WHERE event=? AND state='unprepared'",
        )
        .bind(event)
        .execute(&mut *db)
        .await?;
        if let Some(text) = row.text("audio_transcript") {
            let segment = frame
                .segments
                .iter()
                .position(|s| matches!(s, Segment::Media { kind, .. } if kind == "record" || kind == "audio"))
                .unwrap_or(0);
            sqlx::query(
                "INSERT OR IGNORE INTO history_transcripts(source,segment,text) VALUES(?,?,?)",
            )
            .bind(event)
            .bind(i64::try_from(segment)?)
            .bind(text)
            .execute(&mut *db)
            .await?;
        }
        if row.text("visual_summary").is_some() {
            self.count("chat_events", "also_had_an_image_description_left_out");
        }
        if yuki {
            self.sent(db, row, (id, event), &place, &bot.id, native, generation)
                .await?;
        } else {
            self.heard(db, event, &place).await?;
        }
        self.said.insert(
            id,
            Said {
                id: event,
                entry: place.entry.clone(),
                person: author.person.filter(|_| !yuki),
                message: !yuki,
            },
        );
        self.count("chat_events", "added");
        self.remember("chat_events", &id.to_string(), &event.to_string(), &given);
        Ok(())
    }

    /// The Bot that received a message, or that said it.
    fn receiver(&self, row: &Row, place: &Place, yuki: bool) -> Option<super::Stage> {
        let named = if yuki {
            ["author_presence_id", "ingress_presence_id"]
        } else {
            ["ingress_presence_id", "ingress_presence_id"]
        };
        if let Some(stage) = named
            .iter()
            .find_map(|name| self.stages.get(row.text(name)?))
        {
            return Some(stage.clone());
        }
        if let Some(bot) = &place.bot {
            return self.stages.values().find(|stage| stage.id == *bot).cloned();
        }
        let platform = serde_json::from_str::<Value>(place.group.as_deref()?).ok()?;
        let number = crate::identity::native(platform[0].as_str()?, row.text("bot_user_id")?);
        let mut bots = self.stages.values().filter(|stage| {
            stage.person.is_none()
                && platform[0] == stage.platform.as_str()
                && stage.native == number
        });
        // The number names the Bot; two periods of one number leave it open which one this was.
        match (bots.next(), bots.next()) {
            (Some(only), None) => Some(only.clone()),
            _ => None,
        }
    }

    /// The account a person wrote with.
    fn author(
        &self,
        row: &Row,
        person: &str,
        place: &Place,
        platform: &str,
    ) -> Option<super::Stage> {
        if let Some(actor) = &place.actor
            && let Some(stage) = self.stages.values().find(|stage| stage.id == *actor)
        {
            return Some(stage.clone());
        }
        let person = self.persons.get(person)?;
        let number = crate::identity::native(platform, row.text("sender_user_id")?);
        let mut same: Vec<_> = self
            .stages
            .values()
            .filter(|stage| {
                stage.platform == platform
                    && stage.native == number
                    && stage.person.as_ref() == Some(person)
            })
            .collect();
        same.sort_by(|a, b| a.id.cmp(&b.id));
        same.first().map(|stage| (*stage).clone())
    }

    /// A message by a person: read, answered long ago, and never to be answered again.
    async fn heard(&mut self, db: &mut SqliteConnection, event: i64, place: &Place) -> Result<()> {
        let execution = self
            .execution(
                db,
                &format!("python-upgrade:entry:{}", place.entry),
                &place.entry,
            )
            .await?;
        sqlx::query(
            "INSERT OR IGNORE INTO main_turns(execution,conversation,window,origin,ready_after) SELECT id,?2,?3,origin,0 FROM executions WHERE id=?1",
        )
        .bind(&execution)
        .bind(&place.entry)
        .bind(place.generation)
        .execute(&mut *db)
        .await?;
        sqlx::query("INSERT INTO accepted_sources(event_id) VALUES(?)")
            .bind(event)
            .execute(&mut *db)
            .await?;
        sqlx::query("INSERT INTO main_inputs(event,execution,consumed) VALUES(?,?,1)")
            .bind(event)
            .bind(&execution)
            .execute(&mut *db)
            .await?;
        Ok(())
    }

    /// A message by Yuki, as sent and confirmed.
    #[allow(clippy::too_many_arguments)]
    async fn sent(
        &mut self,
        db: &mut SqliteConnection,
        row: &Row,
        (id, event): (i64, i64),
        place: &Place,
        bot: &str,
        native: Option<String>,
        generation: i64,
    ) -> Result<()> {
        let caused = row
            .number("caused_by_event_id")
            .and_then(|id| self.said.get(&id))
            .cloned();
        let origin = format!("python-upgrade:sent:{id}");
        let execution = self.execution(db, &origin, &place.entry).await?;
        sqlx::query("INSERT INTO main_turns(execution,conversation,window,origin,ready_after) VALUES(?,?,?,?,0)")
            .bind(&execution)
            .bind(&place.entry)
            .bind(generation)
            .bind(&origin)
            .execute(&mut *db)
            .await?;
        if let Some(caused) = &caused {
            // Forgetting who asked also erases what they were answered.
            sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
                .bind(&execution)
                .bind(caused.id)
                .execute(&mut *db)
                .await?;
        }
        let text = row.string("content");
        let body = json!({"message":[{"type":"text","data":{"text":text}}]}).to_string();
        sqlx::query(
            "INSERT INTO operations(namespace,operation_id,action,target,payload,state,result) VALUES(?,'python','external','send','{}','confirmed','{}')",
        )
        .bind(&execution)
        .execute(&mut *db)
        .await?;
        sqlx::query("DELETE FROM control_trace_entries WHERE execution=?")
            .bind(&execution)
            .execute(&mut *db)
            .await?;
        let actor = caused
            .and_then(|caused| caused.person)
            .or(place.person.clone())
            .unwrap_or_else(|| bot.to_owned());
        sqlx::query(
            "INSERT INTO social_outbound(stage,entry,locator,namespace,child,original_actor,body,echo_event,observed_at)
             SELECT ?1,?2,CASE WHEN EXISTS(SELECT 1 FROM social_outbound WHERE stage=?1 AND entry=?2 AND locator=?3) THEN NULL ELSE ?3 END,?4,'python',?5,?6,?7,?8",
        )
        .bind(bot)
        .bind(&place.entry)
        .bind(native)
        .bind(&execution)
        .bind(actor)
        .bind(body)
        .bind(event)
        .bind(row.time("observed_at"))
        .execute(&mut *db)
        .await?;
        Ok(())
    }

    /// The previous image proved which message was answered. Without that message the reference stays,
    /// marked as pointing outside.
    async fn reply(
        &mut self,
        db: &mut SqliteConnection,
        row: &Row,
        event: i64,
        entry: &str,
    ) -> Result<()> {
        let proven = row.number("reply_to_event_id");
        if proven.is_none() && row.text("reply_to_message_id").is_none() {
            return Ok(());
        }
        let target = proven
            .and_then(|id| self.said.get(&id))
            .filter(|said| said.entry == entry && said.id < event)
            .map(|said| said.id);
        if let Some(target) = target {
            sqlx::query("INSERT INTO event_reply_links(event,target,state) VALUES(?1,?2,'linked') ON CONFLICT(event) DO UPDATE SET target=?2,state='linked'")
                .bind(event)
                .bind(target)
                .execute(&mut *db)
                .await?;
            self.count("chat_events", "also_linked_to_what_it_answers");
            return Ok(());
        }
        let linked: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM event_reply_links WHERE event=? AND state='linked')",
        )
        .bind(event)
        .fetch_one(&mut *db)
        .await?;
        if linked {
            self.count("chat_events", "also_linked_to_what_it_answers");
        } else {
            self.leave(
                "chat_events",
                "also_answers_a_message_that_is_not_there",
                row.key("id"),
            );
        }
        Ok(())
    }

    fn segments(&self, row: &Row) -> Vec<Segment> {
        let Some(Value::Array(parts)) = row.json("segments_json") else {
            return vec![Segment::Text {
                text: row.string("content"),
            }];
        };
        let text = |value: &Value| match value {
            Value::String(text) if !text.is_empty() => Some(text.clone()),
            Value::Number(number) => Some(number.to_string()),
            _ => None,
        };
        parts
            .iter()
            .enumerate()
            .map(|(position, part)| {
                let kind = part["type"].as_str().unwrap_or("unknown");
                let data = &part["data"];
                let any = |names: &[&str]| names.iter().find_map(|name| text(&data[*name]));
                match kind {
                    "text" => Segment::Text {
                        text: any(&["text"]).unwrap_or_default(),
                    },
                    "mention" | "at" => {
                        let number = text(&data["source"]["data"]["qq"])
                            .or(any(&["qq"]))
                            .map(|number| crate::identity::native("qq", &number).to_owned());
                        let whole =
                            |name: &str| data[name].as_u64().and_then(|n| usize::try_from(n).ok());
                        Segment::Mention {
                            account: data["account_id"]
                                .as_str()
                                .and_then(|id| self.accounts.get(id))
                                .cloned(),
                            label: any(&["display_name", "name"])
                                .or(number.clone())
                                .unwrap_or_default(),
                            native: number,
                            span: whole("text_start")
                                .zip(whole("text_end"))
                                .map(|(start, end)| Span {
                                    segment: position,
                                    start,
                                    end,
                                }),
                        }
                    }
                    "reply" => match any(&["id", "message_id"]) {
                        Some(native_id) => Segment::Reply {
                            native_id,
                            snapshot: None,
                        },
                        None => Segment::Opaque { kind: kind.into() },
                    },
                    "face" => match any(&["id"]) {
                        Some(id) => Segment::Face {
                            id,
                            label: any(&["name", "label"]),
                        },
                        None => Segment::Opaque { kind: kind.into() },
                    },
                    _ if MEDIA.contains(&kind) || kind == "forward" => Segment::Media {
                        kind: kind.into(),
                        reference: any(&["file", "file_id", "url", "id"]).unwrap_or_default(),
                        onebot: None,
                    },
                    _ => Segment::Opaque { kind: kind.into() },
                }
            })
            .collect()
    }

    /// Who each mention named when it was read, as admission records it.
    fn mentions(&self, frame: &Frame) -> Value {
        let mut found = Vec::new();
        for (index, segment) in frame.segments.iter().enumerate() {
            let Segment::Mention {
                account,
                native,
                label,
                span,
            } = segment
            else {
                continue;
            };
            let mut stages = self
                .stages
                .values()
                .filter(|stage| account.as_ref() == Some(&stage.account));
            let stage = match (stages.next(), stages.next()) {
                (Some(only), None) => Some(only),
                _ => None,
            };
            found.push(json!({"position":span.as_ref().map_or(index,|s|s.segment),
                "text_start":span.as_ref().map(|s|s.start),"text_end":span.as_ref().map(|s|s.end),
                "native":native,"label":label,"account":account,
                "assignment":stage.map(|s|&s.id),"original":stage.and_then(|s|s.person.as_ref())}));
        }
        json!(found)
    }
}
