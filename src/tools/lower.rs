//! Lower one validated contract-41 call to the request its domain backend runs. The operation keeps
//! the model's original arguments; only the backend sees the lowered request, under a domain verb
//! the model can never name.
use super::contract::{Builtin, Refusal, Target};
use serde_json::{Map, Value, json};

pub struct Lowered {
    pub verb: &'static str,
    pub args: Value,
}

fn unsupported(what: &str) -> Refusal {
    Refusal::new("not_supported", format!("{what} 在本部署尚不可用，未执行"))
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
fn memory_target(args: &Value, mutation: bool) -> Result<Option<Value>, Refusal> {
    Ok(match Target::parse(&args["target"])? {
        None => None,
        Some(Target::Myself) if mutation => Some(json!({"subject_ref":"self","scope_type":"self"})),
        Some(Target::Myself) => Some(json!({"scope":"self"})),
        Some(Target::Person(id)) if mutation => Some(json!({
            "subject_ref":format!("member_{id}"),
            "scope_type":if args["group"].is_string() {"person_group"} else {"person"}})),
        Some(Target::Person(id)) => Some(json!({"scope":"person","person_id":id})),
        Some(Target::Space(_)) if mutation => {
            Some(json!({"subject_ref":"current_group","scope_type":"group"}))
        }
        Some(Target::Space(id)) => Some(json!({"scope":"group","space_id":id})),
        Some(_) => {
            return Err(Refusal::new(
                "tool_input_validation_failed",
                "参数 target：只接受 person_id、space_id 或 self",
            ));
        }
    })
}
fn evidence(args: &Value, out: &mut Map<String, Value>) {
    match &args["evidence"] {
        Value::Number(n) => {
            out.insert("evidence_event_id".into(), Value::Number(n.clone()));
        }
        Value::String(s) => {
            out.insert("evidence_refs".into(), json!([s]));
        }
        _ => {}
    }
    if let Some(quote) = args["quote"].as_str() {
        out.insert("evidence_quote".into(), json!(quote));
    }
}

pub fn lower(tool: Builtin, args: &Value) -> Result<Lowered, Refusal> {
    use Builtin::*;
    let (verb, args) = match tool {
        Send | RecallMessage | SetShortNote => (tool.name(), args.clone()),
        ReadChat => {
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
                    ("context", "context_before"),
                    ("limit", "limit"),
                ],
            );
            if let Some(context) = args.get("context").filter(|v| !v.is_null()) {
                out.insert("context_after".into(), context.clone());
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
            ("read_chat", Value::Object(out))
        }
        FindContacts => {
            let target = Target::parse(&args["target"])?;
            let mut out = pick(
                args,
                &[
                    ("name", "display_name"),
                    ("limit", "limit"),
                    ("cursor", "cursor"),
                ],
            );
            if let Some(platform) = args.get("platform").filter(|v| !v.is_null()) {
                out.insert("source".into(), json!({"platform":platform}));
            }
            match target {
                Some(Target::Conversation(_) | Target::Binding(_)) => {
                    out.insert("target".into(), args["target"].clone());
                    ("find_conversations", Value::Object(out))
                }
                Some(Target::Space(id)) => {
                    out.insert("kind".into(), json!("space"));
                    out.insert("target_id".into(), json!(id));
                    ("find_contacts", Value::Object(out))
                }
                Some(Target::Person(id)) => {
                    out.insert("kind".into(), json!("person"));
                    out.insert("target_id".into(), json!(id));
                    ("find_contacts", Value::Object(out))
                }
                Some(_) => {
                    return Err(Refusal::new(
                        "tool_input_validation_failed",
                        "参数 target：不接受该键",
                    ));
                }
                None => {
                    let kind = if args["type"] == "group" {
                        "space"
                    } else {
                        "person"
                    };
                    out.insert("kind".into(), json!(kind));
                    ("find_contacts", Value::Object(out))
                }
            }
        }
        GetMembers => {
            let mut out = pick(args, &[("limit", "limit"), ("cursor", "cursor")]);
            match Target::parse(&args["target"])? {
                Some(Target::Space(id)) => out.insert("target_id".into(), json!(id)),
                Some(Target::Binding(id)) => out.insert("binding_id".into(), json!(id)),
                Some(Target::Conversation(id)) => out.insert("conversation_id".into(), json!(id)),
                Some(_) => {
                    return Err(Refusal::new(
                        "tool_input_validation_failed",
                        "参数 target：只接受群的 ID",
                    ));
                }
                None => None,
            };
            ("get_members", Value::Object(out))
        }
        SearchMemory => {
            if let Some(fact) = args.get("fact_id").filter(|v| !v.is_null()) {
                ("read_memory", json!({"view":"fact","fact_id":fact}))
            } else {
                let mut out = pick(
                    args,
                    &[
                        ("query", "query"),
                        ("limit", "limit"),
                        ("since", "start_at"),
                        ("until", "end_at"),
                    ],
                );
                if let Some(target) = memory_target(args, false)? {
                    out.insert("target".into(), target);
                }
                ("search_memory", Value::Object(out))
            }
        }
        SaveMemory => {
            let mut out = pick(
                args,
                &[
                    ("content", "new_content"),
                    ("kind", "kind"),
                    ("importance", "importance"),
                    ("visibility", "visibility"),
                ],
            );
            out.insert("operation".into(), json!("create"));
            if let Some(target) = memory_target(args, true)? {
                out.insert("target".into(), target);
            }
            evidence(args, &mut out);
            ("memory_change", Value::Object(out))
        }
        EditMemory => {
            let mut out = pick(
                args,
                &[
                    ("fact_id", "fact_id"),
                    ("content", "new_content"),
                    ("reason", "reason"),
                ],
            );
            out.insert("operation".into(), args["action"].clone());
            evidence(args, &mut out);
            ("memory_change", Value::Object(out))
        }
        WebSearch => {
            let mut out = pick(args, &[("query", "query"), ("recency", "time_range")]);
            if args["news"] == true {
                out.insert("topic".into(), json!("news"));
            }
            for (from, to) in [("since", "start_date"), ("until", "end_date")] {
                if let Some(day) = args[from].as_str().and_then(|t| t.get(..10)) {
                    out.insert(to.into(), json!(day));
                }
            }
            ("web_search", Value::Object(out))
        }
        ViewFile => {
            let source = super::copy::source(args)?;
            if source.get("device").is_some() {
                return Err(unsupported("本人电脑上的文件查看"));
            }
            if let Some(event) = source.get("event_id") {
                (
                    "inspect_conversation_attachment",
                    json!({"event_id":event,"attachment_index":source["attachment"]}),
                )
            } else {
                ("workspace_inspect", source)
            }
        }
        CopyFile => ("copy_file", super::copy::request(args)?),
        ReadResult => {
            let mut out = pick(
                args,
                &[
                    ("handle", "handle"),
                    ("path", "path"),
                    ("query", "query"),
                    ("limit", "limit"),
                ],
            );
            let operation = if args["structure"] == true {
                "inspect"
            } else if out.contains_key("query") {
                "search"
            } else {
                "get"
            };
            out.insert("operation".into(), json!(operation));
            if let Some(offset) = cursor(&args["cursor"])? {
                out.insert("offset".into(), json!(offset));
            }
            ("read_result", Value::Object(out))
        }
        RunCommand | ReadCommand | ControlCommand | GetEnvironment | Computer | Browser => {
            // The method's wire arguments: device_id, run_id and an integer cursor (upstream command_arguments).
            let mut wire = Map::new();
            for (key, value) in args.as_object().into_iter().flatten() {
                match key.as_str() {
                    "device" => wire.insert("device_id".into(), value.clone()),
                    "id" => wire.insert("run_id".into(), value.clone()),
                    "cursor" => wire.insert("cursor".into(), json!(cursor(value)?)),
                    _ => wire.insert(key.clone(), value.clone()),
                };
            }
            (
                tool.method().expect("sandbox tool method"),
                Value::Object(wire),
            )
        }
        ReadWebpage => ("read_webpage", args.clone()),
        GetTasks => {
            if args.get("agents").is_some() || args.get("history").is_some() {
                return Err(unsupported("编码 Agent 目录"));
            }
            let out = if let Some(id) = args.get("id").filter(|v| !v.is_null()) {
                json!({"action":"get","work_id":id})
            } else {
                let mut out = pick(
                    args,
                    &[
                        ("parent", "parent_work_id"),
                        ("limit", "limit"),
                        ("cursor", "cursor"),
                    ],
                );
                out.insert("action".into(), json!("list"));
                if let Some(status) = args["status"].as_str() {
                    out.insert(
                        "status".into(),
                        json!(if status == "done" { "terminal" } else { status }),
                    );
                }
                Value::Object(out)
            };
            ("task_control", out)
        }
        ManageTask => {
            let action = args["action"].as_str().unwrap_or_default();
            let mut out = Map::new();
            let internal = match action {
                "start" => "accept",
                "update" => "update",
                "finish" => "complete",
                "fail" | "cancel" | "resume" => action,
                _ => return Err(unsupported("release")),
            };
            out.insert("action".into(), json!(internal));
            out.extend(pick(
                args,
                &[
                    ("goal", "goal"),
                    ("note", "context_note"),
                    ("result", "result"),
                ],
            ));
            if action != "start"
                && let Some(id) = args.get("id").filter(|v| !v.is_null())
            {
                out.insert("work_id".into(), id.clone());
            }
            if let Some(text) = args.get("text").filter(|v| !v.is_null()) {
                out.insert(
                    if action == "resume" { "goal" } else { "reason" }.into(),
                    text.clone(),
                );
            }
            ("task_control", Value::Object(out))
        }
        Wait => {
            let mut conditions = Vec::new();
            for term in args["for"].as_array().into_iter().flatten() {
                conditions.push(if let Some(run) = term.get("run") {
                    json!({"kind":"owned_run","run_id":run})
                } else if term.get("message").is_some() {
                    json!({"kind":"conversation"})
                } else if let Some(seconds) = term.get("seconds") {
                    json!({"kind":"time_due","after_seconds":seconds})
                } else if let Some(at) = term.get("at") {
                    json!({"kind":"time_due","at":at})
                } else {
                    let p = &term["plugin_event"];
                    let mut e = json!({"kind":"plugin_event","plugin_id":p["plugin_id"],"event_type":p["event_type"]});
                    if let Some(source) = p.get("source") {
                        e["external_source"] = source.clone();
                    }
                    e
                });
            }
            let mut out = json!({"action":"wait","conditions":conditions,
                "wait_mode":if args["all"] == true {"all"} else {"any"}});
            if let Some(deadline) = args.get("deadline").filter(|v| !v.is_null()) {
                out["deadline_at"] = deadline.clone();
            }
            ("task_control", out)
        }
        StartSubtask => {
            if [
                "executor",
                "session",
                "cwd",
                "relationship",
                "scope",
                "notify_turn_end",
                "fork",
            ]
            .iter()
            .any(|k| args.get(*k).is_some())
            {
                return Err(unsupported("编码 Agent 委派"));
            }
            (
                "subagent_start",
                Value::Object(pick(
                    args,
                    &[
                        ("goal", "goal"),
                        ("context", "context"),
                        ("acceptance", "acceptance"),
                        ("files", "files"),
                    ],
                )),
            )
        }
        MessageTask => {
            if args.get("answer").is_some() || args.get("mode").is_some() {
                return Err(unsupported("编码 Agent 回答"));
            }
            let mut out = pick(
                args,
                &[
                    ("id", "child_id"),
                    ("text", "text"),
                    ("ask", "ask"),
                    ("reply_to", "reply_to"),
                ],
            );
            out.insert("action".into(), json!("message"));
            ("subagent_control", Value::Object(out))
        }
        GetSchedules => {
            let out = match (
                args.get("id").filter(|v| !v.is_null()),
                args["history"] == true,
            ) {
                (None, _) => {
                    let mut out = pick(args, &[("limit", "limit"), ("cursor", "cursor")]);
                    out.insert("view".into(), json!("list"));
                    out.insert("status".into(), json!("all"));
                    Value::Object(out)
                }
                (Some(id), true) => {
                    let mut out = pick(args, &[("limit", "limit"), ("cursor", "cursor")]);
                    out.insert("view".into(), json!("history"));
                    out.insert("automation_id".into(), id.clone());
                    Value::Object(out)
                }
                (Some(id), false) => json!({"view":"get","automation_id":id}),
            };
            ("automation_query", out)
        }
        ManageSchedule => {
            let mut out = pick(
                args,
                &[
                    ("action", "action"),
                    ("id", "automation_id"),
                    ("max_runs", "max_runs"),
                ],
            );
            let task = pick(
                args,
                &[("name", "name"), ("goal", "goal"), ("trigger", "trigger")],
            );
            if !task.is_empty() {
                out.insert("task".into(), Value::Object(task));
            }
            ("automation_manage", Value::Object(out))
        }
    };
    Ok(Lowered { verb, args })
}

