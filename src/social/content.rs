use super::native_content::Members;
use crate::{Result, tools::contract::Target};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::collections::BTreeSet;

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Emoji {
    pub goal: String,
    #[serde(default)]
    pub emotion: String,
}
/// A resolved destination: the subject and, when the model chose one, the exact entry or binding.
pub struct Canonical {
    pub kind: String,
    pub target_id: String,
    pub conversation_id: Option<String>,
    pub binding_id: Option<String>,
}
#[derive(Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct File {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub artifact_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub device: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
}
/// One OneBot message, sent whole, and what else the raw action that said it carried.
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Native {
    pub message: Vec<Value>,
    #[serde(default, skip_serializing_if = "serde_json::Map::is_empty")]
    pub params: serde_json::Map<String, Value>,
}
/// One send, as its operation stores it: a contract-41 send call, or one part of a notification.
#[derive(Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Message {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub target: Option<Value>,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub text: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub file: Option<File>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub as_file: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sticker: Option<Emoji>,
    /// The Host's own send of the picture it chose for an earlier send's `sticker`.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub is_sticker: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reply_to: Option<i64>,
    /// What a plugin says to QQ as it is, segment by segment.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub onebot: Option<Native>,
    /// A v63 call named the kind its attachment binding was authorized as; another kind is
    /// refused, as v63 refused it.
    #[serde(skip)]
    pub authorized_kind: Option<String>,
}
/// A send as v63 stored it, a model call or a notification part: a pending one is still
/// delivered after the upgrade, under its original operation.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct V63Message {
    target: Option<Value>,
    #[serde(default)]
    text: String,
    emoji: Option<Emoji>,
    artifact_id: Option<String>,
    attachment_kind: Option<String>,
    name: Option<String>,
    reply_to_event_id: Option<i64>,
}
impl V63Message {
    fn current(self) -> Result<Message> {
        if self.artifact_id.is_some() != self.attachment_kind.is_some() {
            return Err("invalid social message".into());
        }
        let file = (self.artifact_id.is_some() || self.name.is_some()).then(|| File {
            artifact_id: self.artifact_id,
            name: self.name,
            ..File::default()
        });
        Ok(Message {
            target: self.target,
            text: self.text,
            file,
            as_file: self.attachment_kind.as_deref() == Some("file"),
            sticker: self.emoji,
            is_sticker: false,
            reply_to: self.reply_to_event_id,
            onebot: None,
            authorized_kind: self.attachment_kind,
        })
    }
}
/// A send's target as its operation stored it.
pub enum Stored {
    Target(Target),
    /// v63: a subject, with the conversation or binding the model chose.
    Canonical(Canonical),
    /// v63: the current conversation's kind and ID.
    Legacy {
        kind: String,
        id: String,
    },
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct V63Canonical {
    kind: String,
    target_id: String,
    conversation_id: Option<String>,
    binding_id: Option<String>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct V63Legacy {
    kind: String,
    id: String,
}
pub fn stored_target(raw: Option<&Value>) -> Result<Option<Stored>> {
    let Some(raw) = raw.filter(|v| !v.is_null()) else {
        return Ok(None);
    };
    if let Ok(c) = serde_json::from_value::<V63Canonical>(raw.clone()) {
        return Ok(Some(Stored::Canonical(Canonical {
            kind: c.kind,
            target_id: c.target_id,
            conversation_id: c.conversation_id,
            binding_id: c.binding_id,
        })));
    }
    if let Ok(l) = serde_json::from_value::<V63Legacy>(raw.clone()) {
        return Ok(Some(Stored::Legacy {
            kind: l.kind,
            id: l.id,
        }));
    }
    Ok(Target::parse(raw)?.map(Stored::Target))
}
impl Message {
    /// A notification part that sends one stored file.
    pub fn attachment(artifact_id: String, as_file: bool) -> Self {
        Self {
            file: Some(File {
                artifact_id: Some(artifact_id),
                ..File::default()
            }),
            as_file,
            ..Self::default()
        }
    }
    #[cfg(test)]
    pub fn parse(payload: &str) -> Result<Self> {
        let msg = Self::read(payload)?;
        msg.validate()?;
        Ok(msg)
    }
    fn read(payload: &str) -> Result<Self> {
        Ok(match serde_json::from_str::<Self>(payload) {
            Ok(msg) => msg,
            Err(error) => match serde_json::from_str::<V63Message>(payload) {
                Ok(old) => old.current()?,
                Err(_) => return Err(error.into()),
            },
        })
    }
    /// A send operation as it is delivered: a file named by its path goes out as the version
    /// frozen from that path for this operation, and the path is never read again.
    pub async fn delivered(
        conn: &mut SqliteConnection,
        exec: &str,
        op: &str,
        payload: &str,
    ) -> Result<Self> {
        let mut msg = Self::read(payload)?;
        // Native segments are accepted only from the host's authorized plugin send.
        if msg.onebot.is_some() {
            let authorized: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM plugin_sends p JOIN operations o
                 ON o.namespace=p.execution AND o.operation_id=p.operation
                 WHERE p.execution=? AND p.operation=? AND o.payload=? AND o.target='send')",
            )
            .bind(exec)
            .bind(op)
            .bind(payload)
            .fetch_one(&mut *conn)
            .await?;
            if !authorized {
                return Err("native message requires a plugin send".into());
            }
        }
        if let Some(file) = &mut msg.file
            && let Some(path) = &file.path
        {
            let version: Option<String> = sqlx::query_scalar(
                "SELECT id FROM media_versions WHERE execution=? AND operation=? AND basis=? AND digest IS NOT NULL",
            )
            .bind(exec)
            .bind(op)
            .bind(crate::media::path_basis(path, file.device.as_deref()))
            .fetch_optional(&mut *conn)
            .await?;
            if version.is_some() {
                (file.artifact_id, file.path, file.device) = (version, None, None);
            } else if file.device.is_none() {
                return Err(crate::tools::contract::Refusal::new(
                    "file_unavailable",
                    "这个文件没有冻结，未发送",
                )
                .into());
            }
        }
        msg.validate()?;
        Ok(msg)
    }
    pub fn validate(&self) -> Result<()> {
        if let Some(file) = &self.file
            && (file.path.is_some() || file.device.is_some())
        {
            // A path is delivered only as the version frozen from it, and one on a computer that is
            // not this person's never is.
            return Err(crate::tools::contract::Refusal::new(
                "not_supported",
                "按电脑路径发送文件在本部署尚不可用，未发送",
            )
            .into());
        }
        let artifact = self.file.as_ref().and_then(|f| f.artifact_id.as_ref());
        if self
            .file
            .as_ref()
            .and_then(|f| f.name.as_ref())
            .is_some_and(|n| n.is_empty() || n.contains(['/', '\\', '\0']))
            || self
                .sticker
                .as_ref()
                .is_some_and(|m| m.goal.trim().is_empty())
            || self.sticker.is_some() && artifact.is_some()
            || self.text.trim().is_empty()
                && artifact.is_none()
                && self.sticker.is_none()
                && self.onebot.is_none()
        {
            return Err("invalid social message".into());
        }
        Ok(())
    }
    pub fn artifact(&self) -> Option<&String> {
        self.file.as_ref().and_then(|f| f.artifact_id.as_ref())
    }
    pub fn name(&self) -> Option<&String> {
        self.file.as_ref().and_then(|f| f.name.as_ref())
    }
    /// An image goes out as a chat picture unless the call asked for the original file.
    pub fn kind<'a>(&self, stored: &'a str) -> &'a str {
        if self.as_file { "file" } else { stored }
    }
    /// Whether a v63 call's attachment kind is the kind its binding was authorized as.
    pub fn kind_authorized(&self, stored: &str) -> bool {
        self.authorized_kind
            .as_deref()
            .is_none_or(|kind| kind == stored)
    }
}
pub fn outbound_text(raw: &str) -> String {
    let body = raw
        .rsplit_once("<yuki-state>")
        .map_or(raw, |(body, _)| body);
    let normalized = body.replace("\r\n", "\n").replace('\r', "\n");
    let clean: String = normalized
        .chars()
        .filter(|c| !matches!(*c,'\0'..='\x08'|'\x0b'|'\x0c'|'\x0e'..='\x1f'|'\x7f'))
        .collect();
    clean
        .lines()
        .map(str::trim_end)
        .collect::<Vec<_>>()
        .join("\n")
        .trim()
        .into()
}

