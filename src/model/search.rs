mod source;
pub(crate) use source::{public as public_url, public_ip};
mod worker;
use crate::{
    Result,
    runtime::main::Config as Profile,
    store::{Mutation, Store},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::{
    collections::HashMap,
    sync::{Arc, Weak},
};

#[derive(Clone, Copy, Default, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Mode {
    #[default]
    Disabled,
    Native,
    Tavily,
    Both,
}
#[derive(Clone, Copy, Default, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Strategy {
    #[default]
    External,
    Bridge,
    Native,
    Both,
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub mode: Mode,
    #[serde(default)]
    pub strategy: Strategy,
    pub connection: Option<Profile>,
    pub connection_id: Option<String>,
    pub credential_namespace: Option<String>,
    #[serde(default = "ttl")]
    pub cache_seconds: u32,
    #[serde(default = "count")]
    pub max_results: usize,
}
fn ttl() -> u32 {
    600
}
impl Config {
    pub fn bridge(&self) -> bool {
        matches!(self.mode, Mode::Native | Mode::Both)
            && matches!(self.strategy, Strategy::Bridge | Strategy::Both)
    }
    pub fn inline(&self) -> bool {
        matches!(self.mode, Mode::Native | Mode::Both)
            && matches!(self.strategy, Strategy::Native | Strategy::Both)
    }
    pub fn validate(&self) -> Result<()> {
        if !(1..=20).contains(&self.max_results) {
            return Err("search max_results must be between 1 and 20".into());
        }
        if self.cache_seconds > 86400 {
            return Err("search cache TTL exceeds 24 hours".into());
        }
        // Without a connection each search uses one the model file names, or the main model's own.
        if self.bridge()
            && let Some(p) = &self.connection
        {
            p.validate()?;
            // A Chat model searches where its profile says so (`profile_store::runtime::search` has looked).
            if p.protocol.is_chat() && p.profile_binding.is_none()
                || p.tool_choice
                    .as_deref()
                    .is_some_and(|choice| !matches!(choice, "auto" | "required"))
                || !p.native_web_search
                || p.binding_endpoint.is_some()
                || self
                    .connection_id
                    .as_deref()
                    .is_none_or(|s| s.trim().is_empty())
                || self
                    .credential_namespace
                    .as_deref()
                    .is_none_or(|s| s.trim().is_empty())
            {
                return Err("native search requires an authorized capable profile, connection and credential namespace".into());
            }
        }
        Ok(())
    }
}
pub struct Engine {
    cfg: Config,
    client: reqwest::Client,
    /// The searches being made, by what they ask of whom: only the same one waits, for its answer.
    asking: std::sync::Mutex<HashMap<String, Weak<tokio::sync::Mutex<()>>>>,
}
impl Engine {
    fn asking(&self, key: String) -> Arc<tokio::sync::Mutex<()>> {
        let mut asking = self
            .asking
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        asking.retain(|_, lock| lock.strong_count() > 0);
        if let Some(lock) = asking.get(&key).and_then(Weak::upgrade) {
            return lock;
        }
        let lock = Arc::default();
        asking.insert(key, Arc::downgrade(&lock));
        lock
    }
}
pub fn start(cfg: Option<Config>) -> Result<Option<Arc<Engine>>> {
    cfg.map(|cfg| -> Result<_> {
        cfg.validate()?;
        Ok(Arc::new(Engine {
            cfg,
            client: reqwest::Client::builder()
                .connect_timeout(crate::model::chain::CONNECT_TIMEOUT)
                .timeout(crate::settings::get().web.timeout)
                .redirect(reqwest::redirect::Policy::none())
                .build()?,
            asking: std::sync::Mutex::default(),
        }))
    })
    .transpose()
}
#[derive(Deserialize, Serialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Query {
    pub query: String,
    #[serde(default = "topic")]
    pub topic: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub time_range: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub start_date: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub end_date: Option<String>,
    #[serde(default = "count")]
    pub max_results: usize,
    /// read_webpage: the one public page to read, the query being the question about it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub url: Option<String>,
}
fn topic() -> String {
    "general".into()
}
pub const DEFAULT_COUNT: usize = 5;
fn count() -> usize {
    DEFAULT_COUNT
}
impl Query {
    fn normalize(mut self) -> Result<Self> {
        self.query = self.query.split_whitespace().collect::<Vec<_>>().join(" ");
        for date in [&self.start_date, &self.end_date].into_iter().flatten() {
            chrono::NaiveDate::parse_from_str(date, "%Y-%m-%d")?;
        }
        if self.query.is_empty()
            || self.query.chars().count() > 2048
            || !matches!(self.topic.as_str(), "general" | "news")
            || !(1..=20).contains(&self.max_results)
            || self
                .time_range
                .as_deref()
                .is_some_and(|s| !matches!(s, "day" | "week" | "month" | "year"))
            || matches!((&self.start_date,&self.end_date),(Some(s),Some(e)) if s>e)
            || self.url.as_deref().is_some_and(|u| {
                !(u.starts_with("https://") || u.starts_with("http://")) || u.chars().count() > 2048
            })
        {
            return Err("invalid search constraints".into());
        }
        Ok(self)
    }
    fn wire(&self, p: &Profile) -> Result<Value> {
        let mut fields = Vec::new();
        fn field(k: &str, v: &Value) -> String {
            format!("{}: {}", json!(k), v)
        }
        fields.push(field("query", &json!(self.query)));
        fields.push(field("topic", &json!(self.topic)));
        for (k, v) in [
            ("time_range", &self.time_range),
            ("start_date", &self.start_date),
            ("end_date", &self.end_date),
        ] {
            if let Some(s) = v {
                fields.push(field(k, &json!(s)))
            }
        }
        fields.push(field("max_results", &json!(self.max_results)));
        let prompt = if let Some(url) = &self.url {
            fields.push(field("url", &json!(url)));
            format!(
                "请使用已声明的原生网页工具读取下面 url 指定的公开网页，依据网页实际内容回答 query 中的问题，并把该网页列为来源。读不到时如实说明；不要编造内容或来源。\n{{{}}}",
                fields.join(", ")
            )
        } else {
            format!(
                "请使用已声明的原生网页搜索查找以下问题的公开来源。只依据实际搜索到的来源回答；不要编造 URL、来源或发布日期。日期无法核实时请说明。\n{{{}}}",
                fields.join(", ")
            )
        };
        p.protocol.request(json!({"model":p.model,"max_tokens":p.max_output,"messages":[{"role":"user","content":prompt}],"stream":false}),p,None)
    }
}
#[derive(clap::Args, Serialize, Deserialize)]
pub struct Action {
    pub execution: String,
    pub actor: String,
    pub operation: String,
    pub request: String,
}
pub enum Change {
    Prepare {
        cfg: Config,
        exec: String,
        actor: String,
        op: String,
        query: Query,
        namespace: String,
    },
    Finish {
        cfg: Config,
        exec: String,
        actor: String,
        logical: String,
        query: Query,
        reply: worker::Reply,
    },
    Tool {
        exec: String,
        actor: String,
        op: String,
        value: Value,
        ok: bool,
    },
}
pub async fn apply(conn: &mut SqliteConnection, c: &Change) -> Result<Value> {
    worker::apply(conn, c).await
}
pub async fn invoke(store: &Store, act: Action) -> Result<Value> {
    worker::run(
        store,
        &act.execution,
        &act.actor,
        &act.operation,
        serde_json::from_str(&act.request)?,
    )
    .await
}
pub async fn tool(
    store: &Store,
    exec: &str,
    actor: &str,
    op: &str,
    mut query: Query,
    original_limit: Option<usize>,
) -> Result<()> {
    // Older paid manifests accepted an explicit count; their original profile has no limit field.
    if let Some(limit) = original_limit
        && query.url.is_none()
    {
        query.max_results = limit;
    }
    let reads = query.url.is_some();
    let result = worker::run(store, exec, actor, op, query).await;
    let (ok, mut v) = match result {
        Ok(v) => (v["status"] == "complete" || v["status"] == "partial", v),
        Err(_) => (false, json!({"status":"search_unavailable"})),
    };
    if !reads {
        v = told(&v, ok);
    }
    store
        .write(Mutation::Search(Box::new(Change::Tool {
            exec: exec.into(),
            actor: actor.into(),
            op: op.into(),
            value: v,
            ok,
        })))
        .await?;
    Ok(())
}

