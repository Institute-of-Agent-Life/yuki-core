//! What admission decides once: which message it is, what it asks for, and what a limit keeps from every model.
use super::*;
use crate::{
    ingress::{
        admit::{Frame, from_gateway},
        limits::{Switch, switch_within, within},
        reading::{self, Ask, read, triggers},
    },
    privacy::confirmation::Request,
};

const PERSON: &str = "00000000-0000-4000-8000-000000000088";
const OTHER: &str = "00000000-0000-4000-8000-000000000089";

/// The person and the Bot of `seed_history_event`, as accounts in use.
async fn seeded() -> (Temp, SqliteDriver) {
    let (temp, mut driver, readers) = fixture().await;
    readers.close().await;
    let conn = driver.connection();
    seed_history_event(conn).await;
    sqlx::raw_sql(
        "INSERT INTO assignment_states(stage,at,status) VALUES('human',1,'active'),('self',1,'active');",
    )
    .execute(conn)
    .await
    .unwrap();
    (temp, driver)
}

fn frame(source: &str, segments: serde_json::Value) -> Frame {
    serde_json::from_value(json!({"source":source,"native_id":source,"account":"a","bot_stage":"self",
        "space":null,"topic":null,"occurred":10,"observed":20,"kind":"message","segments":segments}))
    .unwrap()
}

fn text(text: &str) -> serde_json::Value {
    json!([{"type":"text","text":text}])
}

async fn kept(conn: &mut SqliteConnection, event: &serde_json::Value) -> String {
    sqlx::query_scalar("SELECT ask FROM message_readings WHERE event=?")
        .bind(event.as_i64())
        .fetch_one(conn)
        .await
        .unwrap()
}

/// The extraction model is sent nothing of a message a limit refused, alone or beside others.
#[tokio::test]
async fn nothing_is_extracted_from_a_refused_message() {
    let (_temp, mut driver) = seeded().await;
    let conn = driver.connection();
    sqlx::query("UPDATE extraction_policy SET enabled=1")
        .execute(&mut *conn)
        .await
        .unwrap();
    let mut events = Vec::new();
    for source in ["queued", "reserved", "beside"] {
        let (receipt, _) = from_gateway(conn, frame(source, text("我爱跑步")), true)
            .await
            .unwrap();
        assert_eq!(receipt["accepted"], true);
        events.push(receipt["event"].as_i64().unwrap());
    }
    let [queued, reserved, beside] = events[..] else {
        panic!("three messages");
    };
    for event in [queued, reserved] {
        sqlx::query("INSERT INTO executions(id,source,original_actor,state) VALUES('x'||?1,?1,?2,'pending')")
            .bind(event)
            .bind(PERSON)
            .execute(&mut *conn)
            .await
            .unwrap();
    }
    sqlx::raw_sql(
        "INSERT INTO main_origins(ref,kind,conversation) VALUES('memory-extract:batch','memory_extract','private');
         INSERT INTO executions(id,origin,state) VALUES('extract','memory-extract:batch','running');
         INSERT INTO extraction_batches(id,execution,owner,logical,contract,task,trigger_reason,state)
          VALUES('batch','extract','owner','memory-extract:batch:batch','c','{}','age','prepared');",
    )
    .execute(&mut *conn)
    .await
    .unwrap();
    for event in [reserved, beside] {
        sqlx::query("UPDATE extraction_events SET batch='batch',state='reserved' WHERE event=?")
            .bind(event)
            .execute(&mut *conn)
            .await
            .unwrap();
        sqlx::query("INSERT INTO extraction_sources(batch,event,role,version) VALUES('batch',?,'primary','v')")
            .bind(event)
            .execute(&mut *conn)
            .await
            .unwrap();
    }
    for event in [queued, reserved] {
        assert!(
            crate::memory::extract::source::load(conn, event, "UTC")
                .await
                .unwrap()
                .is_some()
        );
        sqlx::query("INSERT INTO limited_inputs(event,execution,notice) VALUES(?1,'x'||?1,'late')")
            .bind(event)
            .execute(&mut *conn)
            .await
            .unwrap();
        for read in [
            crate::memory::extract::source::load(conn, event, "UTC").await,
            crate::memory::extract::source::load_reviewed(conn, event, "UTC").await,
        ] {
            assert!(read.unwrap().is_none(), "a refused message can be read");
        }
    }
    let states: Vec<(i64, String)> = sqlx::query_as(
        "SELECT event,state FROM extraction_events WHERE event IN(?,?,?) ORDER BY event",
    )
    .bind(queued)
    .bind(reserved)
    .bind(beside)
    .fetch_all(&mut *conn)
    .await
    .unwrap();
    assert_eq!(
        states,
        [
            (queued, "erased".into()),
            (reserved, "erased".into()),
            (beside, "queued".into())
        ]
    );
    let batch: String = sqlx::query_scalar("SELECT state FROM extraction_batches WHERE id='batch'")
        .fetch_one(conn)
        .await
        .unwrap();
    assert_eq!(batch, "invalid");
}

