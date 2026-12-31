//! What an upgrade brings about somebody already forgotten here, against a store with its real schema.
use super::{arrive, derived, text::MARKER};
use crate::{Result, ingress::admit::Frame};
use serde_json::{Value, json};
use sqlx::{Connection, SqliteConnection};

const ALICE: &str = "00000000-0000-4000-8000-000000000001";
const BOB: &str = "00000000-0000-4000-8000-000000000002";

/// Alice wrote in a group, and Bob, who had the number 1002, was forgotten before any of it was brought here.
const PEOPLE: &str = "INSERT INTO persons(id,enabled) VALUES('00000000-0000-4000-8000-000000000001',1),('00000000-0000-4000-8000-000000000002',0);
 INSERT INTO accounts(id,platform,namespace,native) VALUES('bot','qq','qq','900'),('alice','qq','qq','901'),('bob','qq','qq','1002');
 INSERT INTO assignments(id,account_id,original_person,kind,status,first_observed,started_at,ended_at) VALUES
  ('bot-stage','bot',NULL,'self','active',1,1,NULL),
  ('alice-stage','alice','00000000-0000-4000-8000-000000000001','person','active',1,1,NULL),
  ('bob-stage','bob','00000000-0000-4000-8000-000000000002','person','ended',1,1,9000);
 INSERT INTO entries(id,scope,space) VALUES('group','group','[\"qq\",\"qq\",\"700\"]');
 INSERT INTO source_erasure_requests(watermark,erase_key,subject,sources) VALUES(1,'forget-bob','00000000-0000-4000-8000-000000000002','[]');
 INSERT INTO person_forgets(watermark,requested,members)
  VALUES(1,'00000000-0000-4000-8000-000000000002','[\"00000000-0000-4000-8000-000000000002\"]');
 INSERT INTO forgotten_people(person,watermark) VALUES('00000000-0000-4000-8000-000000000002',1);
 INSERT INTO main_origins(ref,kind,conversation) VALUES('python-upgrade:memory:1','child','group'),('python-upgrade:sent:2','child','group');
 INSERT INTO executions(id,origin,state) VALUES('memory-run','python-upgrade:memory:1','completed'),('sent-run','python-upgrade:sent:2','completed');
 INSERT INTO operations(namespace,operation_id,action,target,payload,state,result) VALUES('sent-run','python','external','send','{}','confirmed','{}');";

fn frame() -> Frame {
    serde_json::from_value(json!({
        "source":"9001","account":"alice","bot_stage":"bot-stage","space":"[\"qq\",\"qq\",\"700\"]",
        "occurred":1000,"observed":1000,"kind":"message","text":"@1002 问 1002 好",
        "segments":[{"type":"mention","native":"1002","label":"Bob"},{"type":"text","text":" 问 1002 好"}]
    }))
    .unwrap()
}

async fn fact(db: &mut SqliteConnection, id: &str) -> Result<()> {
    sqlx::query("INSERT INTO memory_facts(id,kind,person,visibility,fact_key,created_execution,status) VALUES(?,'person',?,'subject',?,'memory-run','active')")
        .bind(id).bind(ALICE).bind(id).execute(&mut *db).await?;
    sqlx::query("INSERT INTO memory_versions(fact,revision,body,execution) VALUES(?,1,'和 1002 要好','memory-run')")
        .bind(id).execute(&mut *db).await?;
    sqlx::query("INSERT INTO memory_evidence(fact,kind,source_key,source_version,entry,author,event,quote) VALUES(?,'event','1','imported','group',?,1,'问 1002')")
        .bind(id).bind(ALICE).execute(db).await?;
    Ok(())
}

async fn texts(db: &mut SqliteConnection) -> Result<Vec<String>> {
    Ok(sqlx::query_scalar(
        "SELECT envelope||mentions FROM events UNION ALL SELECT body FROM social_outbound
         UNION ALL SELECT body FROM memory_versions UNION ALL SELECT quote FROM memory_evidence
         UNION ALL SELECT mentions||stages FROM mention_cleanups",
    )
    .fetch_all(db)
    .await?)
}

async fn fenced(db: &mut SqliteConnection) -> Result<i64> {
    Ok(
        sqlx::query_scalar("SELECT count(*) FROM participation_mention_redactions")
            .fetch_one(db)
            .await?,
    )
}