/// What a model reads of its search (oracle AgentToolService._web_response_json and NativeSearchBridge._search):
/// the sources with what was said of each, or why there are none.
fn told(found: &Value, ok: bool) -> Value {
    if ok {
        let mut told = json!({"query":found["query"],"sources":[]});
        for source in found["sources"].as_array().into_iter().flatten() {
            let mut shown = serde_json::Map::new();
            for name in ["source_id", "title", "url", "snippet"] {
                let value = &source[name];
                // A title that only repeats the address adds nothing.
                if !value.is_null() && value != "" && !(name == "title" && *value == source["url"])
                {
                    shown.insert(name.into(), value.clone());
                }
            }
            if let Some(sources) = told["sources"].as_array_mut() {
                sources.push(Value::Object(shown));
            }
        }
        for name in ["partial_failure", "date_filter_unverified"] {
            if found[name] == true {
                told[name] = json!(true);
            }
        }
        if found["provider_summary"].is_string() {
            told["provider_summary"] = found["provider_summary"].clone();
        }
        return told;
    }
    let status = found["status"].as_str().unwrap_or_default();
    let (error, message) = match (status, found["http_status"].as_u64()) {
        ("no_search_evidence", _) if found["searched"] == true => (
            "no_search_evidence",
            "上游执行了搜索，但没有返回可核对的来源链接；它的回答不作为证据",
        ),
        ("no_search_evidence", _) => ("no_search_evidence", "上游没有执行搜索，也没有返回来源链接"),
        ("rejected", Some(401 | 403)) => (
            "authentication_failed",
            "模型服务拒绝了搜索请求：密钥无效，或账号没有开通联网搜索",
        ),
        ("unknown", _) | ("rejected", None | Some(500..)) => (
            "search_upstream_unavailable",
            "搜索上游暂时不可用或超时，本次没有结果",
        ),
        ("search_unavailable", _) => ("search_unavailable", "联网搜索现在不可用，未发出请求"),
        _ => ("search_failed", "原生搜索请求失败"),
    };
    json!({"status":status,"error":error,"message":message})
}

