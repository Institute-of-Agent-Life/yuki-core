use crate::{
    Result,
    identity::{assignment, entry, new_id},
    ingress::{
        group_recovery,
        reading::{self, Ask},
        space_name,
    },
    privacy::mentions,
    store::{Mutation, Store},
};
use clap::Subcommand;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

#[derive(Subcommand, Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub enum Action {
    /// A normalized platform envelope, supplied over protected local IPC.
    Record {
        frame: String,
        #[arg(long)]
        accept: bool,
    },
    Claim {
        event: i64,
    },
    Pending,
}

#[derive(Clone, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    Message,
    Edit,
    Recall,
    Data,
    Echo,
}

#[derive(Clone, Serialize, Deserialize, PartialEq)]
pub struct Span {
    pub segment: usize,
    pub start: usize,
    pub end: usize,
}

/// Native locator only. The conversation is always derived from the stored event.
#[derive(Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct OneBotFile {
    pub file_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub busid: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub file_hash: Option<String>,
}

#[derive(Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum Segment {
    Text {
        text: String,
    },
    Mention {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        account: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        native: Option<String>,
        label: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        span: Option<Span>,
    },
    Media {
        kind: String,
        reference: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        onebot: Option<Box<OneBotFile>>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        sticker: Option<Sticker>,
        /// What the sender's file was called.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        name: Option<String>,
    },
    Opaque {
        kind: String,
        /// What a share card says.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        card: Option<Box<Card>>,
    },
    Face {
        id: String,
        label: Option<String>,
    },
    Reply {
        native_id: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        snapshot: Option<ReplySnapshot>,
    },
}

/// A share card's words, bounded, and where it leads.
#[derive(Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Card {
    pub text: String,
    pub summary: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub url: Option<String>,
}

/// The platform said this image is a sticker, and what it calls it.
#[derive(Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Sticker {
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub summary: String,
}

#[derive(Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Sender {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub nickname: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub card: Option<String>,
}

/// What arrived under a number that is already another message's. The first one stays as it is.
#[derive(Debug)]
pub(crate) struct Conflict(&'static str);
impl std::fmt::Display for Conflict {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}
impl std::error::Error for Conflict {}

#[derive(Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Frame {
    pub source: String,
    pub native_id: Option<String>,
    pub account: String,
    pub bot_stage: String,
    pub space: Option<String>,
    pub topic: Option<String>,
    pub occurred: Option<i64>,
    pub observed: i64,
    pub kind: Kind,
    pub segments: Vec<Segment>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sender: Option<Sender>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reply_bot: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub answer_work_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
    /// The group's display name as the platform sent it. Admission moves it to the group's directory
    /// row, so no stored envelope carries it and a renamed group's redelivery is still the same one.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub group_name: Option<String>,
}

/// What a quote says of a message that is not stored. It names no accounts.
#[derive(Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct ReplySnapshot {
    #[serde(default)]
    pub text: String,
    #[serde(default)]
    pub segments: Vec<String>,
    #[serde(default)]
    pub attachments: Vec<String>,
    /// The number of whoever wrote what is quoted, by which their being forgotten finds these words. Never shown.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub author: Option<String>,
    /// The attachments of a quoted message that this Host never stored. They are the reply's to read.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub media: Vec<QuotedMedia>,
    /// The platform said that one of this deployment's Bots wrote it.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub ours: bool,
}

#[derive(Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct QuotedMedia {
    /// Which attachment of the quoted message it is.
    pub slot: usize,
    pub kind: String,
    pub reference: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub onebot: Option<Box<OneBotFile>>,
}

impl Frame {
    /// An event stored before stickers were told apart is still the same event when it arrives
    /// again. Says whether anything was set aside.
    fn unmark_stickers(&mut self, stored: &Self) -> bool {
        let mut unmarked = false;
        for (mine, theirs) in self.segments.iter_mut().zip(&stored.segments) {
            if let (
                Segment::Media { sticker, name, .. },
                Segment::Media {
                    sticker: marked,
                    name: named,
                    ..
                },
            ) = (mine, theirs)
            {
                if marked.is_none() {
                    unmarked |= sticker.take().is_some();
                }
                // Nor did it store what a file was called.
                if named.is_none() {
                    unmarked |= name.take().is_some();
                }
            }
        }
        unmarked
    }