/// A number once another person's, and a Bot's number in two spellings: a message that comes again under the one
/// spelling is the message it was, and nobody else's.
#[tokio::test]
async fn a_message_is_the_same_under_every_spelling_its_sender_had() {
    let (_temp, mut driver) = seeded().await;
    let conn = driver.connection();
    sqlx::query("INSERT INTO persons(id) VALUES(?)")
        .bind(OTHER)
        .execute(&mut *conn)
        .await
        .unwrap();
    sqlx::raw_sql(
        "INSERT INTO accounts(id,platform,namespace,native) VALUES('700','qq','history','700'),
          ('0700','qq','history','0700'),('00700','qq','history','00700'),('1200','qq','history','1200'),
          ('01200','qq','history','01200');
         INSERT INTO assignments(id,account_id,original_person,kind,status,first_observed,ended_at) VALUES
          ('first','700','00000000-0000-4000-8000-000000000089','person','ended',1,5);
         INSERT INTO assignments(id,account_id,original_person,kind,status,first_observed) VALUES
          ('plain','700','00000000-0000-4000-8000-000000000088','person','active',6),
          ('zero','0700','00000000-0000-4000-8000-000000000088','person','active',1),
          ('zeros','00700','00000000-0000-4000-8000-000000000088','person','active',1),
          ('bot','1200',NULL,'self','active',1),('bot-zero','01200',NULL,'self','active',1);
         INSERT INTO assignment_states(stage,at,status) VALUES('first',1,'active'),('first',5,'ended'),
          ('plain',6,'active'),('zero',1,'active'),('zeros',1,'active'),('bot',1,'active'),('bot-zero',1,'active');",
    )
    .execute(&mut *conn)
    .await
    .unwrap();
    let said = |source: &str, account: &str, bot: &str, space: Option<&str>| {
        let mut frame = frame(source, text("再说一遍"));
        (frame.account, frame.bot_stage) = (account.into(), bot.into());
        frame.space = space.map(str::to_owned);
        frame
    };
    let group = r#"["qq","history","5"]"#;
    let mut before = Vec::new();
    for (source, account, bot, space) in [
        ("another spelling", "0700", "bot", None),
        ("another Bot", "700", "bot-zero", None),
        ("another Bot's group", "0700", "bot-zero", Some(group)),
    ] {
        let (receipt, created) = from_gateway(conn, said(source, account, bot, space), true)
            .await
            .unwrap();
        assert!(created && receipt["accepted"] == true, "{source}");
        before.push((source, space, receipt["event"].clone()));
    }
    // The first owner's, under a spelling the number has no more.
    sqlx::raw_sql(
        "UPDATE assignments SET original_person='00000000-0000-4000-8000-000000000089' WHERE id='zeros';",
    )
    .execute(&mut *conn)
    .await
    .unwrap();
    from_gateway(conn, said("not the same", "00700", "bot", None), true)
        .await
        .unwrap();
    sqlx::raw_sql("DROP TABLE qq_account_spellings")
        .execute(&mut *conn)
        .await
        .unwrap();
    sqlx::raw_sql(include_str!(
        "../../../migrations/0140_qq_account_numbers.sql"
    ))
    .execute(&mut *conn)
    .await
    .unwrap();
    let live: String = sqlx::query_scalar(
        "SELECT s.id FROM assignments s JOIN accounts a ON a.id=s.account_id WHERE a.native='1200' AND s.status='active'",
    )
    .fetch_one(&mut *conn)
    .await
    .unwrap();
    for (source, space, event) in before {
        let (again, created) = from_gateway(conn, said(source, "700", &live, space), true)
            .await
            .unwrap();
        assert_eq!((&again["event"], created), (&event, false), "{source}");
    }
    let (_, created) = from_gateway(conn, said("not the same", "700", &live, None), true)
        .await
        .unwrap();
    assert!(created, "one person's message is taken for another's");
}

