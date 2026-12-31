mod legacy;
mod ordered;
use crate::{Result, identity::new_id, runtime::effects};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::{Row, SqliteConnection};

/// What a result shows where nothing sets it: the most a configuration may ask for.
pub const DEFAULT_PAGE: usize = 32000;
/// What one read_result shows of a stored result.
const READ_PAGE: usize = 8000;
pub const DEFAULT_QUOTA: i64 = 64 * 1024 * 1024;
fn size(v: &Value) -> usize {
    v.to_string().chars().count()
}
fn version(raw: &str) -> String {
    format!("{:x}", Sha256::digest(raw.as_bytes()))
}

pub(crate) async fn retain(
    conn: &mut SqliteConnection,
    exec: &str,
    op: &str,
    raw: &str,
    quota: i64,
) -> Result<Option<(String, String)>> {
    let hash = version(raw);
    let original: Option<(String, String, Option<String>)> = sqlx::query_as(
        "SELECT handle,version,body FROM tool_artifacts WHERE execution=? AND operation=?",
    )
    .bind(exec)
    .bind(op)
    .fetch_optional(&mut *conn)
    .await?;
    if let Some((handle, previous, body)) = original {
        if previous != hash || body.as_deref() != Some(raw) {
            return Err("original tool artifact changed or was erased".into());
        }
        return Ok(Some((handle, hash)));
    }
    if let Some(seconds) = crate::settings::get().tooling.retention {
        sqlx::query(
            "UPDATE tool_artifacts SET body=NULL WHERE body IS NOT NULL AND execution!=?
            AND handle IN(SELECT handle FROM tool_artifact_times WHERE stored<=unixepoch()-?)",
        )
        .bind(exec)
        .bind(seconds)
        .execute(&mut *conn)
        .await?;
    }
    let bytes = i64::try_from(raw.len())?;
    let used: i64 = sqlx::query_scalar(
        "SELECT coalesce(sum(length(CAST(body AS BLOB))),0) FROM tool_artifacts",
    )
    .fetch_one(&mut *conn)
    .await?;
    if quota.saturating_sub(used) < bytes {
        return Ok(None);
    }
    let handle = new_id(conn).await?;
    sqlx::query("INSERT INTO tool_artifacts VALUES(?,?,?,?,?)")
        .bind(&handle)
        .bind(&hash)
        .bind(exec)
        .bind(op)
        .bind(raw)
        .execute(&mut *conn)
        .await?;
    Ok(Some((handle, hash)))
}

/// The entries of the longest list anywhere in a value.
fn longest(value: &Value) -> usize {
    match value {
        Value::Array(items) => items
            .iter()
            .map(longest)
            .max()
            .unwrap_or(0)
            .max(items.len()),
        Value::Object(fields) => fields.values().map(longest).max().unwrap_or(0),
        _ => 0,
    }
}
/// The same value with no list longer than `most`.
fn shortened(value: &Value, most: usize) -> Value {
    match value {
        Value::Array(items) => items
            .iter()
            .take(most)
            .map(|v| shortened(v, most))
            .collect(),
        Value::Object(fields) => Value::Object(
            fields
                .iter()
                .map(|(name, v)| (name.clone(), shortened(v, most)))
                .collect(),
        ),
        other => other.clone(),
    }
}

/// What a result asks its reader to do, which a preview of its text cannot say: the file to send, the
/// number to confirm. They move from `shown` into the cut result; hints give way first, then the middle of
/// the text to send, whose last line says what they agree to and how. That line is never cut: the room it
/// needs, returned here, may be more than the page.
fn carry(out: &mut Value, shown: &mut Value, limit: usize) -> usize {
    if !shown["action"]["send"].is_object() && shown["status"] != "confirmation_required" {
        return limit;
    }
    let Some(fields) = shown.as_object_mut() else {
        return limit;
    };
    for name in ["action", "status", "confirm", "command", "undo", "next"] {
        if let Some(field) = fields.remove(name) {
            out["result"][name] = field;
        }
    }
    for hint in ["undo", "command", "next"] {
        if size(out) > limit
            && let Some(cut) = out["result"].as_object_mut()
        {
            cut.remove(hint);
        }
    }
    let over = size(out).saturating_sub(limit);
    if over > 0
        && let Some(text) = out["result"]["action"]["send"]["text"].as_str()
    {
        let (head, last) = text.rsplit_once('\n').unwrap_or(("", text));
        let most = head.chars().count().saturating_sub(over + 1);
        let short = format!("{}…\n{last}", head.chars().take(most).collect::<String>());
        out["result"]["action"]["send"]["text"] = json!(short);
    }
    if out["result"]["status"] == "confirmation_required" {
        limit.max(size(out))
    } else {
        limit
    }
}