/// Attribute a search to its original execution without occupying the caller’s model step.
pub(crate) async fn activate_child(
    conn: &mut SqliteConnection,
    exec: &str,
    entry: &str,
    logical: &str,
    namespace: &str,
) -> Result<()> {
    use crate::{identity::new_id, runtime::execution};
    let child = new_id(conn).await?;
    sqlx::query("INSERT INTO main_origins(ref,kind,conversation,parent) VALUES(?,'child',?,?)")
        .bind(logical)
        .bind(entry)
        .bind(exec)
        .execute(&mut *conn)
        .await?;
    sqlx::query("INSERT INTO executions(id,origin,state,work_id) SELECT ?,?,'running',work_id FROM executions WHERE id=?").bind(&child).bind(logical).bind(exec).execute(&mut *conn).await?;
    sqlx::query("INSERT OR IGNORE INTO main_dependencies SELECT ?1,e.id FROM events e WHERE e.id IN(SELECT source FROM executions WHERE id=?2 UNION SELECT event FROM main_dependencies WHERE execution=?2)").bind(&child).bind(exec).execute(&mut *conn).await?;
    sqlx::query_scalar::<_,String>("INSERT INTO budget_members SELECT ?1,m.root FROM budget_members m JOIN main_origins o ON o.parent=m.execution JOIN executions x ON x.origin=o.ref WHERE x.id=?1 AND o.ref=?2 RETURNING root").bind(&child).bind(logical).fetch_one(&mut *conn).await?;
    execution::activate(conn, &child, logical, namespace).await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_model_reads_its_sources_once_or_why_there_are_none() {
        let page = "https://example.com/a";
        let found = json!({"query":"q","status":"complete","partial_failure":false,"native_events":1,
            "date_filter_unverified":true,"logical":"l","sources":[
                {"source_id":"1","url":page,"domain":"example.com","title":page},
                {"source_id":"2","url":"https://example.com/b","domain":"example.com","title":"B"}]});
        assert_eq!(
            told(&found, true),
            json!({"query":"q","date_filter_unverified":true,"sources":[
                {"source_id":"1","url":page},
                {"source_id":"2","url":"https://example.com/b","title":"B"}]})
        );
        let error = |found: Value| told(&found, false)["error"].clone();
        assert_eq!(
            error(json!({"status":"no_search_evidence"})),
            "no_search_evidence"
        );
        for http in [json!(null), json!(503)] {
            assert_eq!(
                error(json!({"status":"rejected","http_status":http})),
                "search_upstream_unavailable"
            );
        }
        assert_eq!(
            error(json!({"status":"rejected","http_status":403})),
            "authentication_failed"
        );
        assert_eq!(
            error(json!({"status":"rejected","http_status":429})),
            "search_failed"
        );
        let said = |searched: bool| {
            told(
                &json!({"status":"no_search_evidence","searched":searched}),
                false,
            )["message"]
                .clone()
        };
        assert_ne!(said(true), said(false));
    }
}
