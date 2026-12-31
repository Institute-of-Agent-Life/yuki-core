//! Lower one validated contract-42 call to the typed request its domain backend runs. The
//! operation keeps the model's original arguments; backends receive only these requests.
use super::{
    contract::{Builtin, Method, Refusal, Target},
    copy::{self, Source},
    results, transient,
};
use crate::{
    history::query::{contacts, members, original},
    media::View,
    memory::{
        search_tool,
        tools::{self as memory, Evidence},
    },
    model::{drawing, search},
    work::{self, schedule, wait},
};
use chrono::{DateTime, Duration, FixedOffset};
use serde_json::{Map, Value, json};

pub enum Request {
    /// send reads its own typed message from the stored call.
    Send,
    Recall,
    Status,
    /// A management command of the families this Host runs for the model.
    Manage(String),
    ShortNote(transient::Note),
    Chat(original::Request),
    Contacts(contacts::Contacts),
    Conversations(contacts::Conversations),
    Members(members::Request),
    ReadResult(results::Read),
    SearchMemory(search_tool::Request),
    Memory(memory::Request),
    /// web_search, and read_webpage as a search over one URL.
    Search(search::Query),
    View(View),
    Draw(drawing::Request),
    /// A Manager method and the arguments its RPC takes.
    Sandbox(Method, Value),
    Work(work::Request),
    Schedule(schedule::Request),
}

fn unsupported(what: &str) -> Refusal {
    Refusal::new("not_supported", format!("{what} 在本部署尚不可用，未执行"))
}
fn invalid(detail: impl std::fmt::Display) -> Refusal {
    Refusal::new("tool_input_validation_failed", detail.to_string())
}
fn cursor(value: &Value) -> Result<Option<u64>, Refusal> {
    match value {
        Value::Null => Ok(None),
        Value::String(text) if !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit()) => {
            text.parse().map(Some).map_err(|_| {
                Refusal::new(
                    "invalid_cursor",
                    "cursor 使用上一次结果返回的 next_cursor 原值",
                )
            })
        }
        _ => Err(Refusal::new(
            "invalid_cursor",
            "cursor 使用上一次结果返回的 next_cursor 原值",
        )),
    }
}
fn text(args: &Value, key: &str) -> Option<String> {
    args.get(key).and_then(Value::as_str).map(str::to_owned)
}
/// Copy the present keys, renamed, dropping absent ones.
fn pick(args: &Value, keys: &[(&str, &str)]) -> Map<String, Value> {
    keys.iter()
        .filter_map(|(from, to)| {
            args.get(*from)
                .filter(|v| !v.is_null())
                .map(|v| ((*to).to_owned(), v.clone()))
        })
        .collect()
}
fn evidence(args: &Value) -> Result<Evidence, Refusal> {
    // A string names this turn's N-th tool result (upstream tool_N).
    let tool = match &args["evidence"] {
        Value::String(reference) => Some(
            reference
                .strip_prefix("tool_")
                .and_then(|n| n.parse::<u32>().ok())
                .filter(|n| *n > 0)
                .ok_or_else(|| {
                    Refusal::new(
                        "unsupported_evidence_reference",
                        "evidence 为真实事件 ID，或本轮工具结果 tool_N",
                    )
                })?,
        ),
        _ => None,
    };
    Ok(Evidence {
        event: args["evidence"].as_i64(),
        tool,
        quote: text(args, "quote"),
    })
}
/// A key the caller may omit (keep), set to null (clear), or give.
fn field<T>(
    args: &Value,
    key: &str,
    read: impl FnOnce(&Value) -> Result<T, Refusal>,
) -> Result<schedule::Field<T>, Refusal> {
    Ok(match args.get(key) {
        None => schedule::Field::Keep,
        Some(Value::Null) => schedule::Field::Clear,
        Some(v) => schedule::Field::Set(read(v)?),
    })
}
/// The provider's search day for a zoned boundary: the UTC+8 date, with `until` exclusive.
fn search_day(value: &Value, end: bool) -> Result<Option<String>, Refusal> {
    let Some(raw) = value.as_str() else {
        return Ok(None);
    };
    let moment = DateTime::parse_from_rfc3339(raw).map_err(|_| {
        Refusal::new(
            "time_requires_timezone",
            "since、until 须为带时区的 ISO-8601 时间",
        )
    })?;
    let east8 = FixedOffset::east_opt(8 * 3600).expect("UTC+8");
    let mut local = moment.with_timezone(&east8);
    if end {
        local -= Duration::microseconds(1);
    }
    Ok(Some(local.date_naive().format("%Y-%m-%d").to_string()))
}

