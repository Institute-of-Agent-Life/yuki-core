//! The model's `yuki` tool: the same commands a person types, asked for by the person behind the turn.
//! What needs the network or a file is done first; the change and its receipt share one transaction.
use super::{
    catalog::{self, Command, Family, Found, Who, word},
    preferences, secrets,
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

/// Whether this Host runs the command for the model.
pub(crate) fn handles(line: &str) -> bool {
    ["help", "search", "skill", "preference", "secret"]
        .iter()
        .any(|name| word(line).0.eq_ignore_ascii_case(name))
}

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

/// Who asks: the author of this turn's own message, or the owner of the schedule it runs. A quote, a
/// forward, a Work, a plugin or Yuki herself carries no person's request.
async fn asker(conn: &mut SqliteConnection, exec: &str, actor: &str) -> Result<Asker> {
    let row = sqlx::query(
        "SELECT x.origin,x.original_actor,x.source,x.source_occurrence,o.kind,s.owner,e.envelope,e.raw_actor,
          d.id AS entry,d.scope='private' AS private,
          EXISTS(SELECT 1 FROM work_runs w WHERE w.execution=x.id) AS work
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
    let known: Option<(String, bool)> = sqlx::query_as(
        "SELECT r.id,r.admin FROM persons p JOIN persons r ON r.id=coalesce(p.current_root,p.id)
         WHERE p.id=? AND p.enabled AND r.enabled",
    )
    .bind(person)
    .fetch_optional(conn)
    .await?;
    let (root, admin) = known.map_or((None, false), |(root, admin)| (Some(root), admin));
    Ok(Asker {
        actor: actor.into(),
        event: event.filter(|_| root.is_some()),
        root,
        admin,
        private: row.try_get::<Option<bool>, _>("private")? == Some(true),
        entry: row
            .try_get::<Option<String>, _>("entry")?
            .unwrap_or_default(),
        confirms: None,
        prefix: "",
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
    if command.who == Who::Superuser && !who.admin {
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
pub(crate) async fn prepare(store: &Store, exec: &str, actor: &str, line: &str) -> Result<Value> {
    if lookup_word(line).is_some() {
        return Ok(Value::Null);
    }
    let found = parse(line)?;
    let who = asker(&mut *store.readers().acquire().await?, exec, actor).await?;
    admit(&who, &found)?;
    if found.family.name == "secret" {
        let root = who.root.as_deref().ok_or("unauthenticated")?;
        let owners = secrets::family(store, root).await?;
        let text = secrets::manage(store, &owners, &found.command.name, &found.rest)
            .await
            .map_err(|error| refused("not_done", super::refusal(error.as_ref())))?;
        return Ok(json!(text));
    }
    if found.command.irreversible {
        return Ok(serde_json::to_value(
            skills::review(store, &who, &found).await?,
        )?);
    }
    skills::screen(store, &found, None).await?;
    Ok(Value::Null)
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
    let found = parse(line)?;
    // Whoever asked may have lost the role since the command was prepared.
    admit(&who, &found)?;
    let Family { name: family, .. } = found.family;
    if family == "secret" {
        return Ok(json!({"output":prepared.as_str().ok_or("state_mismatch")?}));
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
    let commands = catalog::search(about);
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

/// Keep what is shown under the person's own message, whose number they repeat to agree. The Bot reads that
/// answer itself: the model can only ask.
async fn ask(
    conn: &mut SqliteConnection,
    call: (&str, &str, &str),
    who: &Asker,
    review: &Review,
) -> Result<Value> {
    let event = who.event.ok_or("state_mismatch")?;
    let earlier: Option<Option<String>> = sqlx::query_scalar(
        "SELECT CASE WHEN c.state='asked' THEN r.line END FROM chat_commands c
         LEFT JOIN skill_reviews r ON r.event=c.event WHERE c.event=?",
    )
    .bind(event)
    .fetch_optional(&mut *conn)
    .await?;
    if earlier.is_some_and(|line| line.as_deref() != Some(review.line())) {
        // One number stands for one thing.
        return Err(refused(
            "confirmation_pending",
            "这条消息已经有另一项要对方确认。先等对方答复，再请对方另发消息要求这一项。",
        ));
    }
    skills::keep(conn, review).await?;
    sqlx::query(
        "INSERT INTO chat_commands(event,execution,state) VALUES(?,?,'asked') ON CONFLICT(event) DO NOTHING",
    )
    .bind(event)
    .bind(call.0)
    .execute(&mut *conn)
    .await?;
    let affects = if review.document.is_empty() {
        review.affects.clone()
    } else {
        format!("{}\n\n{}", review.affects, review.document)
    };
    let mut view = json!({"status":"confirmation_required","command":review.command(),"affects":affects,
        "undo":"不能撤回","confirm":event.to_string(),
        "next":format!("还没有执行。把影响告诉对方，请对方单独回复“确认 {event}”；收到后由 Bot 直接执行并答复，不用再调用。")});
    if !review.document.is_empty() {
        let artifact = file(conn, call, &review.document).await?;
        view["action"] = json!({"send":{"file":{"artifact_id":artifact},
            "text":format!("{}\n核对附件全文后，如同意请单独回复“确认 {event}”。",review.affects)}});
    }
    Ok(view)
}

#[cfg(test)]
mod tests {
    use super::*;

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
        assert!(handles("Skill list") && handles("help") && !handles("model show"));
    }
}