    /// What was read from elsewhere when the event was stored is not read again when it arrives again: the names of
    /// whom it mentions, the message it quotes, and the file names an earlier version wrote into the text. Says
    /// whether anything was taken from the stored event.
    fn as_stored(&mut self, stored: &Self) -> bool {
        let mut taken = self.unmark_stickers(stored);
        for (mine, theirs) in self.segments.iter_mut().zip(&stored.segments) {
            match (mine, theirs) {
                (Segment::Mention { label: mine, .. }, Segment::Mention { label: theirs, .. })
                    if mine.is_empty() && !theirs.is_empty() =>
                {
                    mine.clone_from(theirs);
                    taken = true;
                }
                (
                    Segment::Reply { snapshot: mine, .. },
                    Segment::Reply {
                        snapshot: Some(theirs),
                        ..
                    },
                ) if mine.is_none() => {
                    *mine = Some(theirs.clone());
                    taken = true;
                }
                // Another address of the same picture: the platform signs each one anew.
                (
                    Segment::Media {
                        kind: mine_kind,
                        reference: mine,
                        ..
                    },
                    Segment::Media {
                        kind,
                        reference: theirs,
                        ..
                    },
                ) if *mine_kind == *kind
                    && matches!(kind.as_str(), "image" | "video")
                    && *mine != *theirs
                    && crate::media::is_address(mine.as_str()) =>
                {
                    mine.clone_from(theirs);
                    taken = true;
                }
                _ => {}
            }
        }
        if let (Some(mine), Some(theirs)) = (&self.text, &stored.text)
            && mine != theirs
            && *mine == unnamed_files(theirs)
        {
            self.text = Some(theirs.clone());
            for (mine, theirs) in self.segments.iter_mut().zip(&stored.segments) {
                if let (
                    Segment::Mention { span: mine, .. },
                    Segment::Mention { span: theirs, .. },
                ) = (mine, theirs)
                {
                    mine.clone_from(theirs);
                }
            }
            taken = true;
        }
        taken
    }

    fn without_reply_snapshot(&self) -> Self {
        let mut f = self.clone();
        for segment in &mut f.segments {
            if let Segment::Reply { snapshot, .. } = segment {
                *snapshot = None;
            }
        }
        f
    }

    async fn admitted_envelope(
        &self,
        conn: &mut SqliteConnection,
        entry: Option<&str>,
    ) -> Result<String> {
        let mut replies = self.segments.iter().filter_map(|segment| {
            if let Segment::Reply {
                native_id,
                snapshot,
            } = segment
            {
                Some((native_id, snapshot))
            } else {
                None
            }
        });
        if let Some((native, Some(snapshot))) = replies.next() {
            if snapshot.segments.len() > 256
                || snapshot.attachments.len() > 256
                || snapshot.media.len() > 256
                || serde_json::to_vec(snapshot)?.len() > 65536
            {
                return Err("reply snapshot exceeds display limit".into());
            }
            let linked:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM event_locators l JOIN events t ON t.id=l.event_id JOIN assignments heard ON heard.id=l.receiver
                  JOIN assignments now ON now.account_id=heard.account_id WHERE now.id=? AND l.native_id=? AND t.entry_id=?)")
                .bind(&self.bot_stage).bind(native).bind(entry).fetch_one(conn).await?;
            if linked || replies.next().is_some() || entry.is_none() {
                return Ok(serde_json::to_string(&self.without_reply_snapshot())?);
            }
        } else if replies.next().is_some() {
            return Ok(serde_json::to_string(&self.without_reply_snapshot())?);
        }
        Ok(serde_json::to_string(self)?)
    }
}

/// A text whose attachment markers name no file.
fn unnamed_files(text: &str) -> String {
    static NAMED: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
    NAMED
        .get_or_init(|| {
            regex::Regex::new(r"\[(图片|视频|文件)附件(\d+)：[^\]\n]*\]").expect("a fixed pattern")
        })
        .replace_all(text, "[$1附件$2]")
        .into_owned()
}

impl Frame {
    fn source_scope(&self, stage: Option<&str>) -> Result<String> {
        if self.source.is_empty()
            || self.space.as_deref() == Some("")
            || self.topic.as_deref() == Some("")
        {
            return Err("empty source, space or topic key".into());
        }
        let (kind, scope) = match &self.space {
            Some(space) => ("group", space.as_str()),
            None => match stage {
                Some(stage) => ("private", stage),
                None => ("account_only", self.account.as_str()),
            },
        };
        Ok(serde_json::to_string(&(
            kind,
            scope,
            &self.topic,
            &self.bot_stage,
        ))?)
    }

    fn ordinary(&self) -> bool {
        self.kind == Kind::Message
            && self.segments.iter().any(|s| match s {
                Segment::Text { text } => !self.text.as_deref().unwrap_or(text).trim().is_empty(),
                Segment::Mention {
                    account, native, ..
                } => account.is_some() || native.is_some(),
                Segment::Opaque { card, .. } => card.is_some(),
                Segment::Media {
                    kind, reference, ..
                } => kind == "forward" || !reference.is_empty(),
                Segment::Face { id, .. } => !id.is_empty(),
                Segment::Reply { native_id, .. } => !native_id.is_empty(),
            })
    }
}

#[derive(PartialEq)]
pub struct Facts {
    stage: Option<String>,
    actor: Option<String>,
    current: bool,
    mentions: Value,
}

async fn enabled(conn: &mut SqliteConnection, person: Option<&str>) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM persons p JOIN persons r ON r.id=coalesce(p.current_root,p.id)
      WHERE p.id=? AND p.enabled AND r.enabled)",
    )
    .bind(person)
    .fetch_one(conn)
    .await?)
}

/// Whether this message is from an account that is paused now, or whose person is. Upstream drops one. So is one
/// that somebody forgotten since sent while the account was theirs.
pub(crate) async fn paused(conn: &mut SqliteConnection, f: &Frame) -> Result<bool> {
    let actor = assignment::resolve(conn, &f.account, f.observed, f.occurred).await?;
    let person = actor["original"].as_str();
    Ok(match actor["status"].as_str() {
        Some("disabled") => person.is_some(),
        Some("active") => person.is_some() && !enabled(conn, person).await?,
        Some("ended") => {
            sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM forgotten_people WHERE person=?)")
                .bind(person)
                .fetch_one(conn)
                .await?
        }
        _ => false,
    })
}