/// Whether a read_chat call asks for a listing: a content filter, a page position or an order.
fn narrowed(args: &Value) -> bool {
    let given = |key: &str| args.get(key).is_some_and(|v| !v.is_null());
    ["author", "platform", "scope", "since", "until", "cursor"]
        .into_iter()
        .any(given)
        || args.get("order").is_some()
        || args["query"].as_str().is_some_and(|q| !q.is_empty())
        || args["has"]
            .as_array()
            .is_some_and(|kinds| !kinds.is_empty())
}

pub fn lower(tool: Builtin, args: &Value) -> Result<Request, Refusal> {
    use Builtin::*;
    Ok(match tool {
        // A file by path or from a computer is the delivery's to settle, not lowering's.
        Yuki => match args["command"].as_str().map(str::trim) {
            Some("status") => Request::Status,
            Some("") | None => return Err(invalid("command 不能为空")),
            Some(line) => Request::Manage(line.into()),
        },
        // Whether anything can draw it, and each reference's source, is the drawing's to settle.
        Draw => Request::Draw(drawing::Request {
            prompt: text(args, "prompt").ok_or_else(|| invalid("参数 prompt：必填"))?,
            aspect: text(args, "aspect"),
            format: text(args, "format"),
            references: args["references"]
                .as_array()
                .into_iter()
                .flatten()
                .map(|item| {
                    Ok(drawing::Reference {
                        what: text(item, "what")
                            .ok_or_else(|| invalid("参数 references.what：必填"))?,
                        source: copy::source(item),
                    })
                })
                .collect::<Result<_, Refusal>>()?,
        }),
        Send => Request::Send,
        RecallMessage => Request::Recall,
        SetShortNote => Request::ShortNote(transient::Note {
            slot: args["slot"]
                .as_i64()
                .ok_or_else(|| invalid("参数 slot：必填"))?,
            text: text(args, "text").ok_or_else(|| invalid("参数 text：必填"))?,
        }),
        ReadChat => {
            if args["around"].is_i64() && narrowed(args) {
                return Err(Refusal::new(
                    "around_with_filters",
                    "around 只读该事件及其前后，不接受其他筛选、cursor 或 order",
                ));
            }
            let mut out = pick(
                args,
                &[
                    ("target", "target"),
                    ("query", "keyword"),
                    ("has", "has"),
                    ("order", "order"),
                    ("since", "start_at"),
                    ("until", "end_at"),
                    ("around", "event_id"),
                    ("limit", "limit"),
                ],
            );
            if let Some(context) = args.get("context").filter(|v| !v.is_null()) {
                // Around an anchor, context is that many messages on each side; otherwise each
                // result row brings its own neighbours.
                let (before, after) = if out.contains_key("event_id") {
                    ("before", "after")
                } else {
                    ("context_before", "context_after")
                };
                out.insert(before.into(), context.clone());
                out.insert(after.into(), context.clone());
            }
            match args["author"].as_str() {
                Some("yuki") => {
                    out.insert("author_kind".into(), json!("yuki"));
                }
                Some(person) => {
                    out.insert("person_id".into(), json!(person));
                }
                None => {}
            }
            let source = pick(args, &[("platform", "platform"), ("scope", "scope")]);
            if !source.is_empty() {
                out.insert("source".into(), Value::Object(source));
            }
            if let Some(c) = cursor(&args["cursor"])? {
                out.insert("cursor".into(), json!(c));
            }
            let view = if out.contains_key("event_id") {
                "around"
            } else if [
                "keyword",
                "person_id",
                "author_kind",
                "has",
                "source",
                "start_at",
                "end_at",
            ]
            .iter()
            .any(|k| out.contains_key(*k))
            {
                "search"
            } else {
                "recent"
            };
            out.insert("view".into(), json!(view));
            out.insert("event_kind".into(), json!("message"));
            Request::Chat(original::Request::from_value(Value::Object(out)).map_err(invalid)?)
        }
        FindContacts => {
            let source = text(args, "platform").map(|platform| contacts::Source {
                platform: Some(platform),
                scope: None,
            });
            let display_name = text(args, "name").unwrap_or_default();
            let limit = args["limit"].as_i64().unwrap_or(contacts::PAGE);
            let page = text(args, "cursor");
            let contact = |kind: &str, target_id: Option<String>| {
                Request::Contacts(contacts::Contacts {
                    account: text(args, "account"),
                    kind: kind.into(),
                    target_id,
                    subject_ref: None,
                    display_name: display_name.clone(),
                    source: source.clone(),
                    limit,
                    cursor: page.clone(),
                })
            };
            match Target::parse(&args["target"])? {
                Some(Target::Conversation(id)) => Request::Conversations(contacts::Conversations {
                    target: Some(contacts::Target {
                        conversation_id: Some(id),
                        ..Default::default()
                    }),
                    source: source.clone(),
                    display_name: display_name.clone(),
                    limit,
                    cursor: page.clone(),
                }),
                Some(Target::Binding(id)) => Request::Conversations(contacts::Conversations {
                    target: Some(contacts::Target {
                        binding_id: Some(id),
                        ..Default::default()
                    }),
                    source: source.clone(),
                    display_name: display_name.clone(),
                    limit,
                    cursor: page.clone(),
                }),
                Some(Target::Space(id)) => contact("space", Some(id)),
                Some(Target::Person(id)) => contact("person", Some(id)),
                Some(_) => return Err(invalid("参数 target：不接受该键")),
                None => contact(
                    match args["type"].as_str() {
                        Some("group") => "space",
                        Some("person") => "person",
                        _ => "any",
                    },
                    None,
                ),
            }
        }
        GetMembers => {
            let mut q = members::Request {
                limit: args["limit"].as_i64().unwrap_or(20),
                cursor: text(args, "cursor"),
                ..Default::default()
            };
            match Target::parse(&args["target"])? {
                Some(Target::Space(id)) => q.target_id = Some(id),
                Some(Target::Binding(id)) => q.binding_id = Some(id),
                Some(Target::Conversation(id)) => q.conversation_id = Some(id),
                Some(_) => return Err(invalid("参数 target：只接受群的 ID")),
                None => {}
            }
            Request::Members(q)
        }
        SearchMemory => {
            if let Some(fact) = args.get("fact_id").filter(|v| !v.is_null()) {
                // #692: a fact read is one exact read, so a search argument beside it is refused, not ignored.
                let others = args
                    .as_object()
                    .is_some_and(|o| o.iter().any(|(k, v)| k != "fact_id" && !v.is_null()));
                if others {
                    return Err(Refusal::new(
                        "invalid_arguments",
                        "fact_id 读取单条记忆时不要再给 query、target、limit 或时间范围",
                    ));
                }
                Request::Memory(memory::Request::Read(
                    fact.as_i64()
                        .filter(|n| *n > 0)
                        .ok_or_else(|| invalid("参数 fact_id：须为正整数"))?,
                ))
            } else {
                let target = match Target::parse(&args["target"])? {
                    None => None,
                    Some(Target::Myself) => Some(search_tool::Target::scope("self")),
                    Some(Target::Person(id)) => Some(search_tool::Target {
                        person_id: Some(id),
                        ..search_tool::Target::scope("person")
                    }),
                    Some(Target::Space(id)) => Some(search_tool::Target {
                        space_id: Some(id),
                        ..search_tool::Target::scope("group")
                    }),
                    Some(_) => {
                        return Err(invalid("参数 target：只接受 person_id、space_id 或 self"));
                    }
                };
                Request::SearchMemory(search_tool::Request {
                    // A blank query asks for the listing, as no query does.
                    query: text(args, "query")
                        .map(|q| q.trim().to_owned())
                        .filter(|q| !q.is_empty()),
                    target,
                    limit: args["limit"].as_u64().map(|n| n as usize),
                    purpose: None,
                    start_at: text(args, "since"),
                    end_at: text(args, "until"),
                    temporal_constraint: None,
                })
            }
        }
        SaveMemory => {
            let about = match Target::parse(&args["target"])? {
                Some(Target::Myself) => memory::About::Myself,
                Some(Target::Person(id)) => memory::About::Person(id),
                Some(Target::Space(id)) => memory::About::Space(id),
                _ => return Err(invalid("参数 target：只接受 person_id、space_id 或 self")),
            };
            let group = text(args, "group");
            if group.is_some() && !matches!(about, memory::About::Person(_)) {
                return Err(invalid("参数 group：只能与人物 target 同给"));
            }
            Request::Memory(memory::Request::Save(memory::Save {
                content: text(args, "content").ok_or_else(|| invalid("参数 content：必填"))?,
                about,
                group,
                kind: text(args, "kind").unwrap_or_else(|| "fact".into()),
                importance: args["importance"].as_i64(),
                visibility: text(args, "visibility"),
                user_requested: args["user_requested"] == true,
                evidence: evidence(args)?,
            }))
        }
        EditMemory => {
            let fact = args["fact_id"]
                .as_i64()
                .ok_or_else(|| invalid("参数 fact_id：须为正整数"))?;
            match args["action"].as_str() {
                Some("correct") => Request::Memory(memory::Request::Correct {
                    fact,
                    user_requested: args["user_requested"] == true,
                    content: text(args, "content")
                        .filter(|c| !c.trim().is_empty())
                        .ok_or_else(|| invalid("correct 需要非空 content 作为新内容"))?,
                    evidence: evidence(args)?,
                }),
                Some("invalidate") if args.get("content").is_none() => {
                    Request::Memory(memory::Request::Invalidate { fact })
                }
                Some("invalidate") => return Err(invalid("invalidate 不接受 content")),
                _ => return Err(invalid("action 必须是 correct 或 invalidate")),
            }
        }
        WebSearch => Request::Search(search::Query {
            query: text(args, "query").unwrap_or_default(),
            topic: if args["news"] == true {
                "news"
            } else {
                "general"
            }
            .into(),
            time_range: text(args, "recency"),
            start_date: search_day(&args["since"], false)?,
            end_date: search_day(&args["until"], true)?,
            max_results: search::DEFAULT_COUNT,
            url: None,
        }),
        ReadWebpage => {
            // Only a public page leaves: no credentials, no private or loopback host.
            let Some((url, _)) =
                crate::model::search::public_url(&text(args, "url").unwrap_or_default())
            else {
                return Err(Refusal::new(
                    "invalid_url",
                    "url 须为公开的 http(s) 网址，不含账号密码，不指向内网或本机",
                ));
            };
            Request::Search(search::Query {
                query: text(args, "question")
                    .filter(|q| !q.trim().is_empty())
                    .unwrap_or_else(|| "读取用户指定的网页".into()),
                topic: "general".into(),
                time_range: None,
                start_date: None,
                end_date: None,
                max_results: 1,
                url: Some(url),
            })
        }
        ViewFile => match copy::source(args)? {
            // A file on the owner's computer is read by the Manager that reaches it.
            Source::Path {
                path,
                device: Some(device),
            } => Request::Sandbox(Method::MediaRead, json!({"path":path,"device_id":device})),
            Source::Path { path, .. } => Request::View(View::Path(path)),
            Source::Artifact(id) => Request::View(View::Artifact(id)),
            Source::Attachment { event, index } => {
                Request::View(View::Attachment { event, slot: index })
            }
        },
        CopyFile => {
            // Every direction is one Manager copy, keyed by its source (upstream copy_file); the
            // Manager reads an artifact or a chat attachment through media.open.
            let copy = copy::request(args)?;
            let mut wire = match copy.source {
                Source::Path { path, device } => {
                    let key = match &device {
                        Some(device) => format!("device:{device}:{path}"),
                        None => format!("path:{path}"),
                    };
                    let mut wire = json!({"path":path,"source_key":key});
                    if let Some(device) = device {
                        wire["device_id"] = json!(device);
                    }
                    wire
                }
                Source::Artifact(id) => {
                    json!({"media":{"artifact_id":id},"purpose":"copy","source_key":format!("artifact:{id}")})
                }
                Source::Attachment { event, index } => {
                    json!({"media":{"event":event,"slot":index},"purpose":"copy","source_key":format!("attachment:{event}:{index}")})
                }
            };
            wire["destination"] = json!(copy.destination);
            if let Some(to) = copy.to_device {
                wire["to_device"] = json!(to);
            }
            Request::Sandbox(Method::Copy, wire)
        }
        ReadResult => Request::ReadResult(results::Read {
            handle: text(args, "handle").ok_or_else(|| invalid("参数 handle：必填"))?,
            path: match args.get("path") {
                None => vec![],
                Some(Value::Array(path)) => path.clone(),
                Some(_) => return Err(invalid("参数 path：须为 JSON 路径数组")),
            },
            query: text(args, "query"),
            structure: args["structure"] == true,
            limit: args["limit"].as_u64(),
            offset: cursor(&args["cursor"])?.unwrap_or(0),
        }),
        RunCommand | ReadCommand | ControlCommand | GetEnvironment | Computer | Browser => {
            // The method's wire arguments: run_id, device_id and an integer cursor (upstream
            // command_arguments); the Manager reaches the owner's computer itself.
            let mut wire = Map::new();
            for (key, value) in args.as_object().into_iter().flatten() {
                match key.as_str() {
                    // No name is an ordinary command.
                    "secrets" if value.as_array().is_some_and(Vec::is_empty) => None,
                    "id" => wire.insert("run_id".into(), value.clone()),
                    "device" => wire.insert("device_id".into(), value.clone()),
                    "cursor" => wire.insert("cursor".into(), json!(cursor(value)?)),
                    _ => wire.insert(key.clone(), value.clone()),
                };
            }
            if let (Computer | Browser, Some((side, pixels))) =
                (tool, crate::settings::get().tooling.screenshot)
            {
                wire.insert("max_dimension".into(), json!(side));
                wire.insert("max_pixels".into(), json!(pixels));
            }
            Request::Sandbox(
                tool.method().expect("sandbox tool method"),
                Value::Object(wire),
            )
        }
        GetTasks => {
            if args.get("history").is_some() {
                return Err(unsupported("编码 Agent 的历史"));
            }
            if let Some(agents) = args.get("agents") {
                // A session is known to the device alone, which only its delegation may ask.
                if agents.get("agent").is_some() || agents.get("session").is_some() {
                    return Err(unsupported("编码 Agent 的会话"));
                }
                return Ok(Request::Work(work::Request::Agents {
                    device: text(agents, "device"),
                }));
            }
            Request::Work(if let Some(id) = text(args, "id") {
                if args["native_usage"] == true {
                    return Err(unsupported("原生 Agent 用量"));
                }
                work::Request::Get {
                    id,
                    messages: args["view"] == "messages",
                    timeline: args["view"] == "timeline",
                    limit: args["limit"].as_i64(),
                    cursor: text(args, "cursor"),
                }
            } else {
                work::Request::List {
                    parent: text(args, "parent"),
                    status: match args["status"].as_str() {
                        Some("done") => Some("terminal".into()),
                        other => other.map(str::to_owned),
                    },
                    limit: args["limit"].as_i64(),
                    cursor: text(args, "cursor"),
                }
            })
        }
        ManageTask => {
            let id = text(args, "id");
            let reason = text(args, "text").unwrap_or_default();
            Request::Work(match args["action"].as_str().unwrap_or_default() {
                "start" => work::Request::Start {
                    event_id: args["event_id"].as_i64(),
                    goal: text(args, "goal").unwrap_or_default(),
                },
                "update" => work::Request::Update {
                    id,
                    goal: text(args, "goal"),
                    note: args.get("note").filter(|v| !v.is_null()).cloned(),
                },
                "finish" => work::Request::Finish {
                    id,
                    result: text(args, "result").unwrap_or_default(),
                },
                "fail" => work::Request::Stop {
                    id,
                    reason,
                    cancel: false,
                },
                "cancel" => work::Request::Stop {
                    id,
                    reason,
                    cancel: true,
                },
                "pause" => work::Request::Pause { id },
                "resume" => work::Request::Resume {
                    id,
                    text: text(args, "text"),
                    event_id: args["event_id"].as_i64(),
                },
                "release" => work::Request::Release { id },
                _ => return Err(invalid("未知的 action")),
            })
        }
        Wait => {
            let mut terms = Vec::new();
            for term in args["for"].as_array().into_iter().flatten() {
                terms.push(if let Some(run) = term.get("run") {
                    wait::Term::Run(run.as_str().unwrap_or_default().into())
                } else if term.get("message").is_some() {
                    wait::Term::Message
                } else if let Some(question) = term.get("question_event_id") {
                    let id = question
                        .as_i64()
                        .filter(|id| *id > 0)
                        .ok_or_else(|| invalid("question_event_id 须为已送达的问题编号"))?;
                    wait::Term::Question(id.to_string())
                } else if let Some(seconds) = term.get("seconds") {
                    wait::Term::After(
                        seconds
                            .as_f64()
                            .ok_or_else(|| invalid("seconds 须为数字"))?,
                    )
                } else if let Some(at) = term.get("at") {
                    wait::Term::At(at.as_str().unwrap_or_default().into())
                } else {
                    let p = &term["plugin_event"];
                    wait::Term::PluginEvent {
                        plugin: text(p, "plugin_id").unwrap_or_default(),
                        event_type: text(p, "event_type").unwrap_or_default(),
                        source: text(p, "source"),
                    }
                });
            }
            Request::Work(work::Request::Wait(wait::Proposal {
                terms,
                all: args["all"] == true,
                deadline: text(args, "deadline"),
            }))
        }
        StartSubtask => {
            let delegated = [
                "executor",
                "session",
                "cwd",
                "relationship",
                "scope",
                "notify_turn_end",
                "fork",
            ]
            .iter()
            .any(|k| args.get(*k).is_some_and(|v| !v.is_null()));
            Request::Work(work::Request::Subtask {
                goal: text(args, "goal").unwrap_or_default(),
                context: args.get("context").filter(|v| !v.is_null()).cloned(),
                acceptance: args.get("acceptance").filter(|v| !v.is_null()).cloned(),
                files: args.get("files").filter(|v| !v.is_null()).cloned(),
                delegation: delegated.then(|| work::delegation::Spec {
                    agent: text(&args["executor"], "agent"),
                    device: text(&args["executor"], "device"),
                    session: text(args, "session"),
                    cwd: text(args, "cwd"),
                    relationship: text(args, "relationship"),
                    scope: args.get("scope").filter(|v| !v.is_null()).cloned(),
                    notify_turn_end: args["notify_turn_end"].as_bool(),
                    fork: args["fork"] == true,
                }),
            })
        }
        MessageTask => Request::Work(work::Request::Message {
            child: text(args, "id"),
            text: text(args, "text").unwrap_or_default(),
            ask: args["ask"] == true,
            reply_to: text(args, "reply_to"),
            answer: args.get("answer").filter(|v| !v.is_null()).cloned(),
            mode: text(args, "mode"),
        }),
        GetSchedules => Request::Schedule(match (args["id"].as_i64(), args["history"] == true) {
            (None, _) => schedule::Request::List {
                limit: args["limit"].as_i64(),
                cursor: text(args, "cursor"),
            },
            (Some(id), true) => schedule::Request::History {
                id,
                limit: args["limit"].as_i64(),
                cursor: text(args, "cursor"),
            },
            (Some(id), false) => schedule::Request::Get { id },
        }),
        ManageSchedule => {
            let name = field(args, "name", |v| {
                v.as_str()
                    .map(str::to_owned)
                    .ok_or_else(|| invalid("参数 name：须为文字"))
            })?;
            let max_runs = field(args, "max_runs", |v| {
                v.as_i64()
                    .filter(|n| *n > 0)
                    .ok_or_else(|| invalid("参数 max_runs：须为正整数"))
            })?;
            let trigger = args
                .get("trigger")
                .filter(|v| !v.is_null())
                .map(|t| serde_json::from_value::<schedule::Trigger>(t.clone()))
                .transpose()
                .map_err(|e| invalid(format!("参数 trigger：{e}")))?;
            let task = schedule::Task {
                goal: text(args, "goal"),
                name,
                trigger,
                max_runs,
            };
            let action = args["action"].as_str().unwrap_or_default();
            Request::Schedule(match (action, args["id"].as_i64()) {
                ("create", _) => schedule::Request::Create(task),
                ("update", Some(id)) => schedule::Request::Update { id, task },
                (_, Some(id)) => schedule::Request::Change {
                    id,
                    action: schedule::Action::parse(action)
                        .ok_or_else(|| invalid("参数 action：不接受该值"))?,
                },
                (_, None) => return Err(invalid("参数 id：须给出安排的 id")),
            })
        }
    })
}