fn text_segment(text: &str) -> Value {
    json!({"type":"text","data":{"text":text}})
}
/// A text as the messages it leaves as, each a list of OneBot segments, and the accounts it named that are none here.
/// Each mention keeps whom it names and how it reads, for the ledger and the receipt; the platform gets neither
/// (`wire`). It is as long as it reads, and no cut falls inside it.
fn bodies(
    text: &str,
    members: &Members,
    limits: super::split::Limits,
) -> Result<(Vec<Vec<Value>>, Vec<String>)> {
    use super::split::{Spanned, spanned};
    let named = members.name(text);
    let mut place = 0;
    let mut mentions = Vec::new();
    let mut last = 0;
    for (which, mention) in named.mentions.iter().enumerate() {
        place += named.text[last..mention.start].chars().count();
        let length = named.text[mention.start..mention.end].chars().count();
        mentions.push((place, place + length, which));
        place += length;
        last = mention.end;
    }
    let whole = Spanned {
        text: named.text.chars().collect(),
        mentions,
    };
    let bodies = spanned(whole, limits)?
        .into_iter()
        .map(|part| {
            let words = |start: usize, end: usize| part.text[start..end].iter().collect::<String>();
            let mut segments = Vec::new();
            let mut last = 0;
            for (start, end, which) in &part.mentions {
                if last < *start {
                    segments.push(text_segment(&words(last, *start)));
                }
                let mention = &named.mentions[*which];
                let mut kept = json!({"name":mention.label,"text":words(*start, *end)});
                if !mention.account.is_empty() {
                    kept["account"] = json!(mention.account);
                }
                segments.push(json!({"type":"at","data":{"qq":mention.native},"mention":kept}));
                last = *end;
            }
            if last < part.text.len() {
                segments.push(text_segment(&words(last, part.text.len())));
            }
            segments
        })
        .collect();
    Ok((bodies, named.unresolved))
}

