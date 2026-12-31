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
        if let Some(file) = &mut msg.file
            && file.device.is_none()
            && let Some(path) = file.path.take()
        {
            let version: Option<String> = sqlx::query_scalar(
                "SELECT id FROM media_versions WHERE execution=? AND operation=? AND basis=? AND digest IS NOT NULL",
            )
            .bind(exec)
            .bind(op)
            .bind(crate::media::path_basis(&path))
            .fetch_optional(&mut *conn)
            .await?;
            file.artifact_id = Some(version.ok_or_else(|| {
                crate::tools::contract::Refusal::new("file_unavailable", "这个文件没有冻结，未发送")
            })?);
        }
        msg.validate()?;
        Ok(msg)
    }
    pub fn validate(&self) -> Result<()> {
        if let Some(file) = &self.file
            && (file.path.is_some() || file.device.is_some())
        {
            // A path is delivered only as the version frozen from it; a computer's path has no
            // file bridge here.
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
            || self.text.trim().is_empty() && artifact.is_none() && self.sticker.is_none()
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

struct Candidate {
    account: String,
    native: String,
    name: String,
}

async fn candidates(
    conn: &mut SqliteConnection,
    entry: &str,
    text: &str,
) -> Result<Vec<Candidate>> {
    let mut names = BTreeSet::new();
    let mut ids = BTreeSet::new();
    for (_, tail) in text.match_indices('@').map(|(i, _)| (i, &text[i + 1..])) {
        if let Some(id) = tail
            .strip_prefix("{account:")
            .and_then(|s| s.split_once('}').map(|p| p.0))
        {
            ids.insert(id);
        }
        let mut name = String::new();
        for c in tail
            .trim_start_matches([' ', '\t'])
            .chars()
            .take(64)
            .take_while(|c| *c != '\n' && *c != '\r')
        {
            name.push(c);
            names.insert(name.clone());
        }
    }
    if names.is_empty() && ids.is_empty() {
        return Ok(Vec::new());
    }
    let rows=sqlx::query("WITH matches AS(SELECT n.account,a.native,n.name,n.occurred,n.source,row_number() OVER(PARTITION BY n.account,n.name ORDER BY n.occurred DESC,n.source DESC) AS recent
        FROM qq_social_names n JOIN accounts a ON a.id=n.account JOIN events e ON e.id=n.source LEFT JOIN assignments stage ON stage.id=e.actor_stage
        WHERE n.entry=? AND (n.name IN(SELECT value FROM json_each(?)) OR n.account IN(SELECT value FROM json_each(?)))
        AND (e.actor_stage IS NULL OR stage.status='active')) SELECT account,native,name FROM matches WHERE recent=1 ORDER BY occurred DESC,source DESC,account")
        .bind(entry).bind(serde_json::to_string(&names)?).bind(serde_json::to_string(&ids)?).fetch_all(conn).await?;
    rows.into_iter()
        .map(|r| {
            Ok(Candidate {
                account: r.try_get("account")?,
                native: r.try_get("native")?,
                name: r.try_get("name")?,
            })
        })
        .collect()
}

fn text_segment(text: &str) -> Value {
    json!({"type":"text","data":{"text":text}})
}
/// A name never selects the sending account itself; an explicit `{account:UUID}` still does.
fn mentions(line: &str, candidates: &[Candidate], sender: Option<&str>) -> Vec<Value> {
    let mut segments = Vec::new();
    let mut literal = String::new();
    let mut offset = 0;
    while let Some(at) = line[offset..].find('@').map(|n| n + offset) {
        literal.push_str(&line[offset..at]);
        let tail = &line[at + 1..];
        let word = line[..at]
            .rsplit(char::is_whitespace)
            .next()
            .unwrap_or_default();
        let suffix = tail.split_whitespace().next().unwrap_or_default();
        if literal.ends_with('\\') {
            literal.pop();
            literal.push('@');
            offset = at + 1;
            continue;
        }
        if word.contains("://")
            || (!word.is_empty()
                && word
                    .chars()
                    .last()
                    .is_some_and(|c| c.is_ascii_alphanumeric())
                && suffix.contains('.'))
        {
            literal.push('@');
            offset = at + 1;
            continue;
        }
        let trimmed = tail.trim_start_matches([' ', '\t']);
        let found = if let Some((id, rest)) = tail
            .strip_prefix("{account:")
            .and_then(|s| s.split_once('}'))
        {
            candidates
                .iter()
                .find(|c| c.account == id)
                .map(|c| (c, line.len() - rest.len()))
        } else {
            candidates
                .iter()
                .filter(|c| {
                    !c.name.is_empty()
                        && trimmed.starts_with(&c.name)
                        && Some(c.account.as_str()) != sender
                })
                .fold(None, |best: Option<&Candidate>, c| {
                    if best.is_none_or(|b| c.name.len() > b.name.len()) {
                        Some(c)
                    } else {
                        best
                    }
                })
                .map(|c| (c, line.len() - trimmed.len() + c.name.len()))
        };
        if let Some((c, end)) = found {
            if !literal.is_empty() {
                segments.push(text_segment(&literal));
                literal.clear();
            }
            segments.push(json!({"type":"at","data":{"qq":c.native}}));
            offset = end;
        } else {
            literal.push('@');
            offset = at + 1;
        }
    }
    literal.push_str(&line[offset..]);
    if !literal.is_empty() {
        segments.push(text_segment(&literal));
    }
    segments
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
    /// Only a chat message of text or an image can carry the send's quote.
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
    let names = candidates(conn, entry, &msg.text).await?;
    let sender: Option<String> =
        sqlx::query_scalar("SELECT account_id FROM assignments WHERE id=?")
            .bind(&route.stage)
            .fetch_optional(&mut *conn)
            .await?;
    let dest = if group { "group_id" } else { "user_id" };
    let send = if group {
        "send_group_msg"
    } else {
        "send_private_msg"
    };
    let mut bodies = Vec::<Vec<Value>>::new();
    if !msg.text.contains('@') {
        bodies = super::split::plain(&msg.text, limits)
            .into_iter()
            .map(|s| vec![text_segment(&s)])
            .collect();
    } else {
        for section in super::split::sections(&msg.text, limits.hard_max_messages) {
            if section.is_empty() {
                continue;
            }
            let segments = mentions(&section, &names, sender.as_deref());
            let mut current = Vec::new();
            let mut length = 0;
            for part in segments {
                if part["type"] == "text" {
                    let mut chunk = String::new();
                    for c in part["data"]["text"].as_str().unwrap().chars() {
                        if length >= limits.max_qq_message_chars
                            && bodies.len() + 1 < limits.hard_max_messages
                        {
                            if !chunk.is_empty() {
                                current.push(text_segment(&chunk));
                                chunk.clear();
                            }
                            bodies.push(std::mem::take(&mut current));
                            length = 0;
                        }
                        chunk.push(c);
                        length += 1;
                    }
                    if !chunk.is_empty() {
                        current.push(text_segment(&chunk));
                    }
                } else {
                    current.push(part);
                    length += 1;
                }
            }
            if !current.is_empty() {
                if bodies.len() >= limits.hard_max_messages {
                    bodies[limits.hard_max_messages - 1].push(text_segment("\n"));
                    bodies[limits.hard_max_messages - 1].extend(current);
                } else {
                    bodies.push(current);
                }
            }
        }
    }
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
    Ok(parts)
}

#[cfg(test)]
mod tests {
    use super::*;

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
        let candidates = [
            Candidate {
                account: "bot".into(),
                native: "100".into(),
                name: "Yuki".into(),
            },
            Candidate {
                account: "alice".into(),
                native: "200".into(),
                name: "Alice".into(),
            },
        ];
        assert_eq!(
            mentions("@Yuki @Alice hi", &candidates, Some("bot")),
            vec![
                json!({"type":"text","data":{"text":"@Yuki "}}),
                json!({"type":"at","data":{"qq":"200"}}),
                json!({"type":"text","data":{"text":" hi"}}),
            ]
        );
        assert_eq!(
            mentions("@{account:bot} hi", &candidates, Some("bot"))[0],
            json!({"type":"at","data":{"qq":"100"}})
        );
    }
}