/// The typed request an operation runs, from its stored model call.
pub fn stored(target: &str, payload: &str) -> crate::Result<Request> {
    let tool = Builtin::from_name(target).ok_or("operation is not a contract-42 call")?;
    Ok(lower(tool, &serde_json::from_str(payload)?)?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn draw_lowers_every_declared_field_without_a_route() {
        let draw = |args: Value| match lower(Builtin::Draw, &args) {
            Ok(Request::Draw(request)) => request,
            _ => panic!("draw did not lower: {args}"),
        };
        for aspect in ["square", "portrait", "landscape"] {
            assert_eq!(
                draw(json!({"prompt":"p","aspect":aspect}))
                    .aspect
                    .as_deref(),
                Some(aspect)
            );
        }
        for format in ["png", "jpeg", "webp"] {
            assert_eq!(
                draw(json!({"prompt":"p","format":format}))
                    .format
                    .as_deref(),
                Some(format)
            );
        }
        let request = draw(json!({"prompt":"p","references":[
            {"what":"a","path":"/workspace/report.png"},
            {"what":"b","artifact_id":"00000000-0000-4000-8000-000000000001"},
            {"what":"c","event_id":42,"attachment":0},
            {"what":"d","path":"x","artifact_id":"y"},
            {"what":"e"}]}));
        assert_eq!(
            request
                .references
                .iter()
                .map(|r| r.what.as_str())
                .collect::<String>(),
            "abcde"
        );
        assert_eq!(
            request.references[2].source,
            Ok(Source::Attachment {
                event: 42,
                index: 0
            })
        );
        // Neither two sources nor none is chosen for the caller.
        for wrong in &request.references[3..] {
            assert_eq!(
                wrong.source.as_ref().unwrap_err().error,
                "choose_one_source"
            );
        }
    }

    #[test]
    fn result_paths_keep_the_type_of_every_component() {
        let select = |path: Value| {
            let args = json!({"handle":"id","path":path});
            let Request::ReadResult(read) = lower(Builtin::ReadResult, &args).unwrap() else {
                panic!("missing stored result request")
            };
            let raw = r#"{"state":"confirmed","result":{"0":[{"0":41}],"other":"private"}}"#;
            results::page(raw, &read.selection(), 4096).unwrap()
        };
        let hit = select(json!(["0", 0, "0"]));
        assert_eq!(hit["value"], 41);
        assert_eq!(hit["path"], json!(["0", 0, "0"]));
        for path in [
            json!([0]),
            json!(["0", "0"]),
            json!(["0", 1]),
            json!(["0", 0, "missing"]),
            json!(["0", 0, "0", "past_scalar"]),
        ] {
            let failed = select(path);
            assert_eq!(failed["error_code"], "artifact_path_not_found");
            assert!(failed.get("value").is_none());
            assert!(!failed.to_string().contains("private"));
        }
        let invalid = json!({"handle":"id","path":"0"});
        assert!(lower(Builtin::ReadResult, &invalid).is_err());
    }

    #[test]
    fn question_wait_requires_a_positive_event_number() {
        for bad in [json!(0), json!(-1), json!("9"), json!(false), Value::Null] {
            let args = json!({"for":[{"question_event_id":bad}]});
            assert!(lower(Builtin::Wait, &args).is_err());
        }
        let args = json!({"for":[{"question_event_id":9},{"message":true}],"all":true});
        let Ok(Request::Work(work::Request::Wait(wait))) = lower(Builtin::Wait, &args) else {
            panic!("expected question wait");
        };
        assert!(wait.all);
        assert_eq!(
            wait.terms,
            vec![wait::Term::Question("9".into()), wait::Term::Message]
        );
    }

    #[test]
    fn work_and_sandbox_calls_reach_their_domain_shapes() {
        let Ok(Request::Work(work::Request::Wait(wait))) = lower(
            Builtin::Wait,
            &json!({"for":[{"run":"c1"},{"message":true}],"deadline":"2026-01-01T00:00:00+08:00"}),
        ) else {
            panic!("wait lowers to a Work wait");
        };
        assert_eq!(
            wait.terms,
            vec![wait::Term::Run("c1".into()), wait::Term::Message]
        );
        let Ok(Request::Sandbox(method, args)) =
            lower(Builtin::ReadCommand, &json!({"id":"r","cursor":"12"}))
        else {
            panic!("read_command lowers to its Manager method");
        };
        assert_eq!(
            (method.rpc(), args),
            ("terminal_read", json!({"run_id":"r","cursor":12}))
        );
        assert!(matches!(
            lower(Builtin::ManageTask, &json!({"action":"start","goal":"g"})),
            Ok(Request::Work(work::Request::Start { .. }))
        ));
        let Ok(Request::Work(work::Request::Subtask {
            delegation: Some(spec),
            ..
        })) = lower(
            Builtin::StartSubtask,
            &json!({"goal":"g","executor":{"agent":"a"},"session":"s"}),
        )
        else {
            panic!("an executor makes start_subtask a delegation");
        };
        assert_eq!(
            (spec.agent.as_deref(), spec.session.as_deref()),
            (Some("a"), Some("s"))
        );
        for (tool, args, rpc, wire) in [
            (
                Builtin::RunCommand,
                json!({"command":"ls","device":"d"}),
                "terminal_exec",
                json!({"command":"ls","device_id":"d"}),
            ),
            (
                Builtin::CopyFile,
                json!({"path":"a","destination":"b","to_device":"d"}),
                "workspace_copy",
                json!({"path":"a","destination":"b","to_device":"d","source_key":"path:a"}),
            ),
            (
                Builtin::CopyFile,
                json!({"event_id":3,"attachment":0,"destination":"b"}),
                "workspace_copy",
                json!({"media":{"event":3,"slot":0},"purpose":"copy","destination":"b","source_key":"attachment:3:0"}),
            ),
            (
                Builtin::ViewFile,
                json!({"path":"C:/a.txt","device":"d"}),
                "workspace_media_read",
                json!({"path":"C:/a.txt","device_id":"d"}),
            ),
        ] {
            let Ok(Request::Sandbox(method, args)) = lower(tool, &args) else {
                panic!("{} lowers to a Manager method", tool.name());
            };
            assert_eq!((method.rpc(), args), (rpc, wire));
        }
    }

    #[test]
    fn memory_write_requires_exactly_one_supported_target() {
        let save = |target| {
            lower(
                Builtin::SaveMemory,
                &json!({"content":"原话","target":target}),
            )
        };
        for (target, expected) in [
            (json!({"person_id":"p"}), memory::About::Person("p".into())),
            (json!({"space_id":"g"}), memory::About::Space("g".into())),
            (json!({"self":true}), memory::About::Myself),
        ] {
            let Ok(Request::Memory(memory::Request::Save(write))) = save(target) else {
                panic!("save target rejected")
            };
            assert_eq!(write.about, expected);
        }
        for target in [
            json!(null),
            json!({}),
            json!({"self":false}),
            json!({"person_id":""}),
            json!({"person_id":"p","space_id":"g"}),
            json!({"conversation_id":"dm"}),
            json!({"self":true,"foreign":"x"}),
        ] {
            assert!(save(target).is_err());
        }
    }

    #[test]
    fn a_fact_read_takes_no_search_argument() {
        assert!(matches!(
            lower(Builtin::SearchMemory, &json!({"fact_id":3,"query":null})),
            Ok(Request::Memory(memory::Request::Read(3)))
        ));
        for (args, code) in [
            (json!({"fact_id":3,"query":"q"}), "invalid_arguments"),
            (json!({"fact_id":3,"limit":5}), "invalid_arguments"),
            (
                json!({"fact_id":3,"target":{"self":true}}),
                "invalid_arguments",
            ),
            (json!({"fact_id":0}), "tool_input_validation_failed"),
        ] {
            assert_eq!(
                lower(Builtin::SearchMemory, &args)
                    .err()
                    .map(|r| r.error)
                    .as_deref(),
                Some(code)
            );
        }
    }

    #[test]
    fn search_days_are_utc8_and_until_is_exclusive() {
        let Ok(Request::Search(q)) = lower(
            Builtin::WebSearch,
            &json!({"query":"tea","since":"2026-11-01T18:00:00Z","until":"2026-11-03T00:00:00+08:00"}),
        ) else {
            panic!("web_search lowers to a search");
        };
        assert_eq!(
            (q.start_date.as_deref(), q.end_date.as_deref()),
            (Some("2026-11-02"), Some("2026-11-02"))
        );
    }
}