/// What the platform is sent of a planned part: nothing the plan keeps for itself.
pub(super) fn wire(mut params: Value) -> Value {
    if let Some(fields) = params.as_object_mut() {
        fields.remove("unresolved_mentions");
        fields.remove("answers");
    }
    for part in params["message"].as_array_mut().into_iter().flatten() {
        if let Some(part) = part.as_object_mut() {
            part.remove("mention");
        }
    }
    params
}

/// Whom the parts that arrived mention, each once, and the accounts the text named that are none here.
pub(super) fn mentioned(parts: &[(bool, Value)]) -> (Vec<Value>, Vec<Value>) {
    let mut accounts = BTreeSet::new();
    let mut mentioned = Vec::new();
    let mut unresolved = Vec::new();
    for (arrived, params) in parts {
        for literal in params["unresolved_mentions"]
            .as_array()
            .into_iter()
            .flatten()
        {
            unresolved.push(json!({"text":literal,"error":"account_unavailable"}));
        }
        for part in params["message"]
            .as_array()
            .into_iter()
            .flatten()
            .filter(|_| *arrived)
        {
            if let Some(account) = part["mention"]["account"].as_str()
                && accounts.insert(account.to_owned())
            {
                mentioned.push(
                    json!({"account_id":account,"display_name":part["mention"]["name"],
                    "reference":format!("@{{account:{account}}}")}),
                );
            }
        }
    }
    (mentioned, unresolved)
}

