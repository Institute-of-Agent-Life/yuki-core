use crate::{
    Result,
    identity::new_id,
    runtime::{effects, execution},
    store::{Mutation, Store},
};
use clap::Subcommand;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::collections::HashSet;

#[derive(clap::Args, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Reservation {
    pub(crate) activation: String,
    pub(crate) logical: String,
    pub(crate) input: i64,
    pub(crate) output: i64,
    #[arg(long)]
    pub(crate) safe_rate_limit_once: bool,
    #[arg(long)]
    pub(crate) native_tools: bool,
    #[arg(long)]
    pub(crate) request: String,
    /// Main-chain requests only, set by the callers that reserve them (oracle 0161).
    #[arg(skip)]
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) kind: Option<RequestKind>,
    #[arg(skip)]
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) chain: Option<String>,
    /// The purpose the request serves, so each purpose's fallback fact reads its own answers.
    #[arg(skip)]
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) task: Option<String>,
    /// The hop whose provider state the request carries: it is sent there and never falls back.
    #[arg(skip)]
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) continuation: Option<i64>,
    /// The logical request a fallback hop builds its own body from (`chain::next`). Only a
    /// request that may walk its chain keeps one.
    #[arg(skip)]
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) ask: Option<String>,
}

/// Which request of a Main chain a logical request is; it never enters the request bytes.
#[derive(Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RequestKind {
    Main,
    ExecutionCompact,
    PublicCompact,
}
impl RequestKind {
    fn as_str(self) -> &'static str {
        match self {
            Self::Main => "main",
            Self::ExecutionCompact => "execution_compact",
            Self::PublicCompact => "public_compact",
        }
    }
}

/// A budget that cannot pay for one more physical request. Between two hops of a chain
/// this, and only this, ends the walk on the refusal already recorded.
#[derive(Debug)]
pub(crate) struct BudgetExhausted(pub(crate) &'static str);

impl std::fmt::Display for BudgetExhausted {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}

impl std::error::Error for BudgetExhausted {}

/// The profile an attempt of a logical request is sent with, from the purpose's frozen
/// contract. A fallback carries the body built for it and its output bound.
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Hop {
    pub(crate) index: i64,
    pub(crate) profile_id: Option<String>,
    pub(crate) provider: Option<String>,
    pub(crate) model: String,
    pub(crate) revision: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) request: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) output: Option<i64>,
    /// Which resend of the same bytes to the same profile this is; zero for the first send.
    #[serde(default, skip_serializing_if = "first_send")]
    pub(crate) resend: u64,
}

fn first_send(resend: &u64) -> bool {
    *resend == 0
}

impl Hop {
    /// What tells this attempt from the others of its logical request.
    pub(crate) fn key(&self) -> String {
        if self.resend == 0 {
            self.index.to_string()
        } else {
            format!("{}-r{}", self.index, self.resend)
        }
    }
}

#[derive(Subcommand, Serialize, Deserialize)]
#[serde(tag = "method", rename_all = "snake_case", deny_unknown_fields)]
pub enum Action {
    Root {
        execution: String,
        slots: i64,
        units: i64,
    },
    Child {
        execution: String,
        parent: String,
    },
    Activate {
        execution: String,
        id: String,
        profile: String,
    },
    AttachWork {
        execution: String,
        work: String,
    },
    Cancel {
        execution: String,
    },
    Reserve(Reservation),
    Dispatch {
        logical: String,
        attempt: String,
        /// The hop an in-process caller sends: the first names its purpose's own profile,
        /// a later one a fallback. Without it the first attempt reads Main's dimensions.
        #[arg(skip)]
        #[serde(default, skip_serializing_if = "Option::is_none")]
        next: Option<Hop>,
    },
    Unknown {
        attempt: String,
        /// Which failure left it unknown, as `chain::failure` names it.
        #[arg(skip)]
        #[serde(default, skip_serializing_if = "Option::is_none")]
        diagnostic: Option<String>,
    },
    /// The hops a request's walk passed over unsent, as a JSON list of `chain::Skipped`.
    #[command(skip)]
    Skip {
        logical: String,
        hops: String,
    },
    /// The request never reached the provider: preparing it or connecting failed.
    NotSent {
        attempt: String,
        #[arg(long, default_value = "connect_failed")]
        refusal: String,
        /// The variable that holds no key, or that the time to connect was over.
        #[arg(long)]
        diagnostic: Option<String>,
    },
    Hold {
        attempt: String,
        body: String,
        usage: String,
        #[arg(skip)]
        partial_bytes: Option<Vec<u8>>,
        diagnostic: String,
        #[arg(action=clap::ArgAction::Set)]
        unknown: bool,
        status: i64,
    },
    Rejected {
        attempt: String,
        status: i64,
        #[arg(long)]
        unbilled_before_model: bool,
        body: String,
        usage: String,
        /// How many seconds the refusal asked its caller to wait (`retry::asked`).
        #[arg(skip)]
        #[serde(default, skip_serializing_if = "Option::is_none")]
        retry_after: Option<f64>,
    },
    Response {
        attempt: String,
        body: String,
        usage: String,
        intents: String,
    },
    Pair {
        logical: String,
        ordinal: i64,
    },
    Usage {
        root: String,
    },
    Inspect {
        logical: String,
    },
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Tool {
    call_id: String,
    action: effects::Operation,
    target: String,
    payload: Value,
    #[serde(default)]
    rejected: Option<String>,
    #[serde(default)]
    message: Option<String>,
}

/// The turn goes on without an answer to `logical`, for a person said something new or resumed its Work: another
/// request may be reserved after it, in this same transaction. One that never ended is not passed.
pub(crate) async fn pass(conn: &mut SqliteConnection, logical: &str) -> Result<()> {
    let passed = sqlx::query(
        "UPDATE model_requests SET passed=1 WHERE id=?1 AND EXISTS(SELECT 1 FROM model_attempts WHERE logical=?1)
         AND NOT EXISTS(SELECT 1 FROM model_attempts WHERE logical=?1 AND state IN('response','paired'))",
    )
    .bind(logical)
    .execute(conn)
    .await?;
    if passed.rows_affected() != 1 {
        return Err("the original logical request has not ended".into());
    }
    Ok(())
}

/// A new exclusive owner cannot know whether the previous HTTP write reached a provider.
pub async fn recover_unanswered(conn: &mut SqliteConnection) -> Result<()> {
    sqlx::query(
        "UPDATE model_attempts SET state='unknown',ever_unknown=1 WHERE state='dispatched'",
    )
    .execute(conn)
    .await?;
    Ok(())
}

pub async fn invoke(store: &Store, action: Action) -> Result<Value> {
    match action {
        Action::Usage { root } => {
            let mut tx = store.readers().begin().await?;
            usage(&mut tx, &root).await
        }
        Action::Inspect { logical } => {
            let mut tx = store.readers().begin().await?;
            inspect(&mut tx, &logical).await
        }
        other => store.write(Mutation::Model(Box::new(other))).await,
    }
}

async fn reserve(conn: &mut SqliteConnection, reservation: &Reservation) -> Result<Value> {
    let activation = reservation.activation.as_str();
    let logical = reservation.logical.as_str();
    let (input, output) = (reservation.input, reservation.output);
    let (safe, native) = (reservation.safe_rate_limit_once, reservation.native_tools);
    let body = valid_json(&reservation.request)?;
    if !body.is_object() {
        return Err("a logical model request must be an object".into());
    }
    let context = sqlx::query(
        "SELECT a.execution, m.root, e.work_id FROM activations a
         JOIN budget_members m ON m.execution=a.execution
         JOIN executions e ON e.id=a.execution WHERE a.id=?",
    )
    .bind(activation)
    .fetch_one(&mut *conn)
    .await?;
    let exec: String = context.try_get("execution")?;
    execution::eligible(conn, &exec).await?;
    let root: String = context.try_get("root")?;
    let units = input
        .checked_add(output)
        .filter(|_| input >= 0 && output >= 0)
        .ok_or("invalid requested units")?;
    let kind = reservation.kind.map(RequestKind::as_str);
    let chain = reservation.chain.as_deref();
    let task = reservation.task.as_deref();
    let continuation = reservation.continuation;
    if continuation.is_some_and(|hop| hop < 0) {
        return Err("invalid continuation hop".into());
    }
    let existing = sqlx::query(
        "SELECT activation, estimated_input, max_output, retry_unbilled, native_tools, request_json,
         request_kind, request_chain, route_task, continuation, ask_json FROM model_requests WHERE id=?",
    )
    .bind(logical)
    .fetch_optional(&mut *conn)
    .await?;
    if let Some(old) = existing {
        let same = old.try_get::<String, _>("activation")? == activation
            && old.try_get::<i64, _>("estimated_input")? == input
            && old.try_get::<i64, _>("max_output")? == output
            && old.try_get::<bool, _>("retry_unbilled")? == safe
            && old.try_get::<bool, _>("native_tools")? == native
            && old.try_get::<Option<&str>, _>("request_kind")? == kind
            && old.try_get::<Option<&str>, _>("request_chain")? == chain
            && old.try_get::<Option<&str>, _>("route_task")? == task
            && old.try_get::<Option<i64>, _>("continuation")? == continuation
            && old.try_get::<Option<&str>, _>("ask_json")? == reservation.ask.as_deref()
            && valid_json(old.try_get("request_json")?)? == body;
        if !same {
            return Err("logical request conflicts with original reservation".into());
        }
    } else {
        if safe && native {
            return Err("native-tool call cannot opt into an unbilled retry".into());
        }
        let unresolved: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM model_requests prior
             JOIN activations previous ON previous.id=prior.activation
             WHERE previous.execution=? AND NOT EXISTS(SELECT 1 FROM closed_local_compacts c WHERE c.logical=prior.id)
             AND NOT prior.passed AND NOT EXISTS(SELECT 1 FROM model_requests again WHERE again.retry_of=prior.id) AND NOT EXISTS(
                SELECT 1 FROM model_attempts t WHERE t.logical=prior.id AND
                (t.state='paired' OR (t.state='response' AND NOT EXISTS(
                  SELECT 1 FROM model_tool_intents i WHERE i.logical=prior.id)))))",
        )
        .bind(&exec)
        .fetch_one(&mut *conn)
        .await?;
        if unresolved {
            return Err("resume the original logical request before admitting a new step".into());
        }
        let taken = sqlx::query(
            "UPDATE root_budgets SET reserved_requests=reserved_requests+1, reserved_units=reserved_units+?
             WHERE root=? AND reserved_requests<max_requests AND reserved_units<=max_units-?",
        )
        .bind(units).bind(&root).bind(units).execute(&mut *conn).await?;
        if taken.rows_affected() != 1 {
            return Err(Box::new(BudgetExhausted("root budget exhausted")));
        }
        sqlx::query(
            "INSERT INTO model_requests(id,activation,ordinal,root,original_work_id,estimated_input,
                 max_output,retry_unbilled,native_tools,request_json,request_kind,request_chain,route_task,continuation,ask_json)
             VALUES(?,?,(SELECT coalesce(max(ordinal),-1)+1 FROM model_requests WHERE activation=?),?,?,?,?,?,?,?,?,?,?,?,?)",
        )
        .bind(logical).bind(activation).bind(activation).bind(&root)
        .bind(context.try_get::<Option<String>,_>("work_id")?)
        .bind(input).bind(output).bind(safe).bind(native).bind(&reservation.request)
        .bind(kind).bind(chain).bind(task).bind(continuation).bind(&reservation.ask)
        .execute(conn).await?;
    }
    Ok(json!({"logical":logical,"root":root,"estimated_input":input,"reserved_output":output}))
}