/// Upstream's edges of what is a command, and of whose confirmation it is.
#[tokio::test]
async fn only_what_upstream_reads_as_a_command_is_one() {
    let (_temp, mut driver) = seeded().await;
    let conn = driver.connection();
    sqlx::query("INSERT INTO persons(id) VALUES(?)")
        .bind(OTHER)
        .execute(&mut *conn)
        .await
        .unwrap();
    sqlx::raw_sql(
        "INSERT INTO accounts(id,platform,namespace,native) VALUES('phone','app','history','1'),
          ('phone-bot','app','history','yuki-app'),('was','qq','history','3');
         INSERT INTO assignments(id,account_id,original_person,kind,status,first_observed) VALUES
          ('phone-human','phone','00000000-0000-4000-8000-000000000088','person','active',1),
          ('phone-self','phone-bot',NULL,'self','active',1);
         INSERT INTO assignments(id,account_id,kind,status,first_observed,ended_at) VALUES('was-self','was','self','ended',1,5);
         INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
          VALUES(2,'scope','mine','private','a','00000000-0000-4000-8000-000000000088','human','self',1,'{}','[]'),
                (3,'scope','theirs','private','a','00000000-0000-4000-8000-000000000089','human','self',1,'{}','[]');
         INSERT INTO own_erasure_previews VALUES(2,'00000000-0000-4000-8000-000000000088','[]'),
          (3,'00000000-0000-4000-8000-000000000089','[]');",
    )
    .execute(&mut *conn)
    .await
    .unwrap();
    let beside = |account: &str, label: &str, said: &str| json!([{"type":"mention","account":account,"native":"2","label":label},{"type":"text","text":said}]);
    let mut app = frame("m9", text("/ai new"));
    (app.account, app.bot_stage) = ("phone".into(), "phone-self".into());
    for (frame, expected, command) in [
        (
            frame("m9", beside("b", "Yuki", " /ai off")),
            "command",
            true,
        ),
        // Somebody else's mention stays in the text, and so does that of an account that was a Bot's before.
        (frame("m9", beside("a", "Alice", " /ai off")), "chat", false),
        (frame("m9", beside("was", "Old", " /ai off")), "chat", false),
        (frame("m9", text("/ai\nnew")), "chat", false),
        (frame("m9", text("/ai\toff")), "chat", false),
        (app, "chat", false),
        // Upstream: "a mention beside it is fine".
        (frame("m9", beside("a", "Alice", "确认 2")), "agree", true),
        (frame("m9", text("确认 2")), "agree", true),
        (frame("m9", text("确认 3")), "other", false),
    ] {
        let reading = read(conn, 9, &frame).await.unwrap();
        let asked = match &reading.ask {
            Ask::Chat => "chat",
            Ask::Command => "command",
            Ask::Other(3) => "other",
            Ask::Forget(Request::Agree(2)) => "agree",
            _ => "something else",
        };
        assert_eq!(
            (asked, reading.command()),
            (expected, command),
            "{}",
            reading.text
        );
        // Unasked in a group, only a confirmation of one's own is taken.
        assert_eq!(triggers(conn, &frame).await.unwrap(), expected == "agree");
    }
    let named = read(conn, 9, &frame("m9", beside("a", "Alice", " /ai off"))).await;
    assert_eq!(named.unwrap().text, "@Alice /ai off");
}