// The limit includes the complete JSON model receipt. A stored array length describes only
// that artifact; an original query's total and next_cursor have independent meanings.
pub async fn present(
    conn: &mut SqliteConnection,
    exec: &str,
    op: &str,
    original: Value,
    limit: usize,
    quota: i64,
) -> Result<Value> {
    let set = &crate::settings::get().tooling;
    let mut most = set.items.filter(|most| longest(&original) > *most);
    if most.is_some() {
        // A page of a stored result is what the model asked for; it is not stored again.
        let page: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM operations WHERE namespace=? AND operation_id=? AND target='read_result')",
        )
        .bind(exec)
        .bind(op)
        .fetch_one(&mut *conn)
        .await?;
        most = most.filter(|_| !page);
    }
    let fits = size(&original) <= limit;
    if fits && most.is_none() {
        return Ok(original);
    }
    let raw = original.to_string();
    let artifact = if set.stores {
        retain(conn, exec, op, &raw, quota).await?
    } else {
        None
    };
    let reason = match (&artifact, fits) {
        (None, _) if set.stores => "storage_full",
        (_, true) => "items",
        _ => "size",
    };
    let cursor = original["result"].get("next_cursor").cloned();
    let mut out = json!({"id":op,"state":original["state"],"result":{"truncated":true,"reason":reason,"total":original["result"].get("total")}});
    if let Some(cursor) = cursor {
        out["result"]["next_cursor"] = cursor;
    }
    if let Some((h, _)) = artifact {
        // read_more holds read_result's own parameters, so the model passes it back unchanged.
        out["result"]["read_more"] = json!({"handle":h});
    }
    let mut shown = original.get("result").unwrap_or(&original).clone();
    out["result"]["preview"] = json!("");
    let limit = carry(&mut out, &mut shown, limit);
    let text = match most {
        Some(most) => shortened(&shown, most).to_string(),
        None => shown.to_string(),
    };
    let chars: Vec<_> = text.chars().take(limit).collect();
    let mut low = 0;
    let mut high = chars.len();
    while low < high {
        let mid = (low + high).div_ceil(2);
        out["result"]["preview"] = json!(chars[..mid].iter().collect::<String>());
        if size(&out) <= limit {
            low = mid
        } else {
            high = mid - 1;
        }
    }
    out["result"]["preview"] = json!(chars[..low].iter().collect::<String>());
    if size(&out) > limit {
        return Err("tool result budget cannot hold continuation metadata".into());
    }
    Ok(out)
}
pub async fn authorize(
    conn: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    handle: &str,
    hash: &str,
) -> Result<String> {
    effects::authorize(conn, exec, actor, false).await?;
    let owner: String = sqlx::query_scalar(
        "SELECT execution FROM tool_artifacts WHERE handle=? AND version=? AND body IS NOT NULL",
    )
    .bind(handle)
    .bind(hash)
    .fetch_optional(&mut *conn)
    .await?
    .ok_or("artifact unavailable")?;
    if let Some(seconds) = crate::settings::get().tooling.retention {
        let expired: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM tool_artifact_times WHERE handle=? AND stored<=unixepoch()-?)",
        )
        .bind(handle)
        .bind(seconds)
        .fetch_one(&mut *conn)
        .await?;
        if expired {
            return Err("artifact unavailable".into());
        }
    }
    effects::authorize(conn, &owner, actor, false).await?;
    crate::operator::domain::trace::authorize_artifact(conn, handle, actor).await?;
    if owner != exec {
        // A Work the Host admitted for a private request (#577) only keeps that request's
        // continuity: across such turns stored results stay as readable as before it.
        let allowed:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM executions x JOIN executions y ON y.id=? LEFT JOIN events e ON e.id=x.source LEFT JOIN events f ON f.id=y.source
            WHERE x.id=? AND (x.work_id IS y.work_id OR ((x.work_id IS NULL OR EXISTS(SELECT 1 FROM work_accept_sources a WHERE a.work=x.work_id AND a.admission='host'))
              AND (y.work_id IS NULL OR EXISTS(SELECT 1 FROM work_accept_sources a WHERE a.work=y.work_id AND a.admission='host')))) AND ((x.origin IS NOT NULL AND x.origin=y.origin) OR (e.entry_id=f.entry_id AND x.original_actor=y.original_actor)))")
            .bind(exec).bind(&owner).fetch_one(conn).await?;
        if !allowed {
            return Err("artifact unavailable in current execution scope".into());
        }
    }
    Ok(owner)
}
/// One read_result call: which stored result, where in it, how to read it, and from where.
pub struct Read {
    pub handle: String,
    pub path: Vec<Value>,
    pub query: Option<String>,
    pub structure: bool,
    pub limit: Option<u64>,
    pub offset: u64,
}
impl Read {
    /// The stored-result reader's own selection.
    pub fn selection(&self) -> Value {
        let operation = if self.structure {
            "inspect"
        } else if self.query.is_some() {
            "search"
        } else {
            "get"
        };
        let mut out = json!({"handle":self.handle,"operation":operation,"path":self.path,"offset":self.offset});
        if let Some(query) = &self.query {
            out["query"] = json!(query);
        }
        if let Some(limit) = self.limit {
            out["limit"] = json!(limit);
        }
        out
    }
}
pub struct Snapshot {
    pub raw: String,
    pub hash: String,
    pub tool: String,
}
impl Snapshot {
    pub fn page(&self, args: &Value, budget: usize) -> Result<Value> {
        let mut args = args.clone();
        args["_tool_name"] = json!(self.tool);
        page(&self.raw, &args, budget)
    }
}
pub async fn load(
    conn: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    args: &Value,
) -> Result<Snapshot> {
    let handle = args["handle"].as_str().ok_or("missing handle")?;
    // Resolve once in the same read transaction; the final writer checks this
    // exact version again after decoding, even when the original API omits it.
    let row = sqlx::query("SELECT a.body,a.version,o.target FROM tool_artifacts a JOIN operations o ON o.namespace=a.execution AND o.operation_id=a.operation WHERE a.handle=? AND a.body IS NOT NULL")
        .bind(handle).fetch_optional(&mut *conn).await?.ok_or("artifact unavailable")?;
    let hash: String = row.try_get("version")?;
    if args
        .get("version")
        .is_some_and(|requested| requested.as_str() != Some(&hash))
    {
        return Err("artifact version unavailable".into());
    }
    authorize(conn, exec, actor, handle, &hash).await?;
    let raw: String = row.try_get("body")?;
    if version(&raw) != hash {
        return Err("artifact integrity check failed".into());
    }
    Ok(Snapshot {
        raw,
        hash,
        tool: row.try_get("target")?,
    })
}
pub fn page(raw: &str, args: &Value, budget: usize) -> Result<Value> {
    if !args["version"].is_string() {
        return legacy::page(raw, args, budget);
    }
    let root: Value = serde_json::from_str(raw)?;
    let path = args["path"].as_str().unwrap_or("/result");
    let value = root.pointer(path).ok_or("artifact path does not exist")?;
    let offset = usize::try_from(args["offset"].as_u64().unwrap_or(0))?;
    let limit =
        usize::try_from(args["limit"].as_u64().unwrap_or(READ_PAGE as u64))?.clamp(1, READ_PAGE);
    let (total, unit) = match value {
        Value::String(s) => (s.chars().count(), "characters"),
        Value::Array(a) => (a.len(), "items"),
        _ => (1, "value"),
    };
    if offset > total {
        return Err("offset beyond artifact length".into());
    }
    let make = |length: usize| -> Value {
        let next = offset + length;
        let part = match value {
            Value::String(s) => json!(s.chars().skip(offset).take(length).collect::<String>()),
            Value::Array(a) => json!(a[offset..next]),
            _ if length > 0 => value.clone(),
            _ => Value::Null,
        };
        json!({"handle":args["handle"],"version":args["version"],"path":path,"offset":offset,"offset_unit":unit,"length":length,"total":total,"next_offset":(next<total).then_some(next),"truncated":next<total,"reason":if next==total{None}else if length==0{Some("item_exceeds_budget")}else{Some("page_limit")},"value":part})
    };
    let mut low = 0;
    let mut high = limit.min(total - offset);
    while low < high {
        let n = (low + high).div_ceil(2);
        if size(&make(n)) <= budget {
            low = n;
        } else {
            high = n - 1;
        }
    }
    let out = make(low);
    if size(&out) > budget {
        return Err("page metadata exceeds tool result budget".into());
    }
    Ok(out)
}