async fn dispatch(
    conn: &mut SqliteConnection,
    logical: &str,
    attempt: &str,
    next: Option<&Hop>,
) -> Result<Value> {
    if let Some(old) = sqlx::query("SELECT logical,state FROM model_attempts WHERE id=?")
        .bind(attempt)
        .fetch_optional(&mut *conn)
        .await?
    {
        if old.try_get::<String, _>("logical")? != logical {
            return Err("physical attempt belongs to another request".into());
        }
        return Ok(
            json!({"attempt":attempt,"dispatch_now":false,"state":old.try_get::<String,_>("state")?}),
        );
    }
    let meta=sqlx::query("SELECT a.execution,a.profile_contract,r.root,r.retry_unbilled,r.native_tools,r.request_json,r.continuation,r.ask_json
        FROM model_requests r JOIN activations a ON a.id=r.activation WHERE r.id=?")
        .bind(logical).fetch_one(&mut *conn).await?;
    let execution = meta.try_get("execution")?;
    let actor = execution::eligible(conn, execution).await?;
    crate::context::compact_public::job::may_send(conn, logical).await?;
    if crate::social::model_receipt::stale(conn, execution, &actor).await? {
        return Err(Box::new(crate::social::model_receipt::SourceChanged));
    }
    let contract: String = meta.try_get("profile_contract")?;
    let continuation: Option<i64> = meta.try_get("continuation")?;
    let previous=sqlx::query("SELECT ordinal,state,retry_proof,hop,profile_id,provider,model,revision,status_code,response,usage_json,refusal,hop_request
        FROM model_attempts WHERE logical=? ORDER BY ordinal DESC LIMIT 1")
        .bind(logical).fetch_optional(&mut *conn).await?;
    let mut raw: String = meta.try_get("request_json")?;
    // A fallback's own paid bytes; the first attempt sends the logical request's.
    let mut sent = None;
    let mut set_aside = None;
    let (ordinal, route) = match (previous, next) {
        (None, None) => {
            if continuation.is_some() {
                return Err("a continued request names the hop holding its state".into());
            }
            let head: Option<(Option<String>, Option<String>, Option<String>)> = sqlx::query_as(
                "SELECT nullif(profile_id,''),nullif(provider,''),nullif(model,'') FROM model_usage_dimensions WHERE logical=?",
            )
            .bind(logical)
            .fetch_optional(&mut *conn)
            .await?;
            let (profile_id, provider, model) = head.unwrap_or_default();
            (
                0,
                Route {
                    hop: 0,
                    profile_id,
                    provider,
                    model,
                    revision: Some(contract.clone()),
                },
            )
        }
        (None, Some(hop)) => {
            // The first attempt goes where the request's provider state is, or to the head,
            // and the head is the purpose's own frozen contract.
            if hop.index != continuation.unwrap_or(0) || hop.request.is_some() {
                return Err("the first attempt goes to the request's own hop".into());
            }
            let mut route = Route::from(hop);
            if hop.index == 0 {
                route.revision = Some(contract.clone());
            }
            (0, route)
        }
        (Some(row), None) => {
            // Judged again from the stored refusal, so retry authority an attempt kept from
            // before 0068 cannot outlive a quota refusal.
            let status = row
                .try_get::<Option<i64>, _>("status_code")?
                .unwrap_or_default();
            let response = row
                .try_get::<Option<String>, _>("response")?
                .unwrap_or_default();
            if row.try_get::<i64, _>("ordinal")? != 0
                || row.try_get::<String, _>("state")? != "rejected"
                || !row.try_get::<bool, _>("retry_proof")?
                || !meta.try_get::<bool, _>("retry_unbilled")?
                || meta.try_get::<bool, _>("native_tools")?
                || refusal(status, &response).0 == "quota_exhausted"
            {
                return Err("query original attempt; retry not authorized".into());
            }
            (1, Route::of(&row)?)
        }
        (Some(row), Some(hop)) => {
            // Only refusals that prove the provider never accepted any attempt of this request
            // may lead to another profile; a possibly paid attempt never buys a second, and a
            // request carrying a hop's provider state never leaves that hop.
            let accepted: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM model_attempts WHERE logical=? AND (state!='rejected' OR NOT not_accepted OR ever_unknown))",
            )
            .bind(logical)
            .fetch_one(&mut *conn)
            .await?;
            let (Some(request), Some(output)) = (&hop.request, hop.output) else {
                return Err("a fallback hop carries its own body".into());
            };
            let last: i64 = row.try_get("hop")?;
            let paid: Option<String> = row.try_get("hop_request")?;
            let body = valid_json(request)?;
            // A transport refusal may be sent again as it was, to the profile that never took it;
            // a request with provider-native tools never is (oracle JSONHTTPProvider.complete).
            let again = hop.resend > 0;
            let authorized = if again {
                hop.index == last
                    && row
                        .try_get::<Option<&str>, _>("refusal")?
                        .is_some_and(resendable)
                    && *request == *paid.as_ref().unwrap_or(&raw)
                    && !super::chain::native_tools(&body)
            } else {
                continuation.is_none() && hop.index > last
            };
            if accepted || !authorized {
                return Err("query original attempt; fallback not authorized".into());
            }
            if !body.is_object() {
                return Err("a logical model request must be an object".into());
            }
            // The hop's own body, built before this reservation, prices it.
            let units = i64::try_from(request.len())?
                .checked_add(output)
                .filter(|_| output >= 0)
                .ok_or("invalid requested units")?;
            // While no hop has sent anything, the request already reserved pays for this one, in this
            // one's units (oracle executor: another request is reserved only `if physical`).
            let unsent: Option<i64> = sqlx::query_scalar(
                "SELECT CASE WHEN EXISTS(SELECT 1 FROM model_attempts WHERE logical=r.id
                     AND coalesce(refusal,'') NOT IN('not_sent','credential_missing')) THEN NULL
                 ELSE coalesce((SELECT reserved_units FROM model_attempts WHERE logical=r.id ORDER BY ordinal DESC LIMIT 1),
                     r.estimated_input+r.max_output) END FROM model_requests r WHERE r.id=?",
            )
            .bind(logical)
            .fetch_one(&mut *conn)
            .await?;
            let taken = sqlx::query(
                "UPDATE root_budgets SET reserved_requests=reserved_requests+?1, reserved_units=reserved_units+?2
                 WHERE root=?3 AND reserved_requests+?1<=max_requests AND reserved_units+?2<=max_units",
            )
            .bind(i64::from(unsent.is_none()))
            .bind(units - unsent.unwrap_or(0))
            .bind(meta.try_get::<&str, _>("root")?)
            .execute(&mut *conn)
            .await?;
            set_aside = Some(units);
            if taken.rows_affected() != 1 {
                return Err(Box::new(BudgetExhausted("root budget exhausted")));
            }
            raw = request.clone();
            // The logical request's own bytes stay in one place, however often they are sent.
            sent = if again { paid } else { Some(request.clone()) };
            (row.try_get::<i64, _>("ordinal")? + 1, Route::from(hop))
        }
    };
    sqlx::query("INSERT INTO model_attempts(id,logical,ordinal,state,hop,profile_id,provider,model,revision,hop_request,reserved_units) VALUES(?,?,?,'dispatched',?,?,?,?,?,?,?)")
        .bind(attempt)
        .bind(logical)
        .bind(ordinal)
        .bind(route.hop)
        .bind(&route.profile_id)
        .bind(&route.provider)
        .bind(&route.model)
        .bind(&route.revision)
        .bind(&sent)
        .bind(set_aside)
        .execute(&mut *conn)
        .await?;
    let told = session(conn, logical).await?;
    Ok(
        json!({"attempt":attempt,"logical":logical,"session":told,"ordinal":ordinal,"hop":route.hop,"profile_id":route.profile_id,"revision":route.revision,
            "request_raw":raw,"continuation":continuation,"ask":meta.try_get::<Option<String>,_>("ask_json")?,"profile_contract":contract,"dispatch_now":true}),
    )
}

