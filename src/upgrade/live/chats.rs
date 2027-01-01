//! Groups, conversations and every message in them, as the Host's own history.
use super::{Import, Names, Place, Row, Said, Stage, may_stay, people::namespace, without};
use crate::{
    Result,
    ingress::admit::{Frame, Kind, Segment, Sender, Span},
    privacy::mentions::FORGOTTEN,
};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::collections::{BTreeSet, HashMap, HashSet};

/// How many messages are read at a time.
const PAGE: i64 = 500;
const MEDIA: [&str; 5] = ["image", "video", "file", "record", "audio"];

static NOTHING: Value = Value::Null;

/// A message that may come: who heard or said it, who wrote it, and when.
struct Admitted {
    place: u32,
    yuki: bool,
    bot: Stage,
    author: Stage,
    /// The message that made Yuki say it, and the one she answered.
    from: Sources,
    occurred: Option<i64>,
    observed: i64,
}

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
            let name = row
                .text("display_name")
                .or(space.text("name"))
                .filter(|name| *name != native)
                .unwrap_or_default();
            // The first address keeps the group's own id.
            sqlx::query(
                "INSERT INTO contact_spaces(id,space_key,name)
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
            if platform == "qq" {
                // Without a row here a Bot that has no `[qq]` answers no group.
                sqlx::query("INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision) VALUES('qq',?,?,?,1)")
                    .bind(&native)
                    .bind(&stage)
                    .bind(enabled && stage.is_some())
                    .execute(&mut *db)
                    .await?;
                if enabled && stage.is_none() {
                    self.leave("space_bindings", "switched_off_its_bot_is_unknown", &id);
                }
            } else if !enabled {
                self.leave(
                    "space_bindings",
                    "switch_it_off_again_after_installing_its_platform",
                    &id,
                );
            }
        }
        Ok(())
    }

    /// Who may read what a group knows: its members as the previous image had them.
    pub(super) async fn members_of_groups(&mut self, db: &mut SqliteConnection) -> Result<()> {
        for row in self.rows("memberships", "").await? {
            let person = row.string("canonical_person_id");
            let Some(groups) = self
                .spaces
                .get(&row.string("canonical_space_id"))
                .filter(|_| self.roots.contains_key(&person))
                .cloned()
            else {
                self.count("memberships", "left_out_group_unknown");
                continue;
            };
            for group in groups {
                sqlx::query("INSERT OR IGNORE INTO upgrade_members(person,space) VALUES(?,?)")
                    .bind(&person)
                    .bind(group)
                    .execute(&mut *db)
                    .await?;
            }
            self.count("memberships", "taken_over");
        }
        Ok(())
    }

    /// The Bot of a private conversation. Two candidates are never chosen between: when the conversation
    /// names none, all of its messages must name the same one.
    async fn bot(&mut self, row: &Row, platform: &str) -> Result<Option<String>> {
        let is_bot = |stage: &&Stage| stage.person.is_none() && stage.platform == platform;
        if let Some(stage) = row.text("entry_presence_id") {
            return Ok(self
                .stages
                .get(stage)
                .filter(is_bot)
                .map(|stage| stage.id.clone()));
        }
        let id = row.string("id");
        let mut heard: Vec<String> = sqlx::query_scalar(
            "SELECT DISTINCT p FROM(SELECT ingress_presence_id AS p FROM chat_events WHERE canonical_conversation_id=?1
              UNION SELECT author_presence_id FROM chat_events WHERE canonical_conversation_id=?1) WHERE p IS NOT NULL",
        )
        .bind(&id)
        .fetch_all(&mut self.source)
        .await?;
        let numbers: Vec<String> = sqlx::query_scalar(
            "SELECT DISTINCT bot_user_id FROM chat_events WHERE canonical_conversation_id=? AND bot_user_id<>''",
        )
        .bind(&id)
        .fetch_all(&mut self.source)
        .await?;
        for number in numbers {
            let bots: Vec<_> = self
                .numbered(platform, &number)
                .iter()
                .filter(|id| self.stages.get(*id).as_ref().is_some_and(is_bot))
                .cloned()
                .collect();
            // Which period of one number is said by its other messages, or by there being one.
            if !bots.iter().any(|bot| heard.contains(bot)) {
                heard.extend(bots);
            }
        }
        if heard.is_empty() {
            heard = self
                .stages
                .values()
                .filter(is_bot)
                .map(|stage| stage.id.clone())
                .collect();
        }
        Ok(match heard.as_slice() {
            [only] => self
                .stages
                .get(only)
                .filter(is_bot)
                .map(|stage| stage.id.clone()),
            _ => None,
        })
    }
    fn numbered(&self, platform: &str, number: &str) -> &[String] {
        let number = crate::identity::native(platform, number);
        self.numbers
            .get(&(platform.to_owned(), number.to_owned()))
            .map_or(&[], Vec::as_slice)
    }

    pub(super) async fn places(&mut self, db: &mut SqliteConnection) -> Result<()> {
        let mut open = HashSet::new();
        // The newest conversation of a kind is the one that goes on.
        for row in self
            .rows(
                "canonical_conversations",
                "ORDER BY last_event_id DESC,created_at DESC,id",
            )
            .await?
        {
            let id = row.string("id");
            let mut place = Place {
                entry: id.clone(),
                group: None,
                topic: row
                    .text("thread_id")
                    .map(|topic| topic.trim().to_owned())
                    .filter(|topic| !topic.is_empty()),
                actor: None,
                bot: None,
                person: None,
                generation: row.number("generation").unwrap_or(1).max(1),
                floor: row.number("starts_after_event_id").unwrap_or(0),
                before: None,
                heard: None,
            };
            if row.string("kind") == "private" {
                let Some(actor) = row
                    .text("identity_binding_id")
                    .and_then(|stage| self.stages.get(stage))
                    .filter(|stage| {
                        stage.person.as_deref().is_some_and(|person| {
                            row.text("person_id")
                                .is_none_or(|owner| self.same(owner, person))
                        })
                    })
                    .cloned()
                else {
                    self.leave("canonical_conversations", "left_out_account_unknown", &id);
                    continue;
                };
                let Some(bot) = self.bot(&row, &actor.platform).await? else {
                    self.unproven(&id, &actor.platform);
                    continue;
                };
                place.actor = Some(actor.id);
                place.bot = Some(bot);
                place.person = actor.person;
            } else {
                place.group = match row.text("space_binding_id") {
                    Some(binding) => self.groups.get(binding).cloned(),
                    None => self.only_group(&row, "space_id"),
                };
                if place.group.is_none() {
                    self.leave("canonical_conversations", "left_out_group_unknown", &id);
                    continue;
                }
            }
            let ended = [&place.actor, &place.bot]
                .into_iter()
                .flatten()
                .filter_map(|stage| self.stages.get(stage)?.ended)
                .max();
            let newest = ended.is_some()
                || open.insert((
                    place.group.clone(),
                    place.actor.clone(),
                    place.bot.clone(),
                    place.topic.clone(),
                ));
            let closed = if newest {
                ended
            } else {
                Some(row.time("updated_at").unwrap_or_else(super::now))
            };
            self.count(
                "canonical_conversations",
                if newest {
                    "added"
                } else {
                    "added_closed_a_newer_one_goes_on"
                },
            );
            self.insert_place(db, &place, closed).await?;
            self.conversations
                .insert(id, u32::try_from(self.places.len())?);
            self.places.push(place);
        }
        Ok(())
    }

    fn unproven(&mut self, id: &str, platform: &str) {
        if platform == "qq" && !self.accepted {
            self.refused.push(format!(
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
        sqlx::query("INSERT INTO main_windows(conversation,generation) VALUES(?,?)")
            .bind(&place.entry)
            .bind(place.generation)
            .execute(&mut *db)
            .await?;
        Ok(())
    }

    pub(super) async fn messages(&mut self, db: &mut SqliteConnection, last: i64) -> Result<()> {
        self.recalls(last).await?;
        let mut after = 0;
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
                let id = row
                    .number("id")
                    .ok_or_else(|| crate::refused("chat_events.id cannot be read"))?;
                if let Some(message) = self.admit(db, &row, id).await? {
                    self.message(db, &row, id, message).await?;
                }
            }
        }
        self.keys(db).await?;
        // Where each conversation's current window began: its last message of an earlier one. The Host
        // keeps that place with a control, and a control's own message is not part of the history.
        let starts: Vec<_> = self
            .places
            .iter()
            .filter_map(|place| Some((place.entry.clone(), place.generation, place.before?)))
            .collect();
        for (entry, generation, event) in starts {
            sqlx::query(
                "INSERT INTO main_controls(event,command,generation) VALUES(?,'/ai new',?)",
            )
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

    /// Every number a Bot of the previous image had for a message, also of one that stayed behind and of one
    /// that two Bots heard. Admission looks here first, so nothing old is answered because it comes again.
    async fn keys(&mut self, db: &mut SqliteConnection) -> Result<()> {
        const KEEPER: &str =
            "(SELECT k.id FROM chat_events k WHERE k.canonical_event_id=e.canonical_event_id
             ORDER BY coalesce(k.suppression_status,'keeper')='keeper' DESC,k.id LIMIT 1)";
        const WHERE: &str =
            "e.canonical_conversation_id,coalesce(e.author_kind='yuki',0),e.sender_user_id";
        let mut statements = Vec::new();
        if self.has("chat_events", "native_message_id") {
            statements.push(format!(
                "SELECT e.id AS at,e.native_message_id,coalesce(e.ingress_presence_id,e.author_presence_id),NULL,coalesce({KEEPER},e.id),e.occurred_at||'',e.observed_at||'',e.bot_user_id,{WHERE}
                 FROM chat_events e WHERE e.id>?1 AND e.native_message_id<>'' ORDER BY e.id LIMIT {PAGE}"
            ));
        }
        if self.has("canonical_event_receipts", "ingress_key") {
            statements.push(format!(
                "SELECT r.id AS at,r.ingress_key,r.ingress_presence_id,r.ingress_account_id,{KEEPER},e.occurred_at||'',e.observed_at||'',NULL,{WHERE}
                 FROM canonical_event_receipts r JOIN chat_events e ON e.id=(SELECT k.id FROM chat_events k WHERE k.canonical_event_id=r.canonical_event_id ORDER BY k.id LIMIT 1)
                 WHERE r.id>?1 AND r.ingress_key<>'' ORDER BY r.id LIMIT {PAGE}"
            ));
        }
        for statement in statements {
            let mut after = i64::MIN;
            loop {
                let page: Vec<Key> = sqlx::query_as(&statement)
                    .bind(after)
                    .fetch_all(&mut self.source)
                    .await?;
                let Some(last) = page.last() else {
                    break;
                };
                after = last.0;
                for key in page {
                    let (_, native, presence, account, event, occurred, observed, number, ..) = key;
                    let (.., conversation, yuki, sender) = key;
                    let occurred = occurred.as_deref().and_then(super::milliseconds);
                    let at = observed
                        .as_deref()
                        .and_then(super::milliseconds)
                        .or(occurred);
                    let named = presence
                        .as_deref()
                        .and_then(|id| self.stages.get(id))
                        .filter(|stage| stage.person.is_none());
                    let receiver = named.or_else(|| {
                        let candidates = match (&account, &number) {
                            (Some(account), _) => self.periods.get(account).map(Vec::as_slice),
                            (None, Some(number)) => Some(self.numbered("qq", number)),
                            (None, None) => None,
                        };
                        self.period(candidates?, at?, true, |stage| stage.person.is_none())
                    });
                    // Without the conversation a number proves nothing.
                    let place = conversation
                        .and_then(|id| self.conversations.get(&id))
                        .map(|index| &self.places[*index as usize]);
                    let (Some(receiver), Some(place)) = (receiver, place) else {
                        continue;
                    };
                    let sender = match (&place.actor, sender) {
                        _ if yuki => None,
                        (Some(actor), _) => Some(actor),
                        (None, Some(number)) => self.numbered(&receiver.platform, &number).first(),
                        (None, None) => None,
                    };
                    let sender = sender
                        .and_then(|stage| self.stages.get(stage))
                        .map(|stage| stage.account.clone());
                    let receiver = receiver.id.clone();
                    sqlx::query("INSERT OR IGNORE INTO upgrade_keys(receiver,native,event,occurred,room,topic,sent,sender) VALUES(?,?,?,?,?,?,?,?)")
                        .bind(&receiver)
                        .bind(&native)
                        .bind(event)
                        .bind(occurred)
                        .bind(place.group.as_deref().map(room))
                        .bind(&place.topic)
                        .bind(yuki)
                        .bind(sender)
                        .execute(&mut *db)
                        .await?;
                    // The number a second Bot can name it by, in a reply or a recall.
                    if self.said.contains_key(&event) {
                        sqlx::query("INSERT OR IGNORE INTO event_locators(event_id,receiver,native_id) VALUES(?,?,?)")
                            .bind(event)
                            .bind(&receiver)
                            .bind(&native)
                            .execute(&mut *db)
                            .await?;
                    }
                }
            }
        }
        Ok(())
    }

    /// Whether what Yuki said may come: every message it names must be here, the one that made her speak and the
    /// one she answered. A number that fits one message of the conversation, and none that stayed behind, says which.
    /// Answers with the two as they are here: what she said leaves with either.
    async fn answers(
        &mut self,
        db: &mut SqliteConnection,
        row: &Row,
        place: u32,
    ) -> Result<Option<Sources>> {
        let mut from: Sources = [None, None];
        for (found, name) in from
            .iter_mut()
            .zip(["caused_by_event_id", "reply_to_event_id"])
        {
            *found = row.number(name);
            if let Some(source) = *found
                && !self.said.contains_key(&source)
            {
                // The second copy of a message two Bots heard stands for the first.
                let keeper: Option<i64> = sqlx::query_scalar(
                    "SELECT k.id FROM chat_events e JOIN chat_events k ON k.canonical_event_id=e.canonical_event_id AND k.id<>e.id
                     WHERE e.id=? AND e.suppression_status='duplicate' ORDER BY k.id",
                )
                .bind(source)
                .fetch_all(&mut self.source)
                .await?
                .into_iter()
                .find(|id| self.said.contains_key(id));
                if keeper.is_none() {
                    return Ok(None);
                }
                *found = keeper;
            }
        }
        if from[1].is_some() {
            return Ok(Some(from));
        }
        let named = row
            .text("reply_to_message_id")
            .map(str::to_owned)
            .or_else(|| {
                let parts = row.json("segments_json")?;
                let part = parts
                    .as_array()?
                    .iter()
                    .find(|part| part["type"] == "reply")?;
                let data = &part["data"];
                [&data["id"], &data["message_id"]]
                    .into_iter()
                    .find(|id| !id.is_null())
                    .map(|id| id.as_str().map_or_else(|| id.to_string(), str::to_owned))
            });
        let Some(native) = named else {
            return Ok(Some(from));
        };
        let entry = &self.places[place as usize].entry;
        if self.barred_numbers.contains(&(place, native.clone())) {
            return Ok(None);
        }
        let known: Vec<i64> = sqlx::query_scalar(
            "SELECT DISTINCT e.id FROM event_locators l JOIN events e ON e.id=l.event_id WHERE l.native_id=? AND e.entry_id=? LIMIT 2",
        )
        .bind(&native)
        .bind(entry)
        .fetch_all(db)
        .await?;
        Ok(match known.as_slice() {
            [only] => Some([from[0], Some(*only)]),
            _ => None,
        })
    }

    /// Whether a message may come at all. Nothing is guessed: what was taken back, what somebody else may
    /// have said or heard, and Yuki's answers to either stay in the Python database. `said` has the ones that
    /// came, so whatever names another finds nothing.
    async fn admit(
        &mut self,
        db: &mut SqliteConnection,
        row: &Row,
        id: i64,
    ) -> Result<Option<Admitted>> {
        let found = self.admissible(db, row, id).await?;
        if found.is_none()
            && row.string("suppression_status") != "duplicate"
            && let Some(native) = row.text("native_message_id")
            && let Some(place) = self
                .conversations
                .get(&row.string("canonical_conversation_id"))
        {
            self.barred_numbers.insert((*place, native.to_owned()));
        }
        Ok(found)
    }

    async fn admissible(
        &mut self,
        db: &mut SqliteConnection,
        row: &Row,
        id: i64,
    ) -> Result<Option<Admitted>> {
        if self.barred.contains(&id) {
            self.leave("chat_events", "left_out_taken_back", id);
            return Ok(None);
        }
        let conversation = row.string("canonical_conversation_id");
        let Some(place) = self.conversations.get(&conversation).copied() else {
            self.leave("chat_events", "left_out_no_conversation", id);
            return Ok(None);
        };
        if row.string("event_kind") != "message" {
            self.leave("chat_events", "left_out_a_notice_from_outside", id);
            return Ok(None);
        }
        if row.string("suppression_status") == "duplicate" {
            self.count("chat_events", "left_out_heard_twice");
            return Ok(None);
        }
        let yuki = row.string("author_kind") == "yuki";
        let person = row.text("author_person_id").map(str::to_owned);
        if !yuki && person.is_none() {
            self.leave("chat_events", "left_out_author_is_not_a_person", id);
            return Ok(None);
        }
        let from = if yuki {
            let Some(from) = self.answers(db, row, place).await? else {
                self.leave("chat_events", "left_out_answers_one_that_stays_behind", id);
                return Ok(None);
            };
            from
        } else {
            let cause = row.number("caused_by_event_id");
            [cause.filter(|cause| self.said.contains_key(cause)), None]
        };
        let occurred = row.time("occurred_at");
        let observed = row
            .time("observed_at")
            .or(occurred)
            .ok_or_else(|| crate::refused("chat_events.observed_at cannot be read"))?;
        let Some(bot) = self.receiver(row, place, yuki, observed) else {
            self.leave("chat_events", "left_out_its_bot_is_not_proven", id);
            return Ok(None);
        };
        let author = match &person {
            None => Some(bot.clone()),
            Some(person) => self.author(row, person, place, &bot.platform, observed),
        };
        let Some(author) = author else {
            self.leave("chat_events", "left_out_account_unknown", id);
            return Ok(None);
        };
        Ok(Some(Admitted {
            place,
            yuki,
            bot,
            author,
            from,
            occurred,
            observed,
        }))
    }

    async fn message(
        &mut self,
        db: &mut SqliteConnection,
        row: &Row,
        id: i64,
        message: Admitted,
    ) -> Result<()> {
        let Admitted {
            place: index,
            yuki,
            bot,
            author,
            from,
            occurred,
            observed,
        } = message;
        let native = row.text("native_message_id").map(str::to_owned);
        let parts = row.json("segments_json");
        let parts = parts.as_ref().and_then(Value::as_array);
        let mut segments = match parts {
            Some(parts) => self.segments(parts),
            None => vec![Segment::Text {
                text: row.string("content"),
            }],
        };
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
        let place = &self.places[index as usize];
        let entry = place.entry.clone();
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
        let generation = if id > place.floor {
            place.generation
        } else {
            (place.generation - 1).max(1)
        };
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
        // A platform can use one number twice. These are two messages, and the first has the key.
        let taken: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM events WHERE source_scope=? AND source_key=?)",
        )
        .bind(&scope)
        .bind(&frame.source)
        .fetch_one(&mut *db)
        .await?;
        if taken {
            frame.source = format!("python:{id}");
            self.count("chat_events", "also_shares_its_number_with_an_earlier_one");
        }
        let mut mentions = self.mentions(&frame, parts, &bot.platform, (occurred, observed));
        let gone = self.withhold(&mut frame, parts, &mut mentions, &bot.platform);
        // An answer can say the name of somebody who was taken out of what it answers.
        let answers: Vec<i64> = from.into_iter().flatten().filter(|_| yuki).collect();
        let mut names = self.names(&answers);
        let repeated = !may_stay(&names, &shown(&frame));
        if repeated {
            crate::privacy::mentions::withhold(
                &mut frame,
                &mut mentions,
                &BTreeSet::new(),
                names.clone(),
            );
            if !may_stay(&names, &shown(&frame)) {
                frame.text = Some(FORGOTTEN.into());
                frame.segments = vec![Segment::Text {
                    text: FORGOTTEN.into(),
                }];
                mentions.clear();
            }
        }
        if gone.is_some() || repeated || has_mark(row) {
            self.cut.insert(id);
            self.count("chat_events", "also_named_somebody_who_was_forgotten");
        }
        names.extend(gone.unwrap_or_default());
        if !names.is_empty() {
            self.withheld.insert(id, names);
        }
        let replies = frame
            .segments
            .iter()
            .any(|segment| matches!(segment, Segment::Reply { .. }));
        sqlx::query(
            "INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,occurred_at,observed_at,envelope,mentions,observed_generation)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        )
        .bind(id)
        .bind(&scope)
        .bind(&frame.source)
        .bind(&entry)
        .bind(&author.account)
        .bind(author.person.as_ref().filter(|_| !yuki))
        .bind(&author.id)
        .bind(&bot.id)
        .bind(occurred)
        .bind(observed)
        .bind(serde_json::to_string(&frame)?)
        .bind(json!(mentions).to_string())
        .bind(generation)
        .execute(&mut *db)
        .await?;
        if let Some(native) = &native {
            sqlx::query("INSERT INTO event_locators(event_id,receiver,native_id) VALUES(?,?,?)")
                .bind(id)
                .bind(&bot.id)
                .bind(native)
                .execute(&mut *db)
                .await?;
        }
        let answered = row
            .number("reply_to_event_id")
            .filter(|target| *target < id)
            .filter(|target| {
                self.said
                    .get(target)
                    .is_some_and(|said| said.place == index)
            });
        self.reply(db, replies, id, answered).await?;
        // A platform's link has expired by now, and nothing may be fetched because of an upgrade.
        sqlx::query(
            "UPDATE media_sources SET state='expired' WHERE event=? AND state='unprepared'",
        )
        .bind(id)
        .execute(&mut *db)
        .await?;
        self.transcripts(db, row, id, answered).await?;
        if row.text("visual_summary").is_some() {
            self.count("chat_events", "also_had_an_image_description_left_out");
        }
        let person = if yuki {
            None
        } else {
            author.person.as_deref().map(|person| self.intern(person))
        };
        if yuki {
            // Its answer names both, so forgetting either takes it along.
            self.sent(
                db,
                row,
                id,
                index,
                &bot.id,
                (native, generation, from, frame.text.take()),
            )
            .await?;
        } else {
            self.heard(db, id, index).await?;
        }
        self.said.insert(
            id,
            Said {
                place: index,
                person,
                cause: from[0],
                answered: from[1],
            },
        );
        let place = &mut self.places[index as usize];
        if id <= place.floor {
            place.before = Some(id);
        }
        self.count("chat_events", "added");
        Ok(())
    }

    /// The Bot that received a message, or that said it: the one the message names, else the one with its
    /// number at that time. A message that names two different ones proves neither.
    fn receiver(&self, row: &Row, place: u32, yuki: bool, at: i64) -> Option<Stage> {
        let place = &self.places[place as usize];
        let home = place.bot.as_ref().and_then(|bot| self.stages.get(bot));
        let platform = match (&place.group, home) {
            (Some(group), _) => {
                let key: Value = serde_json::from_str(group).ok()?;
                key[0].as_str()?.to_owned()
            }
            (None, home) => home?.platform.clone(),
        };
        let is_bot = |stage: &Stage| stage.person.is_none() && stage.platform == platform;
        let number = row.text("bot_user_id");
        let same_number: &[String] = number.map_or(&[], |n| self.numbered(&platform, n));
        let named = if yuki {
            row.text("author_presence_id")
                .or(row.text("ingress_presence_id"))
        } else {
            row.text("ingress_presence_id")
        };
        let stage = match (named, home) {
            (Some(id), _) => {
                let stage = self.stages.get(id).filter(|stage| is_bot(stage))?;
                // Another Bot's number. One nobody has here says nothing.
                let mut bots = same_number.iter().filter_map(|id| self.stages.get(id));
                if bots.any(|bot| is_bot(bot) && bot.account != stage.account) {
                    return None;
                }
                stage
            }
            // Another platform's Bot can be written down under a number that is not its account's.
            (None, Some(home))
                if number.is_none() || (platform != "qq" && same_number.is_empty()) =>
            {
                home
            }
            (None, _) => self.period(same_number, at, true, is_bot)?,
        };
        home.is_none_or(|home| home.account == stage.account)
            .then(|| stage.clone())
    }

    /// The account a person wrote with, as it was theirs then.
    fn author(
        &self,
        row: &Row,
        person: &str,
        place: u32,
        platform: &str,
        at: i64,
    ) -> Option<Stage> {
        if let Some(actor) = &self.places[place as usize].actor {
            return self
                .stages
                .get(actor)
                .filter(|stage| {
                    stage
                        .person
                        .as_deref()
                        .is_some_and(|owner| self.same(owner, person))
                })
                .cloned();
        }
        let number = self.numbered(platform, row.text("sender_user_id")?);
        self.period(number, at, true, |stage| {
            stage.person.as_deref() == Some(person)
        })
        .or_else(|| {
            self.period(number, at, true, |stage| {
                stage
                    .person
                    .as_deref()
                    .is_some_and(|owner| self.same(owner, person))
            })
        })
        .cloned()
    }

    /// A message by a person: read, answered long ago, and never to be answered again.
    async fn heard(&mut self, db: &mut SqliteConnection, event: i64, index: u32) -> Result<()> {
        let place = &self.places[index as usize];
        let execution = match &place.heard {
            Some(execution) => execution.clone(),
            None => {
                let (entry, window) = (place.entry.clone(), place.generation);
                let origin = format!("python-upgrade:entry:{entry}");
                let execution = self.execution(db, &origin, &entry, &[]).await?;
                turn(db, &execution, &entry, window, &origin).await?;
                self.places[index as usize].heard = Some(execution.clone());
                execution
            }
        };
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
    async fn sent(
        &mut self,
        db: &mut SqliteConnection,
        row: &Row,
        event: i64,
        index: u32,
        bot: &str,
        (native, window, from, text): Sent,
    ) -> Result<()> {
        let place = &self.places[index as usize];
        let entry = place.entry.clone();
        let actor = from[0]
            .and_then(|cause| self.speaker(self.said[&cause]))
            .or(place.person.as_deref())
            .unwrap_or(bot)
            .to_owned();
        let origin = format!("python-upgrade:sent:{event}");
        // Forgetting who asked also erases what they were answered.
        let execution = self
            .execution(
                db,
                &origin,
                &entry,
                &from.into_iter().flatten().collect::<Vec<_>>(),
            )
            .await?;
        turn(db, &execution, &entry, window, &origin).await?;
        let body = json!({"message":[{"type":"text","data":{"text":text}}]}).to_string();
        sqlx::query(
            "INSERT INTO operations(namespace,operation_id,action,target,payload,state,result) VALUES(?,'python','external','send','{}','confirmed','{}')",
        )
        .bind(&execution)
        .execute(&mut *db)
        .await?;
        super::untraced(db, &execution).await?;
        sqlx::query(
            "INSERT INTO social_outbound(stage,entry,locator,namespace,child,original_actor,body,echo_event,observed_at)
             SELECT ?1,?2,CASE WHEN EXISTS(SELECT 1 FROM social_outbound WHERE stage=?1 AND entry=?2 AND locator=?3) THEN NULL ELSE ?3 END,?4,'python',?5,?6,?7,?8",
        )
        .bind(bot)
        .bind(&entry)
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

    /// The previous image proved which message was answered. Only that proof counts: the platform may have
    /// given the same number to another message, which the store would link by itself. Without it the
    /// reference stays, marked as pointing outside, and shows no picture of anybody.
    async fn reply(
        &mut self,
        db: &mut SqliteConnection,
        replies: bool,
        event: i64,
        answered: Option<i64>,
    ) -> Result<()> {
        if !replies && answered.is_none() {
            return Ok(());
        }
        sqlx::query("DELETE FROM media_handles WHERE event=?1 AND source<>?1")
            .bind(event)
            .execute(&mut *db)
            .await?;
        sqlx::query(
            "INSERT INTO event_reply_links(event,target,state) VALUES(?1,?2,?3) ON CONFLICT(event) DO UPDATE SET target=?2,state=?3",
        )
        .bind(event)
        .bind(answered)
        .bind(if answered.is_some() { "linked" } else { "external" })
        .execute(&mut *db)
        .await?;
        if answered.is_some() {
            sqlx::query(
                "INSERT OR IGNORE INTO media_handles SELECT * FROM media_reply_slots WHERE event=?",
            )
            .bind(event)
            .execute(&mut *db)
            .await?;
            self.count("chat_events", "also_linked_to_what_it_answers");
        } else {
            self.leave(
                "chat_events",
                "also_answers_a_message_that_is_not_there",
                event,
            );
        }
        Ok(())
    }

    /// What was heard in a recording belongs to the message with the recording. Upstream wrote what the
    /// answered message had said into the answer too.
    async fn transcripts(
        &mut self,
        db: &mut SqliteConnection,
        row: &Row,
        event: i64,
        answered: Option<i64>,
    ) -> Result<()> {
        if row.text("audio_transcript").is_none() {
            return Ok(());
        }
        let parts = row.json("audio_transcript");
        let Some(parts) = parts.as_ref().and_then(Value::as_array) else {
            self.leave("chat_events", "also_had_a_transcript_of_nobody", event);
            return Ok(());
        };
        for part in parts {
            let source = match part["source"].as_str() {
                Some("current") => Some(event),
                Some("reply") => answered,
                _ => None,
            };
            let mut text = part["text"].as_str().map(str::to_owned);
            if let (Some(source), Some(said)) = (source, &text) {
                // Whoever was taken out of the message is out of its recording too.
                text = without(&self.names(&[source, event]), said);
                if text.is_none() {
                    self.leave(
                        "chat_events",
                        "also_lost_a_transcript_that_names_somebody_who_was_forgotten",
                        event,
                    );
                    continue;
                }
            }
            let added = match (source, part["segment_index"].as_i64(), text) {
                (Some(source), Some(segment), Some(text)) if !text.is_empty() => sqlx::query(
                    "INSERT OR IGNORE INTO history_transcripts(source,segment,text) SELECT ?1,?2,?3 FROM events e
                     JOIN json_each(e.envelope,'$.segments') s ON s.key=?2 WHERE e.id=?1 AND json_extract(s.value,'$.kind') IN('record','audio')",
                )
                .bind(source)
                .bind(segment)
                .bind(text)
                .execute(&mut *db)
                .await?
                .rows_affected()
                    > 0,
                _ => false,
            };
            if !added && (source.is_none() || source == Some(event)) {
                self.leave("chat_events", "also_had_a_transcript_of_nobody", event);
            }
        }
        Ok(())
    }

    fn segments(&self, parts: &[Value]) -> Vec<Segment> {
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
                        // Other platforms have no such field. The number is the one of the account.
                        let account = data["account_id"]
                            .as_str()
                            .filter(|id| self.periods.contains_key(*id))
                            .or_else(|| {
                                let stage = ["assignment_id", "presence_id"]
                                    .iter()
                                    .find_map(|name| self.stages.get(data[*name].as_str()?))?;
                                (stage.person.is_none() && data["account_id"].is_null())
                                    .then_some(stage.account.as_str())
                            });
                        let number = text(&data["source"]["data"]["qq"])
                            .or(any(&["qq"]))
                            .map(|number| crate::identity::native("qq", &number).to_owned())
                            .or_else(|| self.natives.get(account?).cloned());
                        let whole =
                            |name: &str| data[name].as_u64().and_then(|n| usize::try_from(n).ok());
                        Segment::Mention {
                            account: account.map(str::to_owned),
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
                        None => Segment::Opaque {
                            kind: kind.into(),
                            card: None,
                        },
                    },
                    "face" => match any(&["id"]) {
                        Some(id) => Segment::Face {
                            id,
                            label: any(&["name", "label"]),
                        },
                        None => Segment::Opaque {
                            kind: kind.into(),
                            card: None,
                        },
                    },
                    _ if MEDIA.contains(&kind) || kind == "forward" => Segment::Media {
                        kind: kind.into(),
                        reference: any(&["file", "file_id", "url", "id"]).unwrap_or_default(),
                        onebot: None,
                        sticker: None,
                        name: any(&["name", "filename"]),
                    },
                    _ => Segment::Opaque {
                        kind: kind.into(),
                        card: None,
                    },
                }
            })
            .collect()
    }

    /// Who each mention named when it was sent, as admission records it. What was written down then comes
    /// first; the number alone names whoever had it at that time, and nobody when that is not sure.
    fn mentions(
        &self,
        frame: &Frame,
        parts: Option<&Vec<Value>>,
        platform: &str,
        (occurred, observed): (Option<i64>, i64),
    ) -> Vec<Value> {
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
            let saved = parts
                .and_then(|parts| parts.get(index))
                .map_or(&NOTHING, |part| &part["data"]);
            let person = saved["person_id"].as_str();
            let stage = if let Some(id) = saved["assignment_id"]
                .as_str()
                .or(saved["presence_id"].as_str())
            {
                self.stages.get(id).filter(|stage| {
                    account.as_ref().is_none_or(|id| *id == stage.account)
                        && person.is_none_or(|person| {
                            stage
                                .person
                                .as_deref()
                                .is_some_and(|owner| self.same(owner, person))
                        })
                })
            } else {
                let candidates: &[String] = match (saved["account_id"].as_str(), native) {
                    (Some(id), _) => self.periods.get(id).map_or(&[], Vec::as_slice),
                    (None, Some(number)) => self.numbered(platform, number),
                    (None, None) => &[],
                };
                // Without its own time a message proves none of several owners.
                let candidates: &[String] = match (occurred, candidates) {
                    (None, [_, _, ..]) => &[],
                    _ => candidates,
                };
                let at = occurred.unwrap_or(observed);
                self.period(candidates, at, person.is_some(), |stage| {
                    person.is_none_or(|person| {
                        stage
                            .person
                            .as_deref()
                            .is_some_and(|owner| self.same(owner, person))
                    })
                })
            };
            found.push(json!({"position":span.as_ref().map_or(index,|s|s.segment),
                "text_start":span.as_ref().map(|s|s.start),"text_end":span.as_ref().map(|s|s.end),
                "native":native,"label":label,"account":stage.map(|s|&s.account).or(account.as_ref()),
                "assignment":stage.map(|s|&s.id),"original":stage.and_then(|s|s.person.as_ref())}));
        }
        found
    }

    /// Take out of a message whoever the previous image had forgotten. It replaced their number and their id,
    /// but not the name shown for them, neither in the mention nor in the text around it.
    fn withhold(
        &self,
        frame: &mut Frame,
        parts: Option<&Vec<Value>>,
        mentions: &mut [Value],
        platform: &str,
    ) -> Option<Names> {
        let mut hits = BTreeSet::new();
        let mut names = Names::new();
        let mut number = 0;
        for (index, segment) in frame.segments.iter().enumerate() {
            let Segment::Mention {
                native,
                label,
                span,
                ..
            } = segment
            else {
                continue;
            };
            let data = parts
                .and_then(|parts| parts.get(index))
                .map_or(&NOTHING, |part| &part["data"]);
            if self.forgotten(data, native.as_deref(), platform) {
                hits.insert(number);
                for name in [
                    Some(label.as_str()),
                    data["display_name"].as_str(),
                    data["name"].as_str(),
                ]
                .into_iter()
                .flatten()
                {
                    names.insert(name.trim_start_matches('@').to_owned());
                }
                // The words that stood for them, whatever they were.
                if let (Some(span), Some(text)) = (span, &frame.text) {
                    let said: String = text
                        .chars()
                        .skip(span.start)
                        .take(span.end.saturating_sub(span.start))
                        .collect();
                    names.insert(said.trim_start_matches('@').to_owned());
                }
            }
            number += 1;
        }
        if hits.is_empty() {
            return None;
        }
        names.retain(|name| !name.trim().is_empty() && name != FORGOTTEN);
        cut(frame, &hits);
        crate::privacy::mentions::withhold(frame, mentions, &hits, names.clone());
        Some(names)
    }

    /// Whether a mention was of somebody who is not here any more: what identified them was replaced, or names
    /// a person, a period or an account that belongs to nobody.
    fn forgotten(&self, data: &Value, native: Option<&str>, platform: &str) -> bool {
        let person = data["person_id"].as_str();
        let stage = data["assignment_id"]
            .as_str()
            .or(data["presence_id"].as_str());
        let account = data["account_id"].as_str();
        [person, stage, account, native].contains(&Some(FORGOTTEN))
            || person.is_some_and(|id| !self.roots.contains_key(id))
            || stage.is_some_and(|id| !self.stages.contains_key(id))
            || account.is_some_and(|id| !self.periods.contains_key(id))
            || native.is_some_and(|number| {
                let number = crate::identity::native(platform, number);
                self.abandoned
                    .contains(&(platform.to_owned(), number.to_owned()))
            })
    }
}

