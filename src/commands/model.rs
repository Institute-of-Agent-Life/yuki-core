//! The model's `yuki` tool: the same commands a person types, asked for by the person behind the turn.
//! What needs the network or a file is done first; the change and its receipt share one transaction.
use super::{
    Caller, NO_MESSAGE, Ran, Way,
    catalog::{self, Command, Family, Found, Who, word},
    changes, local, ops, preferences, run, secrets,
    skills::{self, Asker, Review},
};
use crate::{
    Result,
    media::{blob::Snapshot, handles},
    skills::lookup,
    store::Store,
    tools::contract::Refusal,
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

/// The basis of a skill's text as a file. It marks what `send` may take from this tool.
pub(crate) const SKILL_FILE: &str = "skill_text";

fn refused(code: &str, message: impl Into<String>) -> super::Failure {
    Refusal::new(code, message).into()
}

/// What the model may read of a failure: a refusal's own words, or a fixed code.
pub(crate) fn shown(error: super::Failure) -> super::Failure {
    if error.is::<Refusal>() {
        error
    } else {
        crate::said(&*error).into()
    }
}

/// A person whose request a turn carries out.
pub(crate) struct Person {
    /// As their message or schedule names them.
    pub id: String,
    pub root: String,
    pub admin: bool,
}

struct Turn {
    person: Option<Person>,
    /// Their own message, when it is one that asked.
    event: Option<i64>,
    private: bool,
    entry: String,
}

pub(crate) async fn person(conn: &mut SqliteConnection, exec: &str) -> Result<Option<Person>> {
    Ok(turn(conn, exec).await?.person)
}

async fn asker(conn: &mut SqliteConnection, exec: &str, actor: &str) -> Result<Asker> {
    let turn = turn(conn, exec).await?;
    Ok(Asker {
        actor: actor.into(),
        admin: turn.person.as_ref().is_some_and(|person| person.admin),
        root: turn.person.map(|person| person.root),
        event: turn.event,
        private: turn.private,
        entry: turn.entry,
        confirms: None,
        prefix: "",
    })
}

/// The sender of the same command typed in chat.
pub(super) async fn caller(conn: &mut SqliteConnection, exec: &str, op: &str) -> Result<Caller> {
    let turn = turn(conn, exec).await?;
    let (actor, root, admin) = turn
        .person
        .map_or_else(Default::default, |p| (p.id, p.root, p.admin));
    Ok(Caller {
        event: turn.event.unwrap_or(NO_MESSAGE),
        call: Some(op.into()),
        execution: exec.into(),
        actor,
        root,
        admin,
        private: turn.private,
        entry: turn.entry,
        confirmed: false,
        seen: super::Preview::default(),
    })
}

/// Who asks: the author of this turn's own message, or the owner of the schedule it runs. A quote, a
/// forward, a Work, a plugin or Yuki herself carries no person's request. The Work the Host made of a private
/// message is that message's own turn, as long as it is the turn the message was read in.
async fn turn(conn: &mut SqliteConnection, exec: &str) -> Result<Turn> {
    let row = sqlx::query(
        "SELECT x.origin,x.original_actor,x.source,x.source_occurrence,o.kind,s.owner,e.envelope,e.raw_actor,
          d.id AS entry,d.scope='private' AS private,
          EXISTS(SELECT 1 FROM work_runs r JOIN work_nodes w ON w.id=r.work WHERE r.execution=x.id AND NOT(
           w.owner_execution=x.id AND w.parent IS NULL AND EXISTS(SELECT 1 FROM work_accept_sources a
            WHERE a.work=w.id AND a.event=x.source AND a.admission='host'))) AS work
         FROM executions x LEFT JOIN main_origins o ON o.ref=x.origin LEFT JOIN events e ON e.id=x.source
         LEFT JOIN entries d ON d.id=coalesce(e.entry_id,o.conversation)
         LEFT JOIN schedule_occurrences t ON t.id=x.source_occurrence LEFT JOIN schedules s ON s.id=t.schedule
         WHERE x.id=?",
    )
    .bind(exec)
    .fetch_one(&mut *conn)
    .await?;
    let source: Option<i64> = row.try_get("source")?;
    let author: Option<String> = row.try_get("raw_actor")?;
    let mut event = None;
    let person = if row.try_get::<bool, _>("work")? {
        None
    } else if row.try_get::<Option<&str>, _>("origin")?.is_some() {
        if row.try_get::<Option<&str>, _>("kind")? == Some("schedule") {
            row.try_get("owner")?
        } else {
            None
        }
    } else if let (Some(id), Some(envelope), None) = (
        source,
        row.try_get::<Option<&str>, _>("envelope")?,
        row.try_get::<Option<i64>, _>("source_occurrence")?,
    ) && author == row.try_get::<Option<String>, _>("original_actor")?
        && crate::host::command_secrets::spoken(conn, id, envelope).await?
    {
        event = Some(id);
        author
    } else {
        None
    };
    let person = sqlx::query_as(
        "SELECT p.id,r.id,r.admin FROM persons p JOIN persons r ON r.id=coalesce(p.current_root,p.id)
         WHERE p.id=? AND p.enabled AND r.enabled",
    )
    .bind(person)
    .fetch_optional(conn)
    .await?
    .map(|(id, root, admin)| Person { id, root, admin });
    Ok(Turn {
        event: event.filter(|_| person.is_some()),
        person,
        private: row.try_get::<Option<bool>, _>("private")? == Some(true),
        entry: row
            .try_get::<Option<String>, _>("entry")?
            .unwrap_or_default(),
    })
}

/// Who may use a command is declared once, in the catalogue.
fn admit(who: &Asker, found: &Found) -> Result<()> {
    let (command, name): (&Command, _) = (found.command, found.title());
    let may = match command.who {
        Who::Everyone => "所有人",
        Who::Own => "本人（查看或修改别人的要超级管理员）",
        Who::Superuser => "超级管理员",
    };
    if (command.message_only || command.irreversible) && who.event.is_none() {
        return Err(refused(
            "own_message_required",
            format!("“{name}”只限{may}，需本人当轮发消息要求，定时任务不能执行。"),
        ));
    }
    if command.who != Who::Everyone && who.root.is_none() {
        return Err(refused(
            "own_message_required",
            format!(
                "“{name}”只限{may}，而且要本人自己发消息或用自己的定时任务要求。引用、转发、自主工作、插件和子任务都不算。"
            ),
        ));
    }
    // A group's session is everyone's; stopping one's own work in it is not.
    let shared = found.family.name == "session" && command.name != "stop" && !who.private;
    if (command.who == Who::Superuser || shared) && !who.admin {
        return Err(refused(
            "superuser_required",
            format!("“{name}”只限超级管理员。"),
        ));
    }
    if command.private && !who.private {
        return Err(refused(
            "private_chat_required",
            format!("“{name}”的结果含私人内容，只在私聊里返回。"),
        ));
    }
    Ok(())
}

fn parse(line: &str) -> Result<Found> {
    catalog::parse(line).map_err(|text| refused("unknown_command", text))
}
fn lookup_word(line: &str) -> Option<(bool, &str)> {
    let (first, rest) = word(line);
    if first.eq_ignore_ascii_case("help") {
        Some((true, rest))
    } else {
        first
            .eq_ignore_ascii_case("search")
            .then_some((false, rest))
    }
}

/// The part of a command that must not hold the writer: a fetch, the check for saved keys, the secret file.
pub(crate) async fn prepare(
    store: &Store,
    (exec, actor, op): (&str, &str, &str),
    line: &str,
) -> Result<Value> {
    if lookup_word(line).is_some() {
        return Ok(Value::Null);
    }
    if word(line).0.eq_ignore_ascii_case("manual") {
        return Ok(Value::Null);
    }
    let found = parse(line)?;
    let who = asker(&mut *store.readers().acquire().await?, exec, actor).await?;
    admit(&who, &found)?;
    if found.family.name == "secret" {
        let root = who.root.as_deref().ok_or("unauthenticated")?;
        let owners = secrets::family(store, root).await?;
        if found.command.name == "delete" {
            let saves = secrets::chosen(store, &owners, &found.rest)
                .await
                .map_err(undone)?;
            return Ok(json!({"saves":saves}));
        }
        let text = secrets::manage(store, &owners, &found.command.name, &found.rest)
            .await
            .map_err(undone)?;
        return Ok(json!(text));
    }
    if !matches!(found.family.name.as_str(), "skill" | "preference") {
        let who = caller(&mut *store.readers().acquire().await?, exec, op).await?;
        return elsewhere(store, &who, found).await;
    }
    if found.command.irreversible {
        return Ok(serde_json::to_value(
            skills::review(store, &who, &found).await?,
        )?);
    }
    skills::screen(store, &found, None).await?;
    Ok(Value::Null)
}

fn undone(error: super::Failure) -> super::Failure {
    let code = match error.downcast_ref::<super::Said>() {
        Some(said) => said.1,
        None => match error.to_string().as_str() {
            "version_conflict" => "version_conflict",
            "forbidden" => "capability_denied",
            _ => "not_done",
        },
    };
    refused(code, super::refusal(error.as_ref()))
}

/// Any other family, by the way the same command goes when it is typed. What ran outside the writer
/// comes back with its answer and the change to record.
async fn elsewhere(store: &Store, who: &Caller, found: Found) -> Result<Value> {
    if found.command.irreversible {
        return preview(store, who, &found).await;
    }
    match super::way(store, who, found, "").await {
        Way::Inside => Ok(Value::Null),
        Way::Outside(result, ran) => {
            let text = result.map_err(undone)?;
            let ran = ran.map(|Ran { found, detail, .. }| {
                json!({"line":format!("{} {}", found.title(), found.rest),"detail":detail})
            });
            Ok(json!({"text":text,"ran":ran}))
        }
    }
}

async fn preview(store: &Store, who: &Caller, found: &Found) -> Result<Value> {
    let shown = run::impact(store, who, found).await.map_err(undone)?;
    let line = shown
        .line
        .unwrap_or_else(|| super::written(&found.title(), &found.rest));
    Ok(json!({"affects":shown.affects,"line":line,"seen":shown.preview}))
}

/// Settings a command changed are read again once its receipt is committed, and a deleted secret leaves its files.
pub(crate) async fn settled(store: &Store, line: &str) -> Result<()> {
    match catalog::parse(line) {
        Ok(found) if found.title() == "secret delete" => {
            secrets::clean(store).await;
            Ok(())
        }
        Ok(found) => super::reread(store, &found.family.name).await,
        Err(_) => Ok(()),
    }
}

/// A refused call as its receipt keeps it: the command, never the text that came with it.
pub(crate) fn refused_call(payload: &str) -> Value {
    let given: Value = serde_json::from_str(payload).unwrap_or_default();
    let line = given["command"].as_str().unwrap_or_default();
    let name = catalog::parse(line).map_or_else(
        |_| {
            lookup_word(line)
                .map_or("unknown", |(help, _)| if help { "help" } else { "search" })
                .to_owned()
        },
        |found| found.title(),
    );
    json!({"command":name})
}

/// Run the command where its receipt is written. `prepared` is what `prepare` came to.
pub(crate) async fn execute(
    conn: &mut SqliteConnection,
    (exec, actor, op): (&str, &str, &str),
    line: &str,
    prepared: &Value,
) -> Result<Value> {
    let who = asker(conn, exec, actor).await?;
    if let Some((help, about)) = lookup_word(line) {
        let text = if help {
            catalog::help("", about)
        } else {
            search(conn, &who, about).await?
        };
        return Ok(json!({"output":text}));
    }
    if let ("manual", about) = (word(line).0.to_lowercase().as_str(), word(line).1) {
        return Ok(json!({"output":ops::manual(about).map_err(undone)?}));
    }
    let found = parse(line)?;
    if let Some(text) = prepared["text"].as_str() {
        // It ran under the rights its person had then; what it changed is recorded whatever came since.
        if let Some(line) = prepared["ran"]["line"].as_str() {
            let who = caller(conn, exec, op).await?;
            let detail = &prepared["ran"]["detail"];
            changes::answered(conn, &who, &parse(line)?, text, detail).await?;
        }
        // What it answers is only for who may still ask. A refusal here would take the record back.
        return Ok(if admit(&who, &found).is_ok() {
            json!({"output":text})
        } else {
            json!({"output":"命令已经执行。对方现在没有查看结果的权限，结果不显示。"})
        });
    }
    // Whoever asked may have lost the role since the command was prepared.
    admit(&who, &found)?;
    let Family { name: family, .. } = found.family;
    if family == "secret" && found.command.name == "delete" {
        let saves: crate::privacy::secrets::Saves =
            serde_json::from_value(prepared["saves"].clone())?;
        return Ok(json!({"output":secrets::delete(conn, &saves).await?}));
    }
    if family == "secret" {
        return Ok(json!({"output":prepared.as_str().ok_or("state_mismatch")?}));
    }
    if !matches!(family.as_str(), "skill" | "preference") {
        if let (Some(affects), Some(line)) =
            (prepared["affects"].as_str(), prepared["line"].as_str())
        {
            let event = who.event.ok_or("state_mismatch")?;
            let mut seen = prepared["seen"].clone();
            seen["affects"] = json!(affects);
            seen["asked"] = json!(super::written(&found.title(), &found.rest));
            if let Some((line, affects)) = shown_before(conn, event, &seen["asked"]).await? {
                return Ok(waiting(event, bare(&line), &affects));
            }
            wait(conn, exec, event, line, Some((line, &seen.to_string()))).await?;
            return Ok(waiting(event, bare(line), affects));
        }
        let who = caller(conn, exec, op).await?;
        let text = local::apply(conn, &who, &found, "").await.map_err(undone)?;
        return Ok(json!({"output":text}));
    }
    if found.command.irreversible {
        let review: Review = serde_json::from_value(prepared.clone())?;
        return ask(conn, (exec, actor, op), &who, &review).await;
    }
    if family == "preference" {
        let text = preferences::run(conn, &who, exec, op, &found).await?;
        return Ok(json!({"output":text}));
    }
    let text = skills::run(conn, &who, &found).await?;
    if found.command.name == "export" {
        let artifact = file(conn, (exec, actor, op), &text).await?;
        return Ok(json!({"action":{"send":{"file":{"artifact_id":artifact}}},"output":text}));
    }
    Ok(json!({"output":text}))
}

async fn search(conn: &mut SqliteConnection, who: &Asker, about: &str) -> Result<String> {
    if lookup::pieces(about).is_empty() {
        return Err(refused("usage", "用法：search <词或句子>"));
    }
    let commands = super::find(about);
    let skills: Vec<String> = skills::matching(conn, who, about)
        .await?
        .iter()
        .take(5)
        .map(|e| format!("【技能】{0}「{1}」：skill show {0}", e.name, e.summary))
        .collect();
    Ok(if skills.is_empty() {
        commands
    } else {
        format!("{}\n{commands}", skills.join("\n"))
    })
}

/// A skill's whole text as a file this turn may send.
async fn file(
    conn: &mut SqliteConnection,
    (exec, actor, op): (&str, &str, &str),
    text: &str,
) -> Result<String> {
    let made = handles::version(
        conn,
        &handles::Version {
            exec,
            actor,
            op,
            requested: None,
            basis: SKILL_FILE,
            filename: "SKILL.md",
            kind: "file",
            mime: "text/markdown",
            source: None,
        },
        &Snapshot::new(text.as_bytes().to_vec())?,
    )
    .await?;
    Ok(made["artifact_id"]
        .as_str()
        .ok_or("state_mismatch")?
        .to_owned())
}

fn bare(line: &str) -> &str {
    line.strip_prefix("admin ").unwrap_or(line)
}

/// The line and the effect this message was already shown for the same request. That is what its number stands
/// for, whatever has changed since: the confirmed command compares it with what is there then.
async fn shown_before(
    conn: &mut SqliteConnection,
    event: i64,
    asked: &Value,
) -> Result<Option<(String, String)>> {
    Ok(sqlx::query_as(
        "SELECT line,json_extract(seen,'$.affects') FROM chat_commands WHERE event=? AND state='asked'
         AND json_extract(seen,'$.asked')=?",
    )
    .bind(event)
    .bind(asked.as_str())
    .fetch_optional(conn)
    .await?)
}

/// Leave the command under the person's message until they agree. One number stands for one thing.
async fn wait(
    conn: &mut SqliteConnection,
    exec: &str,
    event: i64,
    line: &str,
    kept: Option<(&str, &str)>,
) -> Result<()> {
    let earlier: Option<Option<String>> = sqlx::query_scalar(
        "SELECT CASE WHEN c.state='asked' THEN coalesce(c.line,r.line) END FROM chat_commands c
         LEFT JOIN skill_reviews r ON r.event=c.event WHERE c.event=?",
    )
    .bind(event)
    .fetch_optional(&mut *conn)
    .await?;
    if earlier.is_some_and(|earlier| earlier.as_deref() != Some(line)) {
        return Err(refused(
            "confirmation_pending",
            "这条消息已经有另一项要对方确认。先等对方答复，再请对方另发消息要求这一项。",
        ));
    }
    sqlx::query(
        "INSERT INTO chat_commands(event,execution,state,line,seen) VALUES(?,?,'asked',?,?)
         ON CONFLICT(event) DO NOTHING",
    )
    .bind(event)
    .bind(exec)
    .bind(kept.map(|(line, _)| line))
    .bind(kept.map(|(_, seen)| seen))
    .execute(conn)
    .await?;
    Ok(())
}

fn waiting(event: i64, command: &str, affects: &str) -> Value {
    json!({"status":"confirmation_required","command":command,"affects":affects,
        "undo":"不能撤回","confirm":event.to_string(),
        "next":format!("还没有执行。把影响告诉对方，请对方单独回复“确认 {event}”；收到后由 Bot 直接执行并答复，不用再调用。")})
}

/// Keep what is shown under the person's own message, whose number they repeat to agree. The Bot reads that
/// answer itself: the model can only ask.
async fn ask(
    conn: &mut SqliteConnection,
    call: (&str, &str, &str),
    who: &Asker,
    review: &Review,
) -> Result<Value> {
    let event = who.event.ok_or("state_mismatch")?;
    wait(conn, call.0, event, review.line(), None).await?;
    skills::keep(conn, review).await?;
    let affects = if review.document.is_empty() {
        review.affects.clone()
    } else {
        format!("{}\n\n{}", review.affects, review.document)
    };
    let mut view = waiting(event, review.command(), &affects);
    if !review.document.is_empty() {
        let artifact = file(conn, call, &review.document).await?;
        view["action"] = json!({"send":{"file":{"artifact_id":artifact},
            "text":review.caption(event)}});
    }
    Ok(view)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn what_a_message_was_first_shown_is_what_its_number_stands_for() {
        crate::commands::tests::opened("first-shown", async |db| {
            let line = "admin x";
            let asked = json!(line);
            for affects in ["first", "second"] {
                let seen = json!({"affects":affects,"asked":line}).to_string();
                wait(db, "turn-3", 3, line, Some((line, &seen))).await?;
                assert_eq!(
                    shown_before(db, 3, &asked).await?,
                    Some((line.to_owned(), "first".to_owned()))
                );
            }
            assert!(shown_before(db, 3, &json!("admin y")).await?.is_none());
            Ok(())
        })
        .await;
    }

    #[test]
    fn a_person_is_needed_for_what_the_catalogue_reserves() {
        let who = |root: Option<&str>, admin, private, event| Asker {
            actor: "a".into(),
            root: root.map(str::to_owned),
            admin,
            private,
            entry: "e".into(),
            event,
            confirms: None,
            prefix: "",
        };
        let code = |who: &Asker, line: &str| {
            admit(who, &parse(line).unwrap())
                .err()
                .map(|e| e.downcast::<Refusal>().unwrap().error)
        };
        let (nobody, member) = (
            who(None, false, true, None),
            who(Some("m"), false, true, Some(1)),
        );
        let (group, schedule) = (
            who(Some("m"), false, false, Some(1)),
            who(Some("o"), true, true, None),
        );
        assert_eq!(code(&nobody, "skill show x"), None);
        let own = Some("own_message_required".to_owned());
        assert_eq!(code(&nobody, "skill new x y"), own);
        assert_eq!(code(&nobody, "secret list"), own);
        assert_eq!(code(&schedule, "skill new x y"), own);
        assert_eq!(code(&schedule, "skill delete x"), own);
        assert_eq!(code(&member, "skill new x y"), None);
        assert_eq!(
            code(&member, "skill pin x").as_deref(),
            Some("superuser_required")
        );
        assert_eq!(
            code(&group, "preference list").as_deref(),
            Some("private_chat_required")
        );
        assert_eq!(
            code(&member, "config set reply.delay_min_seconds 1").as_deref(),
            Some("superuser_required")
        );
        assert_eq!(code(&schedule, "model test head"), own);
        assert_eq!(code(&schedule, "session new"), own);
        assert_eq!(code(&member, "session compact 重点"), None);
        assert_eq!(code(&group, "session stop"), None);
        for line in ["session new", "session compact"] {
            assert_eq!(code(&group, line).as_deref(), Some("superuser_required"));
        }
        assert_eq!(code(&nobody, "model show"), None);
        assert!(parse("Skill list").is_ok() && parse("nonsense").is_err());
    }

    #[test]
    fn a_refused_call_keeps_its_command_alone() {
        let kept = |line: &str| refused_call(&json!({"command":line}).to_string());
        assert_eq!(
            kept("skill new x\nsk-canary"),
            json!({"command":"skill new"})
        );
        assert_eq!(kept("nonsense sk-canary"), json!({"command":"unknown"}));
    }
}