/// Whose request this is, as the provider's `x-session-id` tells it: the conversation, its session and
/// the Work, all names the core drew at random (oracle `TurnExecution`, `StructuredTaskRunner` and
/// `NativeSearchBridge`). Only a turn's requests have one: its own, a structured task's it runs and a
/// native search's.
pub(crate) async fn session(conn: &mut SqliteConnection, logical: &str) -> Result<Option<String>> {
    Ok(sqlx::query_scalar(
        "SELECT 'yuki:'||t.conversation||':g'||t.window||':'||coalesce('work:'||w.work,'main')
         FROM model_requests r JOIN activations a ON a.id=r.activation JOIN executions x ON x.id=a.execution
         LEFT JOIN main_origins o ON o.ref=x.origin
         JOIN main_turns t ON t.execution=CASE
             WHEN EXISTS(SELECT 1 FROM main_turns own WHERE own.execution=x.id) THEN x.id
             WHEN o.kind='child' OR o.kind='plugin' AND EXISTS(SELECT 1 FROM host_aux_requests h
                 WHERE h.logical=r.id AND h.task IS NOT NULL) THEN o.parent END
         LEFT JOIN work_runs w ON w.execution=t.execution WHERE r.id=?",
    )
    .bind(logical)
    .fetch_optional(conn)
    .await?)
}

/// The profile one physical attempt was sent with.
struct Route {
    hop: i64,
    profile_id: Option<String>,
    provider: Option<String>,
    model: Option<String>,
    revision: Option<String>,
}
impl From<&Hop> for Route {
    fn from(hop: &Hop) -> Self {
        Self {
            hop: hop.index,
            profile_id: hop.profile_id.clone(),
            provider: hop.provider.clone(),
            model: Some(hop.model.clone()),
            revision: Some(hop.revision.clone()),
        }
    }
}
impl Route {
    fn of(row: &sqlx::sqlite::SqliteRow) -> Result<Self> {
        Ok(Self {
            hop: row.try_get("hop")?,
            profile_id: row.try_get("profile_id")?,
            provider: row.try_get("provider")?,
            model: row.try_get("model")?,
            revision: row.try_get("revision")?,
        })
    }
}

/// Whether a response shows the provider worked on the request: any positive count in its raw
/// `usage` or `usageMetadata`, nested ones included, or in the usage its adapter parsed. Both
/// a fallback and the same-profile retry ask this, and any positive count forbids either.
pub(crate) fn accepted(raw: &str, parsed: &str) -> bool {
    let body = valid_json(raw).unwrap_or(Value::Null);
    positive(&body["usage"])
        || positive(&body["usageMetadata"])
        || positive(&valid_json(parsed).unwrap_or(Value::Null))
}

/// Whether a raw receipt reports any count beyond the input the provider read: every positive
/// count outside the input fields, their details included, is output, reasoning, a total, a
/// cost or a tool the provider ran.
fn beyond_input(raw: &str) -> bool {
    const INPUT: [&str; 13] = [
        "prompt_tokens",
        "prompt_tokens_details",
        "input_tokens",
        "input_tokens_details",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "cache_creation",
        "promptTokenCount",
        "promptTokensDetails",
        "cachedContentTokenCount",
        "cacheTokensDetails",
        "toolUsePromptTokenCount",
        "toolUsePromptTokensDetails",
    ];
    let body = valid_json(raw).unwrap_or(Value::Null);
    [&body["usage"], &body["usageMetadata"]]
        .iter()
        .any(|usage| {
            usage.as_object().is_some_and(|fields| {
                fields
                    .iter()
                    .any(|(key, value)| !INPUT.contains(&key.as_str()) && positive(value))
            })
        })
}

fn positive(value: &Value) -> bool {
    match value {
        Value::Number(n) => n.as_f64().is_some_and(|n| n > 0.0),
        Value::Array(items) => items.iter().any(positive),
        Value::Object(fields) => fields.values().any(positive),
        _ => false,
    }
}

/// Whether a refusal is of the transport's kind, which the same profile may answer a moment later
/// (oracle: RETRY_ERRORS). The provider's explicit refusals are sent once.
pub(crate) fn resendable(refusal: &str) -> bool {
    matches!(refusal, "connect_failed" | "unavailable")
}