/// What made Yuki speak, and what she answered.
type Sources = [Option<i64>; 2];
/// Its number on the platform, its window, what it answers and its words as they stand here.
type Sent = (Option<String>, i64, Sources, Option<String>);
/// The number, the period or account of the receiving Bot, the message and when it was sent and seen, then the
/// number of that Bot, the conversation, whether Yuki wrote it, and the number of who did.
type Key = (
    i64,
    String,
    Option<String>,
    Option<String>,
    i64,
    Option<String>,
    Option<String>,
    Option<String>,
    Option<String>,
    bool,
    Option<String>,
);

/// A group's own number, whatever account space its key names.
pub(crate) fn room(space: &str) -> String {
    serde_json::from_str::<[String; 3]>(space).map_or_else(|_| space.to_owned(), |[.., own]| own)
}

/// Whether the previous image had already taken somebody out of a message.
fn has_mark(row: &Row) -> bool {
    ["content", "segments_json"]
        .iter()
        .any(|name| row.text(name).is_some_and(|text| text.contains(FORGOTTEN)))
}
/// Put the mark in place of what stands in the text for these mentions, wherever the words around it begin. The
/// name is looked for as a whole word afterwards, and here it need not be one.
fn cut(frame: &mut Frame, hits: &BTreeSet<usize>) {
    let Some(text) = &mut frame.text else {
        return;
    };
    let mut spans: Vec<&mut Span> = Vec::new();
    let mut theirs = Vec::new();
    let mentioned = frame
        .segments
        .iter_mut()
        .filter_map(|segment| match segment {
            Segment::Mention { span, .. } => Some(span),
            _ => None,
        });
    for (number, span) in mentioned.enumerate() {
        if let Some(span) = span {
            if hits.contains(&number) {
                theirs.push((span.start, span.end));
            }
            spans.push(span);
        }
    }
    theirs.sort_unstable();
    for (start, end) in theirs.into_iter().rev() {
        let mut chars: Vec<char> = text.chars().collect();
        if start >= end || end > chars.len() {
            continue;
        }
        let at = usize::from(chars[start] == '@');
        drop(chars.splice(start + at..end, FORGOTTEN.chars()));
        *text = chars.into_iter().collect();
        let after = start + at + FORGOTTEN.chars().count();
        for span in &mut spans {
            if span.end >= end {
                span.end = after + (span.end - end);
            }
            if span.start >= end {
                span.start = after + (span.start - end);
            }
        }
    }
}
/// Every word a reader of the message sees.
fn shown(frame: &Frame) -> String {
    let mut words = frame.text.clone().unwrap_or_default();
    for segment in &frame.segments {
        words.push(' ');
        match segment {
            Segment::Text { text } => words.push_str(text),
            Segment::Mention { label, .. } => words.push_str(label),
            _ => {}
        }
    }
    words
}

async fn turn(
    db: &mut SqliteConnection,
    execution: &str,
    entry: &str,
    window: i64,
    origin: &str,
) -> Result<()> {
    sqlx::query("INSERT INTO main_turns(execution,conversation,window,origin,ready_after) VALUES(?,?,?,?,0)")
        .bind(execution)
        .bind(entry)
        .bind(window)
        .bind(origin)
        .execute(db)
        .await?;
    Ok(())
}