/// The domain request an operation runs, from its stored model call.
pub fn stored(target: &str, payload: &str) -> crate::Result<Lowered> {
    let tool = Builtin::from_name(target).ok_or("operation is not a contract-41 call")?;
    Ok(lower(tool, &serde_json::from_str(payload)?)?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn work_and_sandbox_calls_reach_their_domain_shapes() {
        let wait = lower(
            Builtin::Wait,
            &json!({"for":[{"run":"c1"},{"message":true}],"deadline":"2026-01-01T00:00:00+08:00"}),
        )
        .unwrap();
        assert_eq!(wait.verb, "task_control");
        assert_eq!(
            wait.args["conditions"],
            json!([{"kind":"owned_run","run_id":"c1"},{"kind":"conversation"}])
        );
        let read = lower(Builtin::ReadCommand, &json!({"id":"r","cursor":"12"})).unwrap();
        assert_eq!(
            (read.verb, read.args),
            ("terminal_read", json!({"run_id":"r","cursor":12}))
        );
        let start = lower(Builtin::ManageTask, &json!({"action":"start","goal":"g"})).unwrap();
        assert_eq!(start.args, json!({"action":"accept","goal":"g"}));
        assert!(
            lower(
                Builtin::StartSubtask,
                &json!({"goal":"g","executor":{"agent":"a"}})
            )
            .is_err()
        );
    }
}