async fn facts(conn: &mut SqliteConnection, f: &Frame) -> Result<Facts> {
    let bot=sqlx::query("SELECT b.status,b.ingest_eligible,receiver.platform,receiver.namespace FROM assignments b JOIN accounts receiver ON b.account_id=receiver.id
        JOIN accounts sender ON sender.platform=receiver.platform AND sender.namespace=receiver.namespace
        WHERE b.id=? AND b.kind='self' AND sender.id=?").bind(&f.bot_stage).bind(&f.account)
        .fetch_one(&mut *conn).await?;
    if !bot.try_get::<bool, _>("ingest_eligible")? {
        return Err("receiving presence is not eligible for ingest".into());
    }
    // A group named as [platform, namespace, id] is the receiving Bot's own: an official Bot and
    // OneBot with the same numbers never share a group.
    if let Some(Ok(Value::Array(address))) = f.space.as_deref().map(serde_json::from_str::<Value>)
        && (address.len() != 3
            || address[0].as_str() != Some(bot.try_get::<&str, _>("platform")?)
            || address[1].as_str() != Some(bot.try_get::<&str, _>("namespace")?))
    {
        return Err("frame group is outside its receiving Bot's namespace".into());
    }
    // OneBot's bare group values read as before; an official Bot never records one, so a bare
    // value and topic never put two platforms in one entry.
    if bot.try_get::<&str, _>("platform")? == "qq_official"
        && f.space
            .as_deref()
            .is_some_and(|space| !matches!(serde_json::from_str(space), Ok(Value::Array(_))))
    {
        return Err("an official QQ group needs its namespaced address".into());
    }
    let actor = assignment::resolve(conn, &f.account, f.observed, f.occurred).await?;
    let person = actor["original"].as_str();
    let current = enabled(conn, person).await?
        && bot.try_get::<String, _>("status")? == "active"
        && actor["status"] == "active"
        && actor["status_at_source"] == "active";
    let mut mentions = Vec::new();
    for (index, segment) in f.segments.iter().enumerate() {
        if let Segment::Mention {
            account,
            native,
            label,
            span,
        } = segment
        {
            let resolved = if let Some(id) = account {
                let scoped:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM accounts a
                    JOIN accounts s ON a.platform=s.platform AND a.namespace=s.namespace WHERE a.id=? AND s.id=?)")
                    .bind(id).bind(&f.account).fetch_one(&mut *conn).await?;
                if scoped {
                    assignment::resolve(conn, id, f.observed, f.occurred).await?
                } else {
                    Value::Null
                }
            } else {
                Value::Null
            };
            mentions.push(
                json!({"position":span.as_ref().map_or(index,|s|s.segment),"text_start":span.as_ref().map(|s|s.start),"text_end":span.as_ref().map(|s|s.end),"native":native,"label":label,"account":account,
                "assignment":resolved["assignment"],"original":resolved["original"]}),
            );
        }
    }
    Ok(Facts {
        stage: actor["assignment"].as_str().map(str::to_string),
        actor: person.map(str::to_string),
        current,
        mentions: json!(mentions),
    })
}

pub(crate) async fn from_gateway(
    conn: &mut SqliteConnection,
    frame: Frame,
    accept: bool,
) -> Result<(Value, bool)> {
    let (frame, group_name, typed) = canonical(conn, frame).await?;
    let prepared = facts(conn, &frame).await?;
    apply(
        conn,
        &Admission {
            frame,
            group_name,
            accept,
            prepared,
            shared_image: None,
            heard: None,
            typed,
        },
    )
    .await
}
pub async fn record(store: &Store, frame: Frame, accept: bool) -> Result<Value> {
    record_scoped(store, frame, accept, None, None).await
}

pub(crate) async fn record_scoped(
    store: &Store,
    frame: Frame,
    accept: bool,
    shared_image: Option<String>,
    heard: Option<(String, String)>,
) -> Result<Value> {
    let (frame, group_name, typed, prepared) = {
        let mut conn = store.readers().acquire().await?;
        let (frame, group_name, typed) = canonical(&mut conn, frame).await?;
        let prepared = facts(&mut conn, &frame).await?;
        (frame, group_name, typed, prepared)
    };
    store
        .write(Mutation::Ingress(Box::new(Admission {
            frame,
            group_name,
            accept,
            prepared,
            shared_image,
            heard,
            typed,
        })))
        .await
}

pub async fn invoke(store: &Store, action: Action) -> Result<Value> {
    match action {
        Action::Record { frame, accept } => {
            record(store, serde_json::from_str(&frame)?, accept).await
        }
        Action::Claim { event } => store.write(Mutation::Claim(event)).await,
        Action::Pending => {
            let events: Vec<i64> = sqlx::query_scalar(
                "SELECT s.event_id FROM accepted_sources s LEFT JOIN executions x
                ON x.source=s.event_id WHERE x.id IS NULL AND NOT EXISTS(SELECT 1 FROM main_inputs WHERE event=s.event_id) AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=s.event_id) ORDER BY s.event_id",
            )
            .fetch_all(store.readers())
            .await?;
            Ok(json!({"pending":events}))
        }
    }
}