/// A refusal's class, read from the status and the structured error identifiers only, never
/// the error text (oracle: check_provider_response), and whether it proves the provider never
/// accepted the request (oracle: NOT_ACCEPTED_ERRORS). A gateway timeout may follow a paid
/// acceptance, and a refusal that reports any positive usage count was worked on.
pub(crate) fn refusal(status: i64, raw: &str) -> (&'static str, bool) {
    let body = valid_json(raw).unwrap_or(Value::Null);
    let error = &body["error"];
    let quota = ["type", "code"].iter().any(|key| {
        matches!(
            error[*key].as_str(),
            Some(
                "insufficient_quota"
                    | "subscription_sharing_usage_limit_exceeded"
                    | "subscription_sharing_workplace_individual_usage_limit_exceeded"
            )
        )
    });
    // Compatible services and Zhipu name a missing model by its code.
    let missing =
        error["code"] == "model_not_found" || error["code"] == "1211" || error["code"] == 1211;
    let class = match status {
        504 => "gateway_timeout",
        500..=599 => "unavailable",
        401 | 403 => "authentication",
        429 if quota => "quota_exhausted",
        429 => "rate_limited",
        400 | 404 if missing => "model_unavailable",
        400 => "invalid_request",
        _ => "rejected",
    };
    let refused = matches!(
        class,
        "unavailable" | "authentication" | "quota_exhausted" | "rate_limited" | "model_unavailable"
    );
    (class, refused && !accepted(raw, "null"))
}

/// What Python calls true, as upstream reads its vendors' answers.
pub(crate) fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(yes) => *yes,
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(fields) => !fields.is_empty(),
        Value::Number(n) => n.as_f64() != Some(0.0),
    }
}

/// Whether an answer can be read as a plain refusal, which alone proves that nothing was taken on: it holds what
/// describes an error and nothing else. Output, a job under way, a success or a field unknown here is no proof,
/// whatever the status says. The counts it reports are judged apart (`accepted`).
pub(crate) fn plain_refusal(answer: &Value) -> bool {
    /// How a job that was taken on is said to stand.
    const TAKEN: [&str; 14] = [
        "success",
        "succeeded",
        "complete",
        "completed",
        "done",
        "ok",
        "accepted",
        "created",
        "submitted",
        "queued",
        "pending",
        "running",
        "processing",
        "in_progress",
    ];
    fn taken(status: &Value) -> bool {
        status
            .as_str()
            .is_some_and(|said| TAKEN.contains(&said.to_lowercase().as_str()))
    }
    fn describes(key: &str, value: &Value) -> bool {
        const TEXT: [&str; 14] = [
            "code",
            "type",
            "param",
            "target",
            "reason",
            "message",
            "msg",
            "model",
            "created",
            "timestamp",
            "request_id",
            "requestId",
            "user_id",
            "statusCode",
        ];
        TEXT.contains(&key) && !value.is_object() && !value.is_array()
            || matches!(key, "detail" | "details" | "metadata" | "innererror") && !holds(value)
    }
    /// Whether what stands beside an error's words holds output, a success or a job under way, however deep.
    fn holds(value: &Value) -> bool {
        const OUTPUT: [&str; 6] = [
            "images",
            "output",
            "choices",
            "candidates",
            "content",
            "b64_json",
        ];
        match value {
            Value::Array(items) => items.iter().any(holds),
            Value::Object(fields) => fields.iter().any(|(key, value)| match key.as_str() {
                "status" | "state" => taken(value) || holds(value),
                key if TAKEN.contains(&key) => *value == true || holds(value),
                key => OUTPUT.contains(&key) && truthy(value) || holds(value),
            }),
            _ => false,
        }
    }
    fn explains(error: &Value) -> bool {
        match error {
            Value::Array(errors) => errors.iter().all(explains),
            Value::Object(fields) => fields.iter().all(|(key, value)| {
                // An error may name a page about itself.
                !truthy(value)
                    || describes(key, value)
                    || matches!(key.as_str(), "status" | "url")
                        && !value.is_object()
                        && !value.is_array()
                        && !taken(value)
            }),
            _ => true,
        }
    }
    answer.as_object().is_some_and(|fields| {
        fields.iter().all(|(key, value)| match key.as_str() {
            _ if !truthy(value) => true,
            "usage" | "usageMetadata" => true,
            "error" | "errors" => explains(value),
            "status" | "object" => {
                value.is_number()
                    || value.as_str().is_some_and(|said| {
                        matches!(said.to_lowercase().as_str(), "error" | "failed")
                    })
            }
            // Some put the refusal where the output would be.
            "data" | "images" => value
                .as_array()
                .is_some_and(|items| items.iter().all(plain_refusal)),
            _ => describes(key, value),
        })
    })
}

/// Whether a usage object reports any count. One whose counts are all null, as embedding
/// answers once stored, reports none; a reported zero counts.
fn reports(usage: &Value) -> bool {
    usage
        .as_object()
        .is_some_and(|counts| counts.values().any(|v| v.as_i64().is_some_and(|n| n >= 0)))
}

fn usage_source(state: &str, refusal: Option<&str>, usage: Option<&str>) -> &'static str {
    if matches!(
        refusal,
        Some("connect_failed" | "not_sent" | "credential_missing")
    ) {
        "not_sent"
    } else if matches!(state, "dispatched" | "unknown") {
        "unknown"
    } else if usage
        .and_then(|raw| valid_json(raw).ok())
        .is_some_and(|usage| reports(&usage))
    {
        "reported"
    } else {
        "missing"
    }
}

/// The purpose a Main-chain request serves, for its per-task fallback fact.
pub(crate) fn main_task(cfg: &crate::runtime::main::Config) -> String {
    cfg.profile_task
        .clone()
        .unwrap_or_else(|| "chat_agent".into())
}

/// The chain a Main-chain request reserved now belongs to: its execution's own until one of
/// the execution's compactions publishes, then that compaction's request.
pub(crate) async fn main_chain(conn: &mut SqliteConnection, exec: &str) -> Result<String> {
    let published: Option<String> = sqlx::query_scalar(
        "SELECT id FROM model_requests WHERE id IN (
            SELECT logical FROM exec_compacts WHERE execution=?1 AND state='published'
            UNION ALL SELECT logical FROM compact_jobs WHERE execution=?1 AND state='published')
         ORDER BY rowid DESC LIMIT 1",
    )
    .bind(exec)
    .fetch_optional(conn)
    .await?;
    Ok(published.unwrap_or_else(|| format!("main:{exec}")))
}

async fn not_sent(conn: &mut SqliteConnection, attempt: &str, refusal: &str) -> Result<Value> {
    if !matches!(
        refusal,
        "connect_failed" | "not_sent" | "credential_missing"
    ) {
        return Err("unknown pre-send refusal".into());
    }
    let recorded = sqlx::query(
        "UPDATE model_attempts SET state='rejected',refusal=?,not_accepted=1,received_at=CURRENT_TIMESTAMP
         WHERE id=? AND state='dispatched' AND NOT ever_unknown",
    )
    .bind(refusal)
    .bind(attempt)
    .execute(&mut *conn)
    .await?;
    if recorded.rows_affected() != 1 {
        let same: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM model_attempts WHERE id=? AND state='rejected' AND refusal=? AND not_accepted)",
        )
        .bind(attempt)
        .bind(refusal)
        .fetch_one(&mut *conn)
        .await?;
        if !same {
            return Err("attempt cannot accept a pre-send refusal".into());
        }
    }
    // Nothing reached the provider, so nothing can have been billed.
    sqlx::query("INSERT OR IGNORE INTO model_usage_unbilled(attempt) VALUES(?)")
        .bind(attempt)
        .execute(conn)
        .await?;
    Ok(json!({"attempt":attempt,"state":"rejected","refusal":refusal,"not_accepted":true}))
}

fn valid_json(raw: &str) -> Result<Value> {
    Ok(serde_json::from_str(raw)?)
}