#[derive(Debug)]
pub(super) struct UnavailableVersion;
impl std::fmt::Display for UnavailableVersion {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("attachment version unavailable in original Work")
    }
}
impl std::error::Error for UnavailableVersion {}
pub struct Part {
    pub version: Option<String>,
    pub action: String,
    pub params: Value,
    /// Only a chat message of text or an image can carry the send's quote, as upstream's `plan_send` has it.
    pub quotable: bool,
}
pub async fn plan(
    conn: &mut SqliteConnection,
    exec: &str,
    route: &super::send::Route,
    msg: &Message,
    limits: super::split::Limits,
) -> Result<Vec<Part>> {
    msg.validate()?;
    let (entry, group, target) = (&route.entry, route.group, route.target);
    let dest = if group { "group_id" } else { "user_id" };
    let send = if group {
        "send_group_msg"
    } else {
        "send_private_msg"
    };
    if let Some(native) = &msg.onebot {
        let mut params = native.params.clone();
        params.insert(dest.into(), json!(target));
        params.insert("message".into(), json!(native.message));
        return Ok(vec![Part {
            version: None,
            action: send.into(),
            params: params.into(),
            quotable: false,
        }]);
    }
    let members = if msg.text.contains('@') {
        Members::read(conn, entry, &route.stage, &msg.text).await?
    } else {
        Members::default()
    };
    let (bodies, unresolved) = bodies(&msg.text, &members, limits)?;
    let mut parts = Vec::new();
    let mut image = None;
    if let Some(asset) = msg.artifact() {
        let row=sqlx::query("SELECT b.kind,b.filename,b.peer_reference FROM social_media_bindings b JOIN media_version_readers r ON r.version=b.id AND r.producer=b.execution WHERE b.id=? AND r.reader=?")
            .bind(asset).bind(exec).fetch_optional(&mut *conn).await?.ok_or(UnavailableVersion)?;
        let stored: String = row.try_get("kind")?;
        if !msg.kind_authorized(&stored) {
            return Err(crate::tools::contract::Refusal::new(
                "gateway_attachment_kind_mismatch",
                "附件类型与授权时不同，未发送",
            )
            .into());
        }
        let kind = msg.kind(&stored).to_owned();
        let reference: String = row.try_get("peer_reference")?;
        let name = msg.name().cloned().unwrap_or(row.try_get("filename")?);
        if kind == "image" {
            // Every image is its own message after the text, with its own receipt: its order,
            // quote and media version never depend on sharing a message with a caption.
            let mut data = json!({"file":reference});
            if msg.is_sticker {
                data["sub_type"] = json!(1);
            }
            image = Some(Part {
                version: Some(asset.clone()),
                action: send.into(),
                params: json!({dest:target,"message":[{"type":"image","data":data}]}),
                quotable: true,
            });
        } else if group {
            parts.push(Part {
                version: Some(asset.clone()),
                action: "upload_group_file".into(),
                params: json!({dest:target,"file":reference,"name":name}),
                quotable: false,
            });
        } else {
            // A private file segment returns the message ID that upload_private_file drops.
            parts.push(Part {
                version: Some(asset.clone()),
                action: send.into(),
                params: json!({dest:target,"message":[{"type":"file","data":{"file":reference,"name":name}}]}),
                quotable: false,
            });
        }
    }
    parts.extend(bodies.into_iter().map(|body| Part {
        version: None,
        action: send.into(),
        params: json!({dest:target,"message":body}),
        quotable: true,
    }));
    parts.extend(image);
    if let Some(first) = parts.first_mut().filter(|_| !unresolved.is_empty()) {
        first.params["unresolved_mentions"] = json!(unresolved);
    }
    Ok(parts)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn native_parts_require_the_recorded_plugin_operation() -> crate::Result<()> {
        use sqlx::Connection;
        let mut db = SqliteConnection::connect("sqlite::memory:").await?;
        sqlx::raw_sql(
            "CREATE TABLE plugin_sends(execution,operation);
                       CREATE TABLE operations(namespace,operation_id,payload,target);",
        )
        .execute(&mut db)
        .await?;
        let payload = r#"{"onebot":{"message":[{"type":"text","data":{"text":"hello"}}]}}"#;
        sqlx::query("INSERT INTO operations VALUES('e','op',?,'send')")
            .bind(payload)
            .execute(&mut db)
            .await?;
        assert!(
            Message::delivered(&mut db, "e", "op", payload)
                .await
                .is_err()
        );
        sqlx::query("INSERT INTO plugin_sends VALUES('e','op')")
            .execute(&mut db)
            .await?;
        let ok = Message::delivered(&mut db, "e", "op", payload).await?;
        assert!(ok.onebot.is_some());
        assert!(
            Message::delivered(&mut db, "e", "op", &payload.replace("hello", "changed"))
                .await
                .is_err()
        );
        Ok(())
    }

    #[test]
    fn v63_sends_still_parse_after_upgrade() {
        let part = Message::parse(r#"{"artifact_id":"a1","attachment_kind":"file"}"#).unwrap();
        assert!(part.kind_authorized("file") && !part.kind_authorized("image"));
        assert_eq!(part.artifact().map(String::as_str), Some("a1"));
        assert!(part.as_file);
        let call = Message::parse(
            r#"{"target":{"kind":"space","target_id":"00000000-0000-4000-8000-000000000001","conversation_id":null,"binding_id":null},"text":"hi","emoji":{"goal":"wave"},"reply_to_event_id":3}"#,
        )
        .unwrap();
        assert!(matches!(
            stored_target(call.target.as_ref()).unwrap(),
            Some(Stored::Canonical(_))
        ));
        assert_eq!(call.sticker.map(|s| s.goal).as_deref(), Some("wave"));
        assert_eq!(call.reply_to, Some(3));
        let legacy =
            Message::parse(r#"{"target":{"kind":"person","id":"x"},"text":"hi"}"#).unwrap();
        assert!(matches!(
            stored_target(legacy.target.as_ref()).unwrap(),
            Some(Stored::Legacy { .. })
        ));
        assert!(Message::parse(r#"{"artifact_id":"a1"}"#).is_err());
    }

    #[test]
    fn a_name_never_mentions_the_sending_account() {
        let (bot, alice) = (
            "00000000-0000-4000-8000-000000000100",
            "00000000-0000-4000-8000-000000000200",
        );
        let members = Members::of(&[(bot, "100", "Yuki"), (alice, "200", "Alice")], bot);
        let sent = |line: &str| {
            let (messages, unresolved) = bodies(line, &members, Default::default()).unwrap();
            (
                wire(json!({"message":messages[0]}))["message"].take(),
                unresolved,
            )
        };
        assert_eq!(
            sent("@Yuki @Alice hi").0,
            json!([
                {"type":"text","data":{"text":"@Yuki "}},
                {"type":"at","data":{"qq":"200"}},
                {"type":"text","data":{"text":" hi"}},
            ])
        );
        assert_eq!(
            sent(&format!("@{{account:{bot}}} hi")).0[0],
            json!({"type":"at","data":{"qq":"100"}})
        );
        assert_eq!(
            sent("@{account:nobody} hi"),
            (
                json!([{"type":"text","data":{"text":"@{account:nobody} hi"}}]),
                vec!["@{account:nobody}".to_owned()]
            )
        );
    }

    #[test]
    fn a_long_text_with_a_mention_is_cut_like_any_other() {
        let alice = "00000000-0000-4000-8000-000000000200";
        let members = Members::of(&[(alice, "200", "Alice")], "");
        let limits = crate::social::split::Limits {
            max_qq_message_chars: 6,
            hard_max_messages: 2,
        };
        let (messages, _) = bodies("@Alice 0123456789", &members, limits).unwrap();
        assert_eq!(messages.len(), 3);
        assert_eq!(messages[0][0]["data"]["qq"], "200");
        assert_eq!(messages[1], vec![text_segment("01234")]);
        assert_eq!(messages[2], vec![text_segment("56789")]);
        let (messages, _) = bodies("@all 今晚 @allen", &members, Default::default()).unwrap();
        assert_eq!(
            wire(json!({"message":messages[0]}))["message"],
            json!([{"type":"at","data":{"qq":"all"}},{"type":"text","data":{"text":" 今晚 @allen"}}])
        );
    }

    #[test]
    fn a_receipt_names_whom_the_arrived_parts_mention() {
        let part = |account: &str| json!({"message":[{"type":"at","data":{"qq":"1"},"mention":{"account":account,"name":"Ice","text":"@ Ice"}}]});
        let mut lost = part("b");
        lost["unresolved_mentions"] = json!(["@{account:x}"]);
        let (who, unknown) = mentioned(&[(true, part("a")), (true, part("a")), (false, lost)]);
        assert_eq!(
            who,
            vec![json!({"account_id":"a","display_name":"Ice","reference":"@{account:a}"})]
        );
        assert_eq!(
            unknown,
            vec![json!({"text":"@{account:x}","error":"account_unavailable"})]
        );
    }
}