pub struct Admission {
    frame: Frame,
    group_name: Option<String>,
    accept: bool,
    prepared: Facts,
    shared_image: Option<String>,
    /// The namespace and number of a QQ group that this Bot was the one to hear.
    heard: Option<(String, String)>,
    /// A credential taken out of the message, for this process's memory alone.
    typed: Option<String>,
}

async fn entry_for(
    conn: &mut SqliteConnection,
    f: &Frame,
    verified: &Facts,
    older: &[String],
) -> Result<Option<String>> {
    let Some(stage) = &verified.stage else {
        return Ok(None);
    };
    if let Some(space) = &f.space {
        // A group's open entry under its one spelling, else one stored under an older spelling of
        // the same group, so a group never gains a second entry by how it was spelled.
        for space in std::iter::once(space).chain(older) {
            let open: Option<String> = sqlx::query_scalar(
                "SELECT id FROM entries WHERE scope='group' AND space=? AND topic IS ? AND closed_at IS NULL",
            )
            .bind(space)
            .bind(&f.topic)
            .fetch_optional(&mut *conn)
            .await?;
            if open.is_some() {
                return Ok(open);
            }
        }
        let entry = entry::apply(
            conn,
            &entry::Action::Group {
                space: space.clone(),
                topic: f.topic.clone(),
            },
        )
        .await?;
        return Ok(entry["entry"].as_str().map(str::to_owned));
    }
    if verified.current {
        let entry = entry::apply(
            conn,
            &entry::Action::Private {
                actor: stage.clone(),
                bot: f.bot_stage.clone(),
                topic: f.topic.clone(),
            },
        )
        .await?;
        return Ok(entry["entry"].as_str().map(str::to_owned));
    }
    let known: Option<String> = sqlx::query_scalar(
        "SELECT id FROM entries WHERE actor_stage=? AND bot_stage=? AND topic IS ?
        ORDER BY closed_at IS NULL DESC,closed_at DESC LIMIT 1",
    )
    .bind(stage)
    .bind(&f.bot_stage)
    .bind(&f.topic)
    .fetch_optional(&mut *conn)
    .await?;
    if known.is_some() || f.kind != Kind::Message {
        return Ok(known);
    }
    // The first that is heard of somebody who had the account before. It is said in their conversation, which
    // ended with their time and takes no answer; whoever has the account now never sees it.
    let id = new_id(conn).await?;
    Ok(sqlx::query_scalar(
        "INSERT INTO entries(id,scope,actor_stage,bot_stage,topic,closed_at)
         SELECT ?1,'private',a.id,?3,?4,a.ended_at FROM assignments a JOIN persons p ON p.id=a.original_person
         WHERE a.id=?2 AND a.status='ended' AND NOT EXISTS(SELECT 1 FROM forgotten_people WHERE person=p.id)
         RETURNING id",
    )
    .bind(id)
    .bind(stage)
    .bind(&f.bot_stage)
    .bind(&f.topic)
    .fetch_optional(conn)
    .await?)
}

/// The frame with its group in the one spelling admission stores and keys it by, and apart from it
/// the group name it carried and a credential typed in it.
async fn canonical(
    conn: &mut SqliteConnection,
    mut frame: Frame,
) -> Result<(Frame, Option<String>, Option<String>)> {
    frame.space = group_recovery::canonical(conn, frame.space.as_deref(), &frame.bot_stage).await?;
    let group_name = frame.group_name.take();
    let typed = crate::commands::secrets::mask(&mut frame);
    Ok((frame, group_name, typed))
}

async fn stored(
    conn: &mut SqliteConnection,
    scope: &str,
    source: &str,
) -> Result<Option<sqlx::sqlite::SqliteRow>> {
    Ok(sqlx::query(
        "SELECT e.id,e.envelope,e.actor_stage,e.raw_actor,
        EXISTS(SELECT 1 FROM entries WHERE id=e.entry_id AND closed_at IS NULL) AS open_entry, (EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id) OR EXISTS(SELECT 1 FROM social_outbound WHERE echo_event=e.id AND body='{}')) AS erased
        FROM events e WHERE source_scope=? AND source_key=?",
    )
    .bind(scope)
    .bind(source)
    .fetch_optional(&mut *conn)
    .await?)
}