async fn reject(
    conn: &mut SqliteConnection,
    attempt: &str,
    status: i64,
    proof: bool,
    raw: &str,
    usage: &str,
) -> Result<Value> {
    if !(400..600).contains(&status) {
        return Err("expected an HTTP error response".into());
    }
    if let Some(receipt) =
        crate::privacy::source::late_attempt(conn, attempt, status, usage).await?
    {
        return Ok(receipt);
    }
    let body_valid = valid_json(raw).is_ok();
    let usage_value = valid_json(usage).unwrap_or(Value::Null);
    let old = sqlx::query(
        "SELECT state,status_code,response,usage_json,retry_proof,ever_unknown,refusal,not_accepted FROM model_attempts WHERE id=?",
    )
    .bind(attempt)
    .fetch_one(&mut *conn)
    .await?;
    // Proven unbilled is accounting evidence; it does not by itself grant a retry. Both the raw
    // receipt and the normalized usage are evidence: output, reasoning, a total or a cost in
    // either one is work the provider may bill (CORE-055 keeps input alone).
    let unbilled = body_valid
        && proof
        && status == 429
        && !old.try_get::<bool, _>("ever_unknown")?
        && !beyond_input(raw)
        && ["billed_microusd", "output", "reasoning", "total"]
            .iter()
            .all(|f| {
                usage_value
                    .get(*f)
                    .is_none_or(|v| v.is_null() || v.as_i64() == Some(0))
            });
    let state: String = old.try_get("state")?;
    let (class, refused) = refusal(status, raw);
    let worked = accepted(raw, usage);
    // A quota refusal proves no charge, yet retrying it cannot succeed (oracle: QuotaExhausted).
    // The same-profile retry keeps its rule from before the chain (CORE-055): explicit proof and
    // no billed count. Any reported count still keeps the request off another profile.
    let retry = unbilled && class != "quota_exhausted";
    let not_accepted = refused && !worked && !old.try_get::<bool, _>("ever_unknown")?;
    if state == "rejected" {
        // A replay is the same receipt when it carries the original status, body and usage. It
        // answers as that receipt does now: a quota refusal stored before 0068 with retry
        // authority still earns no retry. Proof that arrives later is accounting evidence only.
        if old.try_get::<Option<i64>, _>("status_code")? != Some(status)
            || old.try_get::<Option<&str>, _>("response")? != Some(raw)
            || old.try_get::<Option<&str>, _>("usage_json")? != Some(usage)
        {
            return Err("original rejection conflicts".into());
        }
        if unbilled {
            sqlx::query("INSERT OR IGNORE INTO model_usage_unbilled(attempt) VALUES(?)")
                .bind(attempt)
                .execute(&mut *conn)
                .await?;
        }
        let class = old
            .try_get::<Option<String>, _>("refusal")?
            .unwrap_or_else(|| class.into());
        let retry = old.try_get::<bool, _>("retry_proof")? && class != "quota_exhausted";
        return Ok(
            json!({"attempt":attempt,"state":"rejected","retry_proof":retry,"refusal":class,"not_accepted":old.try_get::<bool,_>("not_accepted")?}),
        );
    } else {
        if !matches!(state.as_str(), "dispatched" | "unknown") {
            return Err("attempt cannot accept this rejection".into());
        }
        sqlx::query("UPDATE model_attempts SET state='rejected',status_code=?,response=?,usage_json=?,retry_proof=?,refusal=?,not_accepted=?,received_at=CURRENT_TIMESTAMP WHERE id=?")
            .bind(status).bind(raw).bind(usage).bind(retry).bind(class).bind(not_accepted).bind(attempt).execute(&mut *conn).await?;
        if unbilled {
            sqlx::query("INSERT OR IGNORE INTO model_usage_unbilled(attempt) VALUES(?)")
                .bind(attempt)
                .execute(conn)
                .await?;
        }
    }
    Ok(
        json!({"attempt":attempt,"state":"rejected","retry_proof":retry,"refusal":class,"not_accepted":not_accepted}),
    )
}

/// Records a refusal its own vendor's codes were read for, as a picture's is: a 200 answer may
/// carry one. The class decides whether another profile may follow, and any positive count in
/// the answer still forbids it.
pub(crate) async fn judged(
    conn: &mut SqliteConnection,
    attempt: &str,
    status: i64,
    refusal: &str,
    not_accepted: bool,
    raw: &str,
    usage: &str,
) -> Result<Value> {
    if let Some(receipt) =
        crate::privacy::source::late_attempt(conn, attempt, status, usage).await?
    {
        return Ok(receipt);
    }
    let not_accepted = not_accepted && !accepted(raw, usage);
    let recorded = sqlx::query(
        "UPDATE model_attempts SET state='rejected',status_code=?,response=?,usage_json=?,refusal=?,
         not_accepted=(? AND NOT ever_unknown),received_at=CURRENT_TIMESTAMP WHERE id=? AND state='dispatched'",
    )
    .bind(status)
    .bind(raw)
    .bind(usage)
    .bind(refusal)
    .bind(not_accepted)
    .bind(attempt)
    .execute(conn)
    .await?;
    if recorded.rows_affected() != 1 {
        return Err("attempt cannot accept this rejection".into());
    }
    Ok(json!({"attempt":attempt,"state":"rejected","refusal":refusal,"not_accepted":not_accepted}))
}