/// Operator compatibility also accepts cursors issued before the original v4 API was restored.
pub fn operator_schema() -> Value {
    json!({"oneOf":[{"type": "object", "properties": {"handle": {"type": "string"}, "operation": {"type": "string", "enum": ["inspect", "get", "search", "text", "image"]}, "path": {"type": "array", "items": {"anyOf": [{"type": "string"}, {"type": "integer"}]}}, "offset": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1}, "query": {"type": "string"}}, "required": ["handle"], "additionalProperties": false},
        {"type":"object","properties":{"handle":{"type":"string"},"version":{"type":"string"},"path":{"type":"string"},"offset":{"type":"integer","minimum":0},"limit":{"type":"integer","minimum":1,"maximum":8000}},"required":["handle","version"],"additionalProperties":false}]})
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_cut_result_keeps_what_its_reader_must_act_on() {
        let whole = json!({"status":"confirmation_required","command":"skill install x","affects":"a".repeat(900),
            "undo":"no","confirm":"7","next":"n".repeat(200),
            "action":{"send":{"file":{"artifact_id":"f"},"text":format!("{}\nconfirm 7","t".repeat(600))}}});
        for limit in [2000, 500, 300] {
            let mut out =
                json!({"id":"1","state":"applied","result":{"truncated":true,"preview":""}});
            let mut shown = whole.clone();
            carry(&mut out, &mut shown, limit);
            let kept = &out["result"];
            assert!(size(&out) <= limit, "{limit}");
            assert_eq!(
                (
                    &kept["confirm"],
                    &kept["status"],
                    &kept["action"]["send"]["file"]["artifact_id"]
                ),
                (&json!("7"), &whole["status"], &json!("f"))
            );
            let text = kept["action"]["send"]["text"].as_str().unwrap();
            assert!(text.ends_with("\nconfirm 7"));
            assert_eq!(kept.get("next").is_some(), limit == 2000);
            assert_eq!(shown, json!({"affects":whole["affects"]}));
        }
        // What they agree to is the last line, whole on the smallest page as well.
        let mut long = whole.clone();
        let last = format!("purpose {} confirm 7", "p".repeat(1024));
        long["action"]["send"]["text"] = json!(format!("{}\n{last}", "t".repeat(600)));
        let mut out = json!({"id":"1","state":"applied","result":{"truncated":true,"preview":""}});
        let room = carry(&mut out, &mut long, 512);
        let text = out["result"]["action"]["send"]["text"].as_str().unwrap();
        assert_eq!((text, room), (&*format!("…\n{last}"), size(&out)));
        let mut plain = json!({"status":"ok","next":"x"});
        let mut out = json!({"result":{}});
        carry(&mut out, &mut plain, 10);
        assert_eq!(
            (out, plain),
            (json!({"result":{}}), json!({"status":"ok","next":"x"}))
        );
    }
}