/// A message the previous image had received or sent already, whichever Bot brings it again and whichever key the
/// group has now: it is the one that was taken over, or one that stayed behind, and is not answered. A platform
/// can give one number to two messages, so the place, the direction and the sender must agree too, and the time where
/// both have one. Upstream looks at no time: a message without one is the one that was there.
async fn taken_over(conn: &mut SqliteConnection, f: &Frame) -> Result<Option<Value>> {
    let Some(native) = f
        .native_id
        .as_ref()
        .filter(|_| matches!(f.kind, Kind::Message | Kind::Echo))
    else {
        return Ok(None);
    };
    let found: Option<(i64, bool, bool, bool)> = sqlx::query_as(&format!(
        "SELECT k.event,EXISTS(SELECT 1 FROM accepted_sources WHERE event_id=k.event),
          EXISTS(SELECT 1 FROM events WHERE id=k.event),EXISTS(SELECT 1 FROM invalidated_sources WHERE source=k.event)
         FROM upgrade_keys k WHERE (k.receiver=?1 OR k.receiver IN({EARLIER_RECEIVERS})) AND k.native=?2
         AND (k.occurred IS NULL OR ?3 IS NULL OR k.occurred/1000=?3/1000)
         AND k.sent=?4 AND k.room IS ?5 AND k.topic IS ?6 AND (k.sender IS NULL OR k.sender=?7
          OR k.sender IN(SELECT account FROM qq_account_spellings WHERE stands_for=?7)) ORDER BY k.event DESC LIMIT 1"
    ))
    .bind(&f.bot_stage)
    .bind(native)
    .bind(f.occurred)
    .bind(matches!(f.kind, Kind::Echo))
    .bind(f.space.as_deref().map(crate::upgrade::room))
    .bind(&f.topic)
    .bind(&f.account)
    .fetch_optional(conn)
    .await?;
    Ok(found.map(|(event, accepted, here, erased)| {
        if !here {
            json!({"event":event,"accepted":false,"erased":true,"stayed_behind":true})
        } else if erased {
            json!({"event":event,"accepted":false,"erased":true})
        } else {
            json!({"event":event,"accepted":accepted})
        }
    }))
}

/// SQL: the assignments the receiving Bot had under other spellings of its number.
const EARLIER_RECEIVERS: &str = "SELECT a.id FROM assignments now
     JOIN qq_account_spellings s ON s.stands_for=now.account_id
     JOIN assignments a ON a.account_id=s.account AND a.kind='self' WHERE now.id=?1";

/// SQL: those, and the ones it had under this number before somebody else had it for a while.
const FORMER_RECEIVERS: &str = "SELECT a.id FROM assignments now
     JOIN assignments a ON a.kind='self' AND a.id<>now.id AND (a.account_id=now.account_id
      OR a.account_id IN(SELECT account FROM qq_account_spellings WHERE stands_for=now.account_id)) WHERE now.id=?1";

/// The keys a private message could have been stored with under another spelling of its sender's number or of
/// the Bot's. An earlier assignment counts only when it was this person's, whoever else had the number.
async fn earlier_scopes(
    conn: &mut SqliteConnection,
    f: &Frame,
    sender: &Facts,
    receivers: &[String],
) -> Result<Vec<String>> {
    let mut senders = vec![(f.account.clone(), sender.stage.clone())];
    senders.extend(
        sqlx::query_as::<_, (String, Option<String>)>(
            "WITH held AS(SELECT s.account,a.id AS stage,coalesce(p.current_root,p.id) AS person
               FROM qq_account_spellings s LEFT JOIN assignments a ON a.account_id=s.account
               LEFT JOIN persons p ON p.id=a.original_person WHERE s.stands_for=?1),
             own AS(SELECT coalesce(current_root,id) AS person FROM persons WHERE id=?2)
             SELECT account,stage FROM held WHERE person=(SELECT person FROM own)
             UNION ALL SELECT DISTINCT account,NULL FROM held h WHERE NOT EXISTS(
               SELECT 1 FROM held o WHERE o.account=h.account AND o.stage IS NOT NULL
                AND o.person IS NOT (SELECT person FROM own))",
        )
        .bind(&f.account)
        .bind(&sender.actor)
        .fetch_all(conn)
        .await?,
    );
    let mut scopes = Vec::new();
    for receiver in std::iter::once(&f.bot_stage).chain(receivers) {
        for (account, stage) in &senders {
            let before = Frame {
                account: account.clone(),
                bot_stage: receiver.clone(),
                ..f.clone()
            };
            scopes.push(before.source_scope(stage.as_deref())?);
        }
    }
    // The first is the key it has now.
    scopes.remove(0);
    Ok(scopes)
}

/// A stored frame with every account it names as the one that answers for that number now.
async fn spell_accounts(conn: &mut SqliteConnection, frame: &mut Frame) -> Result<()> {
    let sender = (&mut frame.account, None);
    let mentioned = frame.segments.iter_mut().filter_map(|s| match s {
        Segment::Mention {
            account: Some(account),
            native,
            ..
        } => Some((account, native.as_mut())),
        _ => None,
    });
    for (account, native) in std::iter::once(sender).chain(mentioned) {
        let now: Option<(String, String)> = sqlx::query_as(
            "SELECT a.id,a.native FROM qq_account_spellings s JOIN accounts a ON a.id=s.stands_for WHERE s.account=?",
        )
        .bind(account.clone())
        .fetch_optional(&mut *conn)
        .await?;
        if let Some((now, number)) = now {
            *account = now;
            if let Some(native) = native {
                *native = number;
            }
        }
    }
    Ok(())
}