async fn response(
    conn: &mut SqliteConnection,
    attempt: &str,
    raw: &str,
    usage: &str,
    intent_text: &str,
) -> Result<Value> {
    if let Some(receipt) = crate::privacy::source::late_attempt(conn, attempt, 200, usage).await? {
        return Ok(receipt);
    }
    let body_valid = valid_json(raw).is_ok();
    let row=sqlx::query("SELECT t.logical,t.state,t.response,t.usage_json,t.intents_json,a.execution,coalesce(e.original_actor,e.origin) AS original_actor,e.cancelled
        FROM model_attempts t JOIN model_requests r ON r.id=t.logical JOIN activations a ON a.id=r.activation
        JOIN executions e ON e.id=a.execution WHERE t.id=?").bind(attempt).fetch_one(&mut *conn).await?;
    let state: String = row.try_get("state")?;
    if !matches!(state.as_str(), "dispatched" | "unknown") {
        if state != "rejected"
            && row.try_get::<Option<String>, _>("response")?.as_deref() == Some(raw)
            && row.try_get::<Option<String>, _>("usage_json")?.as_deref() == Some(usage)
            && row.try_get::<Option<String>, _>("intents_json")?.as_deref() == Some(intent_text)
        {
            return Ok(json!({"attempt":attempt,"state":state}));
        }
        return Err("physical response conflicts with retained original".into());
    }
    let tools = serde_json::from_str::<Vec<Tool>>(intent_text);
    let mut seen = HashSet::new();
    let valid = tools.as_ref().is_ok_and(|items| {
        items.iter().all(|t| {
            !t.call_id.is_empty()
                && seen.insert(t.call_id.clone())
                && !t.target.is_empty()
                && t.target.trim() == t.target
                && (t.rejected.is_none() || matches!(t.action, effects::Operation::External))
        })
    });
    let exec: String = row.try_get("execution")?;
    let actor: String = row.try_get("original_actor")?;
    let logical: String = row.try_get("logical")?;
    let permitted = effects::authorize(conn, &exec, &actor, true).await.is_ok();
    let next = if body_valid && valid && permitted {
        "response"
    } else {
        "response_held"
    };
    if next == "response" {
        for (index, tool) in tools?.into_iter().enumerate() {
            let id = new_id(conn).await?;
            effects::apply(
                conn,
                &effects::Action::Intent {
                    execution: exec.clone(),
                    id: id.clone(),
                    actor: actor.clone(),
                    action: tool.action,
                    target: tool.target,
                    payload: tool.payload.to_string(),
                    parent: None,
                    ordinal: None,
                },
            )
            .await?;
            if let Some(error) = tool.rejected {
                let refusal =
                    super::tool_rejection::stored(&error, tool.message.unwrap_or_default());
                sqlx::query("UPDATE operations SET state='failed',result=? WHERE namespace=? AND operation_id=? AND state='intent'")
                    .bind(refusal.to_string())
                    .bind(&exec).bind(&id).execute(&mut *conn).await?;
            }
            sqlx::query("INSERT INTO model_tool_intents(logical,ordinal,call_id,execution,operation_id) VALUES(?,?,?,?,?)")
                .bind(&logical).bind(index as i64).bind(tool.call_id).bind(&exec).bind(id).execute(&mut *conn).await?;
        }
    }
    sqlx::query("UPDATE model_attempts SET state=?,status_code=200,response=?,usage_json=?,intents_json=?,received_at=CURRENT_TIMESTAMP,
        diagnostic=? WHERE id=?").bind(next).bind(raw).bind(usage).bind(intent_text).bind(if !body_valid{Some("invalid_response")}else if !valid{Some("invalid_tool_batch")}else if !permitted{Some("authority_unavailable")}else{None})
        .bind(attempt).execute(conn).await?;
    Ok(json!({"attempt":attempt,"state":next}))
}

async fn inspect(conn: &mut SqliteConnection, logical: &str) -> Result<Value> {
    let row=sqlx::query("SELECT r.activation,r.root,r.original_work_id,r.request_kind,r.request_chain,r.skipped_hops,r.ask_json IS NOT NULL AS chained,a.execution,a.profile_contract,e.source,coalesce(e.original_actor,e.origin) AS original_actor,e.work_id,
        t.id AS attempt,t.state,t.response FROM model_requests r JOIN activations a ON a.id=r.activation JOIN executions e ON e.id=a.execution
        LEFT JOIN model_attempts t ON t.logical=r.id WHERE r.id=? ORDER BY t.ordinal DESC LIMIT 1")
        .bind(logical).fetch_one(&mut *conn).await?;
    effects::authorize(
        conn,
        row.try_get("execution")?,
        row.try_get("original_actor")?,
        false,
    )
    .await?;
    let tools=sqlx::query("SELECT i.ordinal,i.call_id,i.operation_id,i.paired_receipt IS NOT NULL AS paired,o.state
        FROM model_tool_intents i JOIN operations o ON o.namespace=i.execution AND o.operation_id=i.operation_id
        WHERE i.logical=? ORDER BY i.ordinal").bind(logical).fetch_all(&mut *conn).await?;
    let mut intents = Vec::new();
    for tool in tools {
        intents.push(json!({"ordinal":tool.try_get::<i64,_>("ordinal")?,"call_id":tool.try_get::<String,_>("call_id")?,
        "operation":tool.try_get::<String,_>("operation_id")?,"state":tool.try_get::<String,_>("state")?,"paired":tool.try_get::<bool,_>("paired")?}));
    }
    let raw: Option<String> = row.try_get("response")?;
    let attempts=sqlx::query("SELECT id,ordinal,state,status_code,usage_json,hop,profile_id,revision,refusal,not_accepted,diagnostic FROM model_attempts WHERE logical=? ORDER BY ordinal")
        .bind(logical).fetch_all(&mut *conn).await?;
    let mut physical = attempts.iter().map(physical).collect::<Result<Vec<_>>>()?;
    for (shown, attempt) in physical.iter_mut().zip(&attempts) {
        shown["diagnostic"] = json!(attempt.try_get::<Option<String>, _>("diagnostic")?);
    }
    let skipped: Option<String> = row.try_get("skipped_hops")?;
    let skipped = skipped
        .map(|hops| serde_json::from_str::<Vec<super::chain::Skipped>>(&hops))
        .transpose()?
        .unwrap_or_default();
    let (hops, error) = walked(&physical, skipped);
    let chained = row.try_get::<bool, _>("chained")? || hops.len() > 1;
    Ok(
        json!({"logical":logical,"activation":row.try_get::<String,_>("activation")?,"root":row.try_get::<String,_>("root")?,
      "request_kind":row.try_get::<Option<String>,_>("request_kind")?,"request_chain":row.try_get::<Option<String>,_>("request_chain")?,"physical_attempts":physical,
      "route_hops":chained.then_some(hops),"error":error,
      "incomplete":raw.as_deref().and_then(super::answered::incomplete),
      "searches":raw.as_deref().map(super::answered::searches),
      "execution":row.try_get::<String,_>("execution")?,"source":row.try_get::<Option<i64>,_>("source")?,"actor":row.try_get::<String,_>("original_actor")?,
      "original_work":row.try_get::<Option<String>,_>("original_work_id")?,"work":row.try_get::<Option<String>,_>("work_id")?,
      "profile_contract":row.try_get::<String,_>("profile_contract")?,"attempt":row.try_get::<Option<String>,_>("attempt")?,
      "state":row.try_get::<Option<String>,_>("state")?.unwrap_or_else(||"reserved".into()),
      "response_raw":raw,"tools":intents,"response":raw.as_deref().and_then(|v|valid_json(v).ok())}),
    )
}

pub(crate) async fn tool_receipt(
    conn: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    id: &str,
) -> Result<Value> {
    effects::authorize(conn, exec, actor, false).await?;
    let row = sqlx::query(
        "SELECT action,target,state FROM operations WHERE namespace=? AND operation_id=?",
    )
    .bind(exec)
    .bind(id)
    .fetch_one(&mut *conn)
    .await?;
    let receipt = if row.try_get::<String, _>("action")? == "external"
        && row.try_get::<String, _>("target")? == "read_chat"
        && row.try_get::<String, _>("state")? != "failed"
    {
        crate::history::query::original::material(conn, exec, actor, id).await?
    } else if row.try_get::<String, _>("action")? == "external" {
        let r = effects::receipt(conn, exec, id).await?;
        if !matches!(
            r["state"].as_str(),
            Some("confirmed" | "failed" | "unknown")
        ) {
            return Err("original external receipt pending".into());
        }
        r
    } else {
        let receipt = effects::apply(
            conn,
            &effects::Action::Local {
                execution: exec.to_owned(),
                actor: actor.to_owned(),
                id: id.to_owned(),
            },
        )
        .await?;
        if receipt["result"]["revision"].is_i64() {
            // A read can feed an earlier operator write to the model. That
            // write's source may have no Main input or dependency row.
            sqlx::query(
                "INSERT OR IGNORE INTO main_dependencies(execution,event)
                 SELECT o.namespace,o.value_source FROM operations o
                 WHERE o.namespace=? AND o.operation_id=? AND o.value_source IS NOT NULL
                   AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=o.value_source)",
            )
            .bind(exec)
            .bind(id)
            .execute(&mut *conn)
            .await?;
        }
        receipt
    };
    Ok(receipt)
}

async fn pair(conn: &mut SqliteConnection, logical: &str, ordinal: i64) -> Result<Value> {
    let row=sqlx::query("SELECT i.execution,i.operation_id,i.call_id,i.paired_receipt,coalesce(e.original_actor,e.origin) AS original_actor,o.action,o.target,o.state
        FROM model_tool_intents i JOIN executions e ON e.id=i.execution JOIN operations o ON o.namespace=i.execution AND o.operation_id=i.operation_id
        WHERE i.logical=? AND i.ordinal=?").bind(logical).bind(ordinal).fetch_one(&mut *conn).await?;
    let exec: String = row.try_get("execution")?;
    let actor: String = row.try_get("original_actor")?;
    let id: String = row.try_get("operation_id")?;
    effects::authorize(conn, &exec, &actor, false).await?;
    let result = if let Some(raw) = row.try_get::<Option<String>, _>("paired_receipt")? {
        valid_json(&raw)?
    } else {
        // Pairing an already settled self-cancellation records its receipt. It grants no right
        // to dispatch the subsequent intent. All other pairings retain the dispatch fence.
        let cancelled_here:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM work_runs r JOIN work_nodes w ON w.id=r.work JOIN operations o ON o.namespace=r.execution WHERE r.execution=? AND o.operation_id=? AND o.state='confirmed' AND o.target='manage_task' AND json_extract(o.payload,'$.action') IN ('cancel','fail') AND w.status IN ('cancelled','failed'))").bind(&exec).bind(&id).fetch_one(&mut *conn).await?;
        if !cancelled_here {
            effects::authorize(conn, &exec, &actor, true).await?;
        }
        let earlier:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM model_tool_intents WHERE logical=? AND ordinal<? AND paired_receipt IS NULL)")
            .bind(logical).bind(ordinal).fetch_one(&mut *conn).await?;
        if earlier {
            return Err("earlier tool result has not been paired".into());
        }
        // The model reads business data or the one failure shape, never the core receipt.
        let action: &str = row.try_get("action")?;
        let tool: &str = if action == "external" {
            row.try_get("target")?
        } else {
            action
        };
        let receipt = crate::tools::contract::model_payload(
            row.try_get("target")?,
            &tool_receipt(conn, &exec, &actor, &id).await?,
        );
        let receipt = match crate::social::model_receipt::view(conn, &exec, &id).await? {
            Some(view) => view,
            None => receipt,
        };
        let policy: Option<(i64, i64)> = sqlx::query_as(
            "SELECT page_budget,storage_quota FROM execution_tool_views WHERE execution=?",
        )
        .bind(&exec)
        .fetch_optional(&mut *conn)
        .await?;
        let receipt = match policy {
            Some((page, quota)) => {
                let call = crate::tools::results::Call {
                    exec: &exec,
                    op: &id,
                    tool,
                    page: usize::try_from(page)?,
                    quota,
                };
                crate::tools::results::present(conn, call, receipt).await?
            }
            None => receipt,
        };
        sqlx::query("UPDATE model_tool_intents SET paired_receipt=? WHERE logical=? AND ordinal=?")
            .bind(receipt.to_string())
            .bind(logical)
            .bind(ordinal)
            .execute(&mut *conn)
            .await?;
        sqlx::query("UPDATE model_attempts SET state='paired' WHERE logical=? AND state='response'
            AND NOT EXISTS(SELECT 1 FROM model_tool_intents WHERE logical=? AND paired_receipt IS NULL)")
            .bind(logical).bind(logical).execute(conn).await?;
        receipt
    };
    Ok(json!({"call_id":row.try_get::<String,_>("call_id")?,"ordinal":ordinal,"receipt":result}))
}

/// One physical attempt as inspection and usage report it; usage text stays with the caller.
fn physical(row: &sqlx::sqlite::SqliteRow) -> Result<Value> {
    let state: String = row.try_get("state")?;
    let refusal: Option<String> = row.try_get("refusal")?;
    let source = usage_source(&state, refusal.as_deref(), row.try_get("usage_json")?);
    Ok(
        json!({"attempt":row.try_get::<String,_>("id")?,"ordinal":row.try_get::<i64,_>("ordinal")?,"hop":row.try_get::<i64,_>("hop")?,
        "profile_id":row.try_get::<Option<String>,_>("profile_id")?,"revision":row.try_get::<Option<String>,_>("revision")?,"state":state,
        "status_code":row.try_get::<Option<i64>,_>("status_code")?,"refusal":refusal,"not_accepted":row.try_get::<bool,_>("not_accepted")?,
        "usage_source":source}),
    )
}

/// The hops one request took, in the chain's order, and the failure it ended with: that of the last
/// hop that really sent something, if any did (oracle executor: `route_hops`, `fallback_hops`).
fn walked(attempts: &[Value], skipped: Vec<super::chain::Skipped>) -> (Vec<Value>, Value) {
    let mut hops: Vec<Value> = Vec::new();
    let mut error = Value::Null;
    let mut dispatched = false;
    for attempt in attempts {
        let sent = !matches!(
            attempt["refusal"].as_str(),
            Some("not_sent" | "credential_missing")
        );
        let outcome = match attempt["state"].as_str() {
            Some("response" | "paired") => "success",
            Some("dispatched") => "pending",
            Some("rejected") if attempt["not_accepted"] == true => "failed_not_accepted",
            _ => "failed",
        };
        let failed = outcome.starts_with("failed");
        let category = match &attempt["refusal"] {
            Value::Null => &attempt["diagnostic"],
            refusal => refusal,
        };
        if !failed {
            error = Value::Null;
        } else if sent || !dispatched {
            error = json!({"profile_id":attempt["profile_id"],"category":category,"status_code":attempt["status_code"]});
        }
        dispatched |= sent;
        let physical = i64::from(sent);
        let mut shown = json!({"hop":attempt["hop"],"profile_id":attempt["profile_id"],
            "outcome":outcome,"physical":physical});
        if failed {
            shown["category"] = category.clone();
        }
        // A profile's own resends are one hop.
        if let Some(last) = hops.last_mut().filter(|last| last["hop"] == attempt["hop"]) {
            shown["physical"] = json!(physical + last["physical"].as_i64().unwrap_or(0));
            *last = shown;
        } else {
            hops.push(shown);
        }
    }
    hops.extend(
        skipped
            .into_iter()
            .map(|hop| json!({"hop":hop.hop,"profile_id":hop.profile_id,"outcome":hop.outcome})),
    );
    hops.sort_by_key(|hop| hop["hop"].as_i64());
    (hops, error)
}

async fn usage(conn: &mut SqliteConnection, root: &str) -> Result<Value> {
    let budget=sqlx::query("SELECT reserved_requests,reserved_units,max_requests,max_units FROM root_budgets WHERE root=?").bind(root)
        .fetch_one(&mut *conn).await?;
    let tools: Option<(i64, Option<i64>)> =
        sqlx::query_as("SELECT used_calls,max_calls FROM root_tool_budgets WHERE root=?")
            .bind(root)
            .fetch_optional(&mut *conn)
            .await?;
    let attempts=sqlx::query("SELECT t.id,t.logical,t.ordinal,t.state,t.usage_json,t.status_code,t.hop,t.profile_id,t.revision,t.refusal,t.not_accepted,t.model,r.route_task
        FROM model_attempts t JOIN model_requests r ON r.id=t.logical WHERE r.root=? ORDER BY t.logical,t.ordinal").bind(root).fetch_all(conn).await?;
    let mut receipts = Vec::new();
    for row in &attempts {
        let raw: Option<String> = row.try_get("usage_json")?;
        let mut receipt = physical(row)?;
        receipt["logical"] = json!(row.try_get::<String, _>("logical")?);
        receipt["usage_raw"] = json!(raw);
        receipt["usage"] = json!(raw.as_deref().and_then(|v| valid_json(v).ok()));
        if row.try_get::<Option<&str>, _>("route_task")? == Some("image_generation") {
            // A picture is priced only by its vendor's own receipt; without one it is unpriced,
            // not free, and it counts under the model that was asked to draw it.
            receipt["model"] = json!(row.try_get::<Option<String>, _>("model")?);
            receipt["price"] = json!(if receipt["usage_source"] == "not_sent" {
                "not_sent"
            } else if receipt["usage"]["billed_microusd"].is_i64() {
                "reported"
            } else {
                "unpriced"
            });
        }
        receipts.push(receipt);
    }
    let mut fields = serde_json::Map::new();
    for field in [
        "input",
        "cache",
        "output",
        "reasoning",
        "total",
        "billed_microusd",
    ] {
        let mut sum = 0i64;
        let mut reported = 0;
        for receipt in &receipts {
            if let Some(v) = receipt["usage"][field].as_i64().filter(|v| *v >= 0) {
                sum = sum.checked_add(v).ok_or("usage overflow")?;
                reported += 1;
            }
        }
        fields.insert(field.into(),json!({"known_subtotal":(reported>0).then_some(sum),"reported":reported,"attempts":attempts.len(),
            "total":(reported>0 && reported==attempts.len()).then_some(sum)}));
    }
    let micros = fields["billed_microusd"]["total"].as_i64();
    Ok(
        json!({"root":root,"reserved_requests":budget.try_get::<i64,_>("reserved_requests")?,"reserved_units":budget.try_get::<i64,_>("reserved_units")?,
      "business_tool_calls":tools.as_ref().map(|t|t.0),"business_tool_limit":tools.and_then(|t|t.1),
      "max_requests":budget.try_get::<i64,_>("max_requests")?,"max_units":budget.try_get::<i64,_>("max_units")?,
      "attempts":receipts.len(),"usage_attempts":receipts.iter().filter(|r|reports(&r["usage"])).count(),
      "cost_usd":micros.map(|n|format!("{}.{:06}",n/1_000_000,n%1_000_000)),"fields":fields,"physical_receipts":receipts}),
    )
}

pub async fn apply(conn: &mut SqliteConnection, action: &Action) -> Result<Value> {
    match action {
        Action::Root {
            execution,
            slots,
            units,
        } => execution::root(conn, execution, *slots, *units, None).await,
        Action::Child { execution, parent } => execution::child(conn, execution, parent).await,
        Action::Activate {
            execution,
            id,
            profile,
        } => execution::activate(conn, execution, id, profile).await,
        Action::AttachWork { execution, work } => execution::attach(conn, execution, work).await,
        Action::Cancel { execution } => {
            sqlx::query_scalar::<_, String>(
                "UPDATE executions SET cancelled=1,state=CASE WHEN state IN ('running','pending') THEN 'held' ELSE state END WHERE id=? RETURNING id",
            )
            .bind(execution)
            .fetch_one(conn)
            .await?;
            Ok(json!({"execution":execution,"cancelled":true}))
        }
        Action::Reserve(reservation) => reserve(conn, reservation).await,
        Action::Dispatch {
            logical,
            attempt,
            next,
        } => dispatch(conn, logical, attempt, next.as_ref()).await,
        Action::Unknown {
            attempt,
            diagnostic,
        } => {
            // What an erasure wrote there stays.
            sqlx::query_scalar::<_,String>("UPDATE model_attempts SET state='unknown',ever_unknown=1,diagnostic=coalesce(diagnostic,?) WHERE id=? AND state IN ('dispatched','unknown') RETURNING id")
                .bind(diagnostic).bind(attempt).fetch_one(conn).await?;
            Ok(json!({"attempt":attempt,"state":"unknown"}))
        }
        Action::Skip { logical, hops } => {
            sqlx::query(
                "UPDATE model_requests SET skipped_hops=(SELECT json_group_array(json(value)) FROM (
                    SELECT value FROM json_each(coalesce(skipped_hops,'[]')) UNION SELECT value FROM json_each(?1))) WHERE id=?2",
            )
            .bind(hops)
            .bind(logical)
            .execute(conn)
            .await?;
            Ok(json!({"logical":logical}))
        }
        Action::NotSent {
            attempt,
            refusal,
            diagnostic,
        } => {
            let receipt = not_sent(conn, attempt, refusal).await?;
            if diagnostic.is_some() {
                sqlx::query("UPDATE model_attempts SET diagnostic=coalesce(diagnostic,?) WHERE id=? AND state='rejected'")
                    .bind(diagnostic)
                    .bind(attempt)
                    .execute(conn)
                    .await?;
            }
            Ok(receipt)
        }
        Action::Hold {
            attempt,
            body,
            usage,
            partial_bytes,
            diagnostic,
            unknown,
            status,
        } => {
            if let Some(r) =
                crate::privacy::source::late_attempt(conn, attempt, *status, usage).await?
            {
                return Ok(r);
            }
            let state = if *unknown { "unknown" } else { "response_held" };
            let saved=sqlx::query("UPDATE model_attempts SET state=?,ever_unknown=ever_unknown OR ?,status_code=?,response=?,usage_json=?,diagnostic=?,partial_bytes=?,received_at=CURRENT_TIMESTAMP
              WHERE id=? AND state IN ('dispatched','unknown')").bind(state).bind(unknown).bind(status).bind(body).bind(usage).bind(diagnostic).bind(partial_bytes).bind(attempt).execute(conn).await?;
            if saved.rows_affected() != 1 {
                return Err("attempt already terminal".into());
            }
            Ok(json!({"attempt":attempt,"state":state}))
        }
        Action::Rejected {
            attempt,
            status,
            unbilled_before_model,
            body,
            usage,
            retry_after,
        } => {
            let receipt =
                reject(conn, attempt, *status, *unbilled_before_model, body, usage).await?;
            if retry_after.is_some() {
                sqlx::query(
                    "UPDATE model_attempts SET retry_after=? WHERE id=? AND state='rejected'",
                )
                .bind(retry_after)
                .bind(attempt)
                .execute(conn)
                .await?;
            }
            Ok(receipt)
        }
        Action::Response {
            attempt,
            body,
            usage,
            intents,
        } => response(conn, attempt, body, usage, intents).await,
        Action::Pair { logical, ordinal } => pair(conn, logical, *ordinal).await,
        Action::Usage { .. } | Action::Inspect { .. } => Err("use snapshot reader".into()),
    }
}

#[cfg(test)]
mod tests {
    use super::{plain_refusal, refusal, usage_source};

    #[test]
    fn an_error_whose_own_status_says_the_job_is_under_way_is_no_refusal() {
        for (status, plain) in [
            (r#""processing""#, false),
            (r#""Queued""#, false),
            (r#""RESOURCE_EXHAUSTED""#, true),
            ("503", true),
        ] {
            let raw = format!(r#"{{"error":{{"message":"busy","status":{status}}}}}"#);
            assert_eq!(
                plain_refusal(&serde_json::from_str(&raw).unwrap()),
                plain,
                "{raw}"
            );
        }
    }

    #[test]
    fn what_an_error_tells_beside_its_words_is_no_refusal_once_it_holds_output_or_a_job() {
        for (told, plain) in [
            (
                r#"{"provider_name":"x","raw":"busy","status":"RESOURCE_EXHAUSTED"}"#,
                true,
            ),
            (r#"[{"reason":"quota","images":[]}]"#, true),
            (r#"{"images":[{"b64_json":"YQ=="}]}"#, false),
            (r#"[{"content":"a cat"}]"#, false),
            (r#"{"status":"Processing"}"#, false),
            (r#"{"success":true}"#, false),
            (r#"{"result":{"status":"processing"}}"#, false),
            (r#"{"raw":[{"job":{"state":"queued"}}]}"#, false),
            (r#"{"result":{"output":"a cat"}}"#, false),
            (r#"{"accepted":true}"#, false),
            (r#"{"result":{"status":"failed"}}"#, true),
        ] {
            for key in ["metadata", "details", "innererror"] {
                let raw = format!(r#"{{"error":{{"message":"m","{key}":{told}}}}}"#);
                let answer = serde_json::from_str(&raw).unwrap();
                assert_eq!(plain_refusal(&answer), plain, "{raw}");
            }
        }
    }

    #[test]
    fn refusals_follow_status_and_structured_identifiers_only() {
        for (status, body, class, refused) in [
            (
                429,
                r#"{"error":{"type":"insufficient_quota"}}"#,
                "quota_exhausted",
                true,
            ),
            (
                429,
                r#"{"error":{"code":"insufficient_quota"}}"#,
                "quota_exhausted",
                true,
            ),
            (
                429,
                r#"{"error":{"message":"insufficient_quota"}}"#,
                "rate_limited",
                true,
            ),
            (429, "not json", "rate_limited", true),
            (503, "{}", "unavailable", true),
            (
                503,
                r#"{"usage":{"prompt_tokens":5}}"#,
                "unavailable",
                false,
            ),
            (
                503,
                r#"{"usageMetadata":{"promptTokenCount":5}}"#,
                "unavailable",
                false,
            ),
            (503, r#"{"usage":{"prompt_tokens":0}}"#, "unavailable", true),
            (
                503,
                r#"{"usage":{"server_tool_use":{"web_search_requests":1}}}"#,
                "unavailable",
                false,
            ),
            (
                503,
                r#"{"usage":{"prompt_tokens_details":{"cached_tokens":4}}}"#,
                "unavailable",
                false,
            ),
            (
                503,
                r#"{"usage":{},"usageMetadata":{"promptTokenCount":3}}"#,
                "unavailable",
                false,
            ),
            (504, "{}", "gateway_timeout", false),
            (401, "{}", "authentication", true),
            (403, "{}", "authentication", true),
            (400, "{}", "invalid_request", false),
            (402, "{}", "rejected", false),
            (404, "{}", "rejected", false),
            (
                404,
                r#"{"error":{"code":"model_not_found"}}"#,
                "model_unavailable",
                true,
            ),
            (
                400,
                r#"{"error":{"code":"1211"}}"#,
                "model_unavailable",
                true,
            ),
            (
                400,
                r#"{"error":{"message":"model_not_found"}}"#,
                "invalid_request",
                false,
            ),
            (
                429,
                r#"{"error":{"type":"subscription_sharing_usage_limit_exceeded"}}"#,
                "quota_exhausted",
                true,
            ),
        ] {
            assert_eq!(refusal(status, body), (class, refused), "{status} {body}");
        }
    }

    #[test]
    fn usage_source_never_turns_unknown_into_zero() {
        assert_eq!(
            usage_source("rejected", Some("connect_failed"), None),
            "not_sent"
        );
        assert_eq!(
            usage_source("unknown", None, Some(r#"{"input":3}"#)),
            "unknown"
        );
        assert_eq!(usage_source("dispatched", None, None), "unknown");
        assert_eq!(
            usage_source("rejected", Some("rate_limited"), Some("null")),
            "missing"
        );
        assert_eq!(
            usage_source("response", None, Some(r#"{"input":0}"#)),
            "reported"
        );
    }
}