/// The reading an accepted message was routed by is the one Main and a waiting Work find. What is said to Yuki keeps
/// its own turn: the Work takes no message of a private chat, and sees the one whose turn has it.
#[tokio::test]
async fn a_work_that_waits_takes_chat_and_no_command() {
    let (_temp, mut driver) = seeded().await;
    let conn = driver.connection();
    sqlx::raw_sql(
        "INSERT INTO accepted_sources VALUES(1);
         INSERT INTO executions(id,source,original_actor,state)
           VALUES('run',1,'00000000-0000-4000-8000-000000000088','completed');
         INSERT INTO root_budgets(root,max_requests,max_units) VALUES('run',1,10);
         INSERT INTO budget_members VALUES('run','run');
         INSERT INTO activations VALUES('activation','run','{}');
         INSERT INTO model_requests(id,activation,ordinal,root,estimated_input,max_output,
            retry_unbilled,native_tools,request_json)
           VALUES('logical','activation',0,'run',1,1,0,0,'{}');
         INSERT INTO work_nodes(id,root,owner_execution,principal,entry,budget,profile,goal,status,updated)
           VALUES('job','job','run','00000000-0000-4000-8000-000000000088','private','run','{}','wait','active',1);
         INSERT INTO work_waits(id,work,execution,logical,operation,mode,generation,since_event,created,state)
           VALUES('wait','job','run','logical','operation','any',1,1,1,'proposed');
         INSERT INTO work_wait_terms(wait,ordinal,kind) VALUES('wait',0,'conversation');
         INSERT INTO main_turns(execution,conversation,window,ready_after) VALUES('run','private',1,0);",
    )
    .execute(&mut *conn)
    .await
    .unwrap();
    for (said, ask, seen) in [
        ("/ai new", "session", false),
        ("/ai compact", "session", false),
        ("/ai status", "command", false),
        ("繼續", "chat", true),
    ] {
        let frame = frame(said, text(said));
        let (receipt, _) = from_gateway(conn, frame.clone(), true).await.unwrap();
        let event = receipt["event"].as_i64().unwrap();
        assert_eq!(kept(conn, &receipt["event"]).await, ask);
        let stored = reading::of(conn, event, &frame).await.unwrap();
        assert_eq!(
            (stored.session, stored.text.as_str()),
            (ask == "session", said)
        );
        assert!(!crate::work::wait::route_event(conn, event).await.unwrap());
        sqlx::query("INSERT INTO main_inputs(event,execution) VALUES(?,'run')")
            .bind(event)
            .execute(&mut *conn)
            .await
            .unwrap();
        crate::work::wait::deliver(conn, event).await.unwrap();
        let hit: Option<String> = sqlx::query_scalar("SELECT hit FROM work_wait_terms")
            .fetch_one(&mut *conn)
            .await
            .unwrap();
        assert_eq!(hit, seen.then(|| format!("direct:{event}")), "{said}");
    }
}

/// Two switches of one second are two, and each is one through however many Bots it comes.
#[tokio::test]
async fn a_group_switch_said_twice_is_counted_twice() {
    use crate::ingress::group_recovery::Source;
    let (_temp, mut driver) = seeded().await;
    let conn = driver.connection();
    let heard = |bot: &str, native: &str| Switch {
        source: Source {
            namespace: "history".into(),
            group: "700".into(),
            bot: bot.into(),
            stage: "self".into(),
            sender: "1".into(),
            native: native.into(),
            occurred: 1,
            session: 1,
        },
        enable: false,
    };
    for (bot, native, allowed, first) in [
        ("2", "20", true, true),
        ("3", "31", true, false),
        ("2", "21", false, true),
        ("3", "30", false, false),
        ("2", "20", true, false),
    ] {
        assert_eq!(
            switch_within(conn, &heard(bot, native), 100_000, [Some(1), None])
                .await
                .unwrap(),
            json!({"allowed":allowed,"first":first}),
            "{bot} {native}"
        );
    }
    // A group an older entry spells otherwise is the same group to its commands.
    sqlx::raw_sql(
        "DELETE FROM admitted_requests;
         INSERT INTO entries(id,scope,space) VALUES('older','group','0700');
         UPDATE events SET entry_id='older' WHERE id=1;",
    )
    .execute(&mut *conn)
    .await
    .unwrap();
    let limits = [None, Some(1)];
    assert!(within(conn, 1, true, 100_000, limits).await.unwrap());
    let asked = switch_within(conn, &heard("2", "22"), 100_000, limits).await;
    assert_eq!(asked.unwrap(), json!({"allowed":false,"first":true}));
}