pub async fn apply(conn: &mut SqliteConnection, request: &Admission) -> Result<(Value, bool)> {
    let f = &request.frame;
    if let Some((namespace, group)) = &request.heard
        && !super::takeover::hears(conn, namespace, group, &f.bot_stage).await?
    {
        return Err(group_recovery::Closed.into());
    }
    let verified = facts(conn, f).await?;
    if let Some(known) = taken_over(conn, f).await? {
        return Ok((known, false));
    }
    let scope_of = |space: &Option<String>, receiver: &str| -> Result<String> {
        if let Some(image) = &request.shared_image {
            Ok(serde_json::to_string(&(
                "verified_group",
                image,
                space.as_ref().ok_or("shared key outside group")?,
                &f.topic,
            ))?)
        } else {
            Frame {
                space: space.clone(),
                bot_stage: receiver.to_owned(),
                ..f.clone()
            }
            .source_scope(verified.stage.as_deref())
        }
    };
    let scope = scope_of(&f.space, &f.bot_stage)?;
    let mut existing = stored(conn, &scope, &f.source).await?;
    // Rows stored before admission kept one spelling per group may name the group otherwise: the
    // same native message is found under them, and so is the group's entry.
    let older = match (&existing, &f.space) {
        (None, Some(space)) => match group_recovery::group(conn, space, &f.bot_stage).await? {
            Some(group) => group_recovery::spellings(conn, &group).await?,
            None => Vec::new(),
        },
        _ => Vec::new(),
    };
    // So it is under an earlier assignment or another spelling of the Bot's number or, in private, of the sender's.
    let receivers: Vec<String> = if existing.is_none() && request.shared_image.is_none() {
        sqlx::query_scalar(FORMER_RECEIVERS)
            .bind(&f.bot_stage)
            .fetch_all(&mut *conn)
            .await?
    } else {
        Vec::new()
    };
    if existing.is_none() {
        let mut scopes = Vec::new();
        if let Some(space) = &f.space {
            for receiver in std::iter::once(&f.bot_stage).chain(&receivers) {
                for space in std::iter::once(space).chain(&older) {
                    scopes.push(scope_of(&Some(space.clone()), receiver)?);
                }
            }
        } else {
            scopes = earlier_scopes(conn, f, &verified, &receivers).await?;
        }
        for scope in scopes {
            existing = stored(conn, &scope, &f.source).await?;
            if existing.is_some() {
                break;
            }
        }
    }
    // The frame without somebody forgotten, when this one names them.
    let mut cleaned = None;
    let (id, eligible, created) = if let Some(row) = existing {
        if row.try_get::<bool, _>("erased")? {
            return Ok((
                json!({"event":row.try_get::<i64,_>("id")?,"accepted":false,"erased":true}),
                false,
            ));
        }
        let mut original: Frame = serde_json::from_str(row.try_get("envelope")?)?;
        original.observed = f.observed; // Arrival timestamps may differ on redelivery.
        original.space =
            group_recovery::canonical(conn, original.space.as_deref(), &original.bot_stage).await?;
        spell_accounts(conn, &mut original).await?;
        // What the sender is called may differ on redelivery too; the first copy stays as it is.
        original.sender.clone_from(&f.sender);
        // Taken in by the Bot under an earlier assignment, which is closed: it is not accepted now.
        let elsewhere = receivers.contains(&original.bot_stage);
        if elsewhere {
            original.bot_stage.clone_from(&f.bot_stage);
        }
        // A person it mentions may have been forgotten since; the stored copy no longer names them.
        let mut again = f.clone();
        let unmarked = again.as_stored(&original);
        let replayed =
            original != again && mentions::replay(conn, row.try_get("id")?, &mut again).await?;
        if unmarked || replayed {
            cleaned = Some(again);
        }
        let f = cleaned.as_ref().unwrap_or(f);
        original.sender.clone_from(&f.sender);
        let hidden=original!=*f && sqlx::query_scalar::<_,bool>("SELECT EXISTS(SELECT 1 FROM event_reply_links WHERE event=? AND state!='external')")
            .bind(row.try_get::<i64,_>("id")?).fetch_one(&mut *conn).await?;
        let shared_peer = request.shared_image.is_some() && original.bot_stage != f.bot_stage;
        if (shared_peer
            && (original.account != f.account
                || original.kind != f.kind
                || original.occurred != f.occurred))
            || (!shared_peer
                && original != *f
                && !(hidden && original == f.without_reply_snapshot()))
        {
            return Err(Conflict("source key reused with different envelope").into());
        }
        let same_actor = row.try_get::<Option<String>, _>("actor_stage")? == verified.stage
            && row.try_get::<Option<String>, _>("raw_actor")? == verified.actor;
        if shared_peer && !same_actor {
            return Err(Conflict("conflicting actor for shared QQ key").into());
        }
        (
            row.try_get("id")?,
            same_actor && !elsewhere && row.try_get::<bool, _>("open_entry")?,
            false,
        )
    } else {
        // A changing assignment is reclassified inside this writer transaction.
        let facts = if verified == request.prepared {
            &request.prepared
        } else {
            &verified
        };
        if let Some(known) = from_forgotten(conn, f, &scope, facts).await? {
            return Ok((known, false));
        }
        let entry = entry_for(conn, f, facts, &older).await?;
        let named = super::seen::named(conn, entry.as_deref(), f, &facts.mentions).await?;
        let (f, mentions) = named
            .as_ref()
            .map_or((f, &facts.mentions), |(frame, mentions)| (frame, mentions));
        // It may name somebody forgotten since it was sent: what is stored, indexed and shown never does.
        let arrival = mentions::arrive(conn, f, mentions).await?;
        let (f, mentions) = arrival
            .as_ref()
            .map_or((f, mentions), |a| (&a.frame, &a.mentions));
        let envelope = f.admitted_envelope(conn, entry.as_deref()).await?;
        let id:i64=sqlx::query_scalar("INSERT INTO events(source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,
            bot_stage,occurred_at,observed_at,envelope,mentions,observed_generation)
            VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,
                CASE WHEN ?3 IS NOT NULL THEN coalesce((SELECT generation FROM main_windows WHERE conversation=?3),1) END)
            RETURNING id")
            .bind(&scope).bind(&f.source).bind(&entry).bind(&f.account).bind(&facts.actor).bind(&facts.stage)
            .bind(&f.bot_stage).bind(f.occurred).bind(f.observed).bind(envelope)
            .bind(mentions.to_string()).fetch_one(&mut *conn).await?;
        if let (Some(entry), Some(name)) = (&entry, &request.group_name) {
            space_name::observe(conn, entry, &f.bot_stage, name).await?;
        }
        if facts.current
            && f.kind == Kind::Message
            && let (Some(stage), Some(sender)) = (&facts.stage, &f.sender)
        {
            let name = sender.nickname.as_deref().unwrap_or("");
            crate::identity::person::observe(conn, stage, name).await?;
        }
        if let Some(entry) = entry.as_ref().filter(|_| f.kind == Kind::Message) {
            crate::runtime::main::quiet::interrupt(conn, entry).await?;
        }
        let eligible = entry.is_some();
        if let Some(arrival) = arrival {
            arrival.note(conn, id).await?;
            cleaned = Some(arrival.frame);
        }
        (id, eligible, true)
    };
    let f = cleaned.as_ref().unwrap_or(f);
    if let Some(native) = &f.native_id {
        sqlx::query(
            "INSERT INTO event_locators(event_id,receiver,native_id) VALUES(?,?,?)
            ON CONFLICT(event_id,receiver) DO NOTHING",
        )
        .bind(id)
        .bind(&f.bot_stage)
        .bind(native)
        .execute(&mut *conn)
        .await?;
        let saved: String = sqlx::query_scalar(
            "SELECT native_id FROM event_locators WHERE event_id=? AND receiver=?",
        )
        .bind(id)
        .bind(&f.bot_stage)
        .fetch_one(&mut *conn)
        .await?;
        if saved != *native {
            return Err(Conflict("conflicting locator for the same receiver").into());
        }
    }
    if created && let Some(typed) = &request.typed {
        crate::commands::secrets::hold(id, typed);
    }
    if request.accept && eligible && verified.current && f.ordinary() {
        accept_source(conn, id, f).await?;
    }
    let accepted: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM accepted_sources WHERE event_id=?)")
            .bind(id)
            .fetch_one(&mut *conn)
            .await?;
    let mut receipt = json!({"event":id,"accepted":accepted});
    if let Some((path, state)) = sqlx::query_as::<_, (String, String)>(
        "SELECT path,state FROM host_command_events WHERE event=?",
    )
    .bind(id)
    .fetch_optional(&mut *conn)
    .await?
    {
        receipt["command"] = json!({"path":path,"state":state});
    }
    if let Some(routed) =
        sqlx::query_scalar::<_, bool>("SELECT matched FROM work_explicit_answers WHERE event=?")
            .bind(id)
            .fetch_optional(&mut *conn)
            .await?
    {
        receipt["work_answer"] = json!({"matched":routed});
    }
    if let Some(state)=sqlx::query_scalar::<_,String>("SELECT CASE WHEN c.reply_state='suppressed' THEN 'revoked' ELSE 'preview' END FROM memory_command_events c WHERE c.event=? AND (c.reply_state='suppressed' OR EXISTS(SELECT 1 FROM own_erasure_previews WHERE event=c.event))")
        .bind(id).fetch_optional(&mut *conn).await?{
        receipt["forgetme"]=json!({"state":state});
        if state=="preview"{receipt["forgetme"]["number"]=json!(id);}
    }
    Ok((receipt, created))
}