async fn imported(db: &mut SqliteConnection) -> Result<()> {
    sqlx::raw_sql(PEOPLE).execute(&mut *db).await?;
    let mentions = json!([{"position":0,"native":"1002","label":"Bob","account":null,"assignment":null,
        "original":null,"text_start":null,"text_end":null}]);
    let arrival = arrive(db, &frame(), &mentions).await?.unwrap();
    for (id, kind, actor) in [(1, "message", Some(ALICE)), (2, "echo", None)] {
        let mut envelope = serde_json::to_value(frame())?;
        envelope["kind"] = json!(kind);
        let (account, stage) = if actor.is_some() {
            ("alice", "alice-stage")
        } else {
            ("bot", "bot-stage")
        };
        sqlx::query("INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,occurred_at,observed_at,envelope,mentions)
             VALUES(?,'python',?,'group',?,?,?,'bot-stage',1000,1000,?,?)")
            .bind(id).bind(id.to_string()).bind(account).bind(actor).bind(stage)
            .bind(envelope.to_string()).bind(mentions.to_string()).execute(&mut *db).await?;
    }
    sqlx::query("INSERT INTO social_outbound(stage,entry,locator,namespace,child,original_actor,body,echo_event,observed_at)
         VALUES('bot-stage','group','9002','sent-run','python',?,?,2,1000)")
        .bind(ALICE)
        .bind(json!({"message":[{"type":"text","data":{"text":"@1002 问 1002 好"}}]}).to_string())
        .execute(&mut *db)
        .await?;
    fact(db, "first").await?;

    crate::privacy::scrub_imported(db).await?;
    let (envelope, column): (String, String) =
        sqlx::query_as("SELECT envelope,mentions FROM events WHERE id=1")
            .fetch_one(&mut *db)
            .await?;
    assert!(serde_json::from_str::<Frame>(&envelope)? == arrival.frame);
    assert_eq!(serde_json::from_str::<Value>(&column)?, arrival.mentions);
    let clean = texts(db).await?;
    assert!(
        clean
            .iter()
            .all(|text| !text.contains("1002") && !text.contains(BOB))
    );
    let sent: String = sqlx::query_scalar("SELECT body FROM social_outbound")
        .fetch_one(&mut *db)
        .await?;
    assert!(sent.contains(&format!("@{MARKER} 问 {MARKER} 好")));
    assert_eq!(fenced(db).await?, 0);

    // A turn has read the clean message by the time of a second run, which has nothing to take from it.
    sqlx::raw_sql(
        "INSERT INTO accepted_sources(event_id) VALUES(1);
         INSERT INTO executions(id,source,original_actor,state) VALUES('turn',1,'00000000-0000-4000-8000-000000000001','completed')",
    )
    .execute(&mut *db)
    .await?;
    crate::privacy::scrub_imported(db).await?;
    assert_eq!(texts(db).await?, clean);
    assert_eq!(fenced(db).await?, 0);

    // A memory brought later still quotes the message as it once was.
    fact(db, "second").await?;
    crate::privacy::scrub_imported(db).await?;
    assert!(texts(db).await?.iter().all(|text| !text.contains("1002")));
    assert_eq!(fenced(db).await?, 0);
    let unread: i64 = sqlx::query_scalar("SELECT count(*) FROM memory_distill_unread")
        .fetch_one(db)
        .await?;
    assert_eq!(unread, 0);
    Ok(())
}

#[tokio::test]
async fn an_imported_message_ends_as_one_that_arrived_and_a_second_run_changes_nothing() {
    let folder =
        std::env::temp_dir().join(format!("yuki-imported-mentions-{}", std::process::id()));
    std::fs::create_dir_all(&folder).unwrap();
    crate::store::bootstrap(&folder).await.unwrap();
    let file = folder.join("core.sqlite");
    let mut db = SqliteConnection::connect(&format!("sqlite:{}", file.display()))
        .await
        .unwrap();
    let done = imported(&mut db).await;
    db.close().await.unwrap();
    std::fs::remove_dir_all(&folder).unwrap();
    done.unwrap();
}

const READERS: &str = "INSERT INTO history_items(id,entry,outbound,kind) VALUES(1,'group',7,'outbound'),(2,'group',8,'outbound');
 INSERT INTO history_public_rows(execution,operation,event,item) VALUES('drew','read',1,1),('other','read',1,2);
 INSERT INTO drawings(id,execution,operation,logical,state,result) VALUES('a','drew','draw','la','failed','{}'),
  ('b','told','draw','lb','failed','{}'),('c','other','draw','lc','failed','{}');
 INSERT INTO drawing_views(execution,operation,run) VALUES('told','look','a'),('next','look','b'),('apart','look','c');";

#[tokio::test]
async fn who_was_told_of_a_drawing_read_what_it_was_made_from() -> Result<()> {
    let data = std::env::temp_dir().join(format!("yuki-drawing-readers-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&data);
    std::fs::create_dir_all(&data)?;
    crate::store::bootstrap(&data).await?;
    let options = sqlx::sqlite::SqliteConnectOptions::new()
        .filename(data.join("core.sqlite"))
        .foreign_keys(false);
    let mut db = SqliteConnection::connect_with(&options).await?;
    // `drew` read Yuki's own message through a page of history, `told` was shown its drawing and drew another, which
    // `next` was shown. `apart` was shown a drawing of nobody who read the message.
    sqlx::raw_sql(READERS).execute(&mut db).await?;
    let readers = derived::readers(&mut db, "[]", "[7]").await?;
    assert_eq!(
        readers.into_iter().collect::<Vec<_>>(),
        ["drew", "next", "told"]
    );
    Ok(())
}