/// A message somebody sent before they were forgotten, and that arrives after: only its key stays, already erased, so
/// that the same message again is the same event and nobody reads its words or takes over its names.
async fn from_forgotten(
    conn: &mut SqliteConnection,
    f: &Frame,
    scope: &str,
    facts: &Facts,
) -> Result<Option<Value>> {
    let Some((person, watermark)) = sqlx::query_as::<_, (String, i64)>(
        "SELECT person,watermark FROM forgotten_people WHERE person=?",
    )
    .bind(&facts.actor)
    .fetch_optional(&mut *conn)
    .await?
    else {
        return Ok(None);
    };
    let id: i64 = sqlx::query_scalar(
        "INSERT INTO events(source_scope,source_key,account_id,raw_actor,actor_stage,bot_stage,occurred_at,observed_at,envelope,mentions)
         VALUES(?,?,?,?,?,?,?,?,'{}','[]') RETURNING id",
    )
    .bind(scope)
    .bind(&f.source)
    .bind(&f.account)
    .bind(&person)
    .bind(&facts.stage)
    .bind(&f.bot_stage)
    .bind(f.occurred)
    .bind(f.observed)
    .fetch_one(&mut *conn)
    .await?;
    sqlx::query("INSERT INTO invalidated_sources(source,subject,watermark) VALUES(?,?,?)")
        .bind(id)
        .bind(&person)
        .bind(watermark)
        .execute(conn)
        .await?;
    Ok(Some(json!({"event":id,"accepted":false,"erased":true})))
}

async fn accept_source(conn: &mut SqliteConnection, event: i64, frame: &Frame) -> Result<bool> {
    // One check for every admission path: the gateway, an operator's accepted record, a promotion.
    let accepted: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM accepted_sources WHERE event_id=?)")
            .bind(event)
            .fetch_one(&mut *conn)
            .await?;
    if !accepted
        && crate::ingress::group_recovery::closed(conn, frame.space.as_deref(), &frame.bot_stage)
            .await?
    {
        return Err(crate::ingress::group_recovery::Closed.into());
    }
    let inserted = sqlx::query(
        "INSERT INTO accepted_sources(event_id) VALUES(?) ON CONFLICT(event_id) DO NOTHING",
    )
    .bind(event)
    .execute(&mut *conn)
    .await?
    .rows_affected()
        == 1;
    // A message is read, counted and routed in the transaction that first accepts it, and never again.
    if !inserted {
        return Ok(false);
    }
    let reading = reading::read(conn, event, frame).await?;
    reading.keep(conn, event).await?;
    // Upstream runs an agreed deletion before its rate check.
    if !reading.agreed_deletion() && !super::limits::admit(conn, event, &reading).await? {
        return Ok(true);
    }
    if let Some(work) = &frame.answer_work_id {
        crate::work::questions::explicit(conn, event, work).await?;
        return Ok(true);
    }
    match &reading.ask {
        // Main takes these from the accepted messages.
        Ask::Chat | Ask::Session => {}
        Ask::Forget(request) => {
            crate::privacy::confirmation::route(conn, event, request).await?;
        }
        // Of somebody else's number it says only that nothing waits.
        Ask::Confirm(number) | Ask::Other(number) => {
            crate::commands::confirm(conn, event, *number).await?;
        }
        Ask::Command => {
            if !crate::memory::route(conn, event, &reading.text).await? {
                crate::commands::route(conn, event, &reading.text).await?;
            }
        }
        Ask::Plugin(command) => crate::host::domain::route_command(conn, event, command).await?,
    }
    Ok(true)
}

/// Promote the stored ID without reconstructing its transport deduplication scope.
pub(crate) async fn promote(conn: &mut SqliteConnection, event: i64) -> Result<Value> {
    let row = sqlx::query(
        "SELECT e.envelope,e.raw_actor,e.actor_stage FROM events e
         JOIN entries d ON d.id=e.entry_id AND d.closed_at IS NULL
         WHERE e.id=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)",
    )
    .bind(event)
    .fetch_one(&mut *conn)
    .await?;
    let frame: Frame = serde_json::from_str(row.get("envelope"))?;
    let verified = facts(conn, &frame).await?;
    if !frame.ordinary()
        || !verified.current
        || verified.actor != row.get::<Option<String>, _>("raw_actor")
        || verified.stage != row.get::<Option<String>, _>("actor_stage")
    {
        return Err("original observation cannot be promoted".into());
    }
    let inserted = accept_source(conn, event, &frame).await?;
    Ok(json!({"event":event,"accepted":true,"newly_accepted":inserted}))
}

pub async fn validate_claim(conn: &mut SqliteConnection, event: i64) -> Result<Value> {
    let row = sqlx::query(
        "SELECT e.envelope,e.raw_actor,e.actor_stage,e.mentions,e.entry_id FROM accepted_sources s
        JOIN events e ON e.id=s.event_id JOIN entries dest ON dest.id=e.entry_id AND dest.closed_at IS NULL WHERE s.event_id=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)",
    )
    .bind(event)
    .fetch_one(&mut *conn)
    .await?;
    let frame: Frame = serde_json::from_str(row.try_get("envelope")?)?;
    let verified = facts(conn, &frame).await?;
    let original = row.try_get::<String, _>("raw_actor")?;
    if !verified.current
        || verified.actor.as_deref() != Some(&original)
        || verified.stage != row.try_get::<Option<String>, _>("actor_stage")?
    {
        return Err("original source is no longer authorized".into());
    }
    Ok(
        json!({"source":event,"original_actor":original,"entry":row.try_get::<String,_>("entry_id")?,
        "envelope":frame,"mentions":serde_json::from_str::<Value>(row.try_get("mentions")?)?}),
    )
}

pub async fn claim(conn: &mut SqliteConnection, event: i64) -> Result<Value> {
    let mut proof = validate_claim(conn, event).await?;
    let original = proof["original_actor"]
        .as_str()
        .ok_or("missing original actor")?;
    if let Some(exec) =
        sqlx::query_scalar::<_, String>("SELECT execution FROM main_inputs WHERE event=?")
            .bind(event)
            .fetch_optional(&mut *conn)
            .await?
    {
        crate::runtime::effects::authorize(conn, &exec, original, false).await?;
        proof["execution"] = json!(exec);
        return Ok(proof);
    }
    let id = new_id(conn).await?;
    sqlx::query(
        "INSERT INTO executions(id,source,original_actor,state) VALUES(?,?,?,'pending')
        ON CONFLICT(source) DO NOTHING",
    )
    .bind(id)
    .bind(event)
    .bind(original)
    .execute(&mut *conn)
    .await?;
    let execution: String = sqlx::query_scalar("SELECT id FROM executions WHERE source=?")
        .bind(event)
        .fetch_one(conn)
        .await?;
    proof["execution"] = json!(execution);
    Ok(proof)
}
