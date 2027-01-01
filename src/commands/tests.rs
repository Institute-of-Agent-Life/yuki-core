//! Rules of the management commands against a store with its real schema.
use super::{catalog, changes, model, wishes};
use crate::{
    Result,
    operator::config::{Authority, authorize},
    runtime::main::admit_human,
    work::management::stop_open,
};
use sqlx::{Connection, SqliteConnection};

pub(crate) const ALICE: &str = "00000000-0000-4000-8000-000000000001";
const BOB: &str = "00000000-0000-4000-8000-000000000002";

/// Alice, an administrator, has a private chat and a group with the Bot. Messages 1 and 3 are plain and 2 is a
/// command between them; the turns of 1 and 3 each left a Work open. A schedule of hers runs in the group.
const SEED: &str = r#"PRAGMA foreign_keys=OFF;
 INSERT INTO persons(id,admin) VALUES('00000000-0000-4000-8000-000000000001',1),('00000000-0000-4000-8000-000000000002',0);
 INSERT INTO accounts(id,platform,namespace,native) VALUES('bot','qq','qq','900'),('alice','qq','qq','901');
 INSERT INTO assignments(id,account_id,original_person,kind,status,first_observed,started_at) VALUES
  ('bot-stage','bot',NULL,'self','active',1,1),
  ('alice-stage','alice','00000000-0000-4000-8000-000000000001','person','active',1,1);
 INSERT INTO assignment_states(stage,at,status) VALUES('bot-stage',1,'active'),('alice-stage',1,'active');
 INSERT INTO entries(id,scope,actor_stage,bot_stage) VALUES('private','private','alice-stage','bot-stage');
 INSERT INTO entries(id,scope,space) VALUES('group','group','["qq","qq","700"]');
 WITH m(id,words) AS(VALUES(1,'first'),(2,'/ai admin session stop'),(3,'later'))
 INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,occurred_at,observed_at,envelope,mentions)
  SELECT id,'fixture',id,'private','alice','00000000-0000-4000-8000-000000000001','alice-stage','bot-stage',id*1000,id*1000,
   json_object('source',cast(id AS TEXT),'account','alice','bot_stage','bot-stage','occurred',id*1000,'observed',id*1000,
    'kind','message','segments',json_array(json_object('type','text','text',words))),'[]' FROM m;
 INSERT INTO accepted_sources(event_id) VALUES(1),(2),(3);
 INSERT INTO executions(id,source,original_actor,state)
  SELECT 'turn-'||id,id,'00000000-0000-4000-8000-000000000001','completed' FROM events;
 INSERT INTO work_nodes(id,root,owner_execution,principal,entry,budget,profile,goal,status,updated)
  SELECT 'work-'||id,'work-'||id,'turn-'||id,'00000000-0000-4000-8000-000000000001','private','work-'||id,'{}','fixture','active',1
  FROM events WHERE id<>2;
 INSERT INTO main_origins(ref,kind,conversation) VALUES('schedule:1','schedule','group'),('work:1','work','private');
 INSERT INTO executions(id,origin,state,source_occurrence) VALUES('due','schedule:1','running',1);
 INSERT INTO executions(id,origin,state,work_id) VALUES('worker','work:1','running','work-1');
 INSERT INTO schedules(id,owner,creator_execution,entry,status) VALUES(1,'00000000-0000-4000-8000-000000000001','turn-1','group','active');
 INSERT INTO schedule_occurrences(id,schedule,version,planned_utc,execution,owner,entry,status,profile)
  VALUES(1,1,1,1,'due','00000000-0000-4000-8000-000000000001','group','running','{}');
 INSERT INTO main_turns(execution,conversation,window,ready_after) VALUES('due','group',1,0);
 INSERT INTO operations(namespace,operation_id,action,target,payload,state) VALUES('due','call','external','yuki','{}','intent');
"#;

/// Run a test on a store of its own, taken away afterwards.
pub(crate) async fn opened(
    name: &str,
    test: impl AsyncFnOnce(&mut SqliteConnection) -> Result<()>,
) {
    let folder = std::env::temp_dir().join(format!("yuki-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&folder);
    std::fs::create_dir_all(&folder).unwrap();
    crate::store::bootstrap(&folder).await.unwrap();
    let file = folder.join("core.sqlite");
    let mut db = SqliteConnection::connect(&format!("sqlite:{}", file.display()))
        .await
        .unwrap();
    sqlx::raw_sql(SEED).execute(&mut db).await.unwrap();
    let done = test(&mut db).await;
    db.close().await.unwrap();
    std::fs::remove_dir_all(&folder).unwrap();
    done.unwrap();
}

async fn status(db: &mut SqliteConnection, work: &str) -> Result<String> {
    Ok(
        sqlx::query_scalar("SELECT status FROM work_nodes WHERE id=?")
            .bind(work)
            .fetch_one(db)
            .await?,
    )
}

/// Beside work-1, of the turn before the message that stops: Bob's, one under it, a finished one and one under
/// that is open again, and Alice's in the group. Under work-1 one finished before.
const OTHERS: &str = "WITH n(id,parent,whose,place,state) AS(VALUES
  ('bob',NULL,2,'private','need_input'),('bob-child','bob',2,'private','active'),
  ('over',NULL,1,'private','completed'),('over-child','over',1,'private','active'),
  ('done-child','work-1',1,'private','completed'),('elsewhere',NULL,1,'group','active'))
 INSERT INTO work_nodes(id,root,parent,owner_execution,principal,entry,budget,profile,goal,status,updated)
  SELECT id,coalesce(parent,id),parent,'turn-1','00000000-0000-4000-8000-00000000000'||whose,place,
   coalesce(parent,id),'{}','fixture',state,1 FROM n;
 INSERT OR IGNORE INTO work_admin_metadata(work) SELECT id FROM work_nodes;";

/// A Work's id, status, reason and revision.
type Seen = (String, String, String, i64);

#[tokio::test]
async fn a_boundary_ends_everything_that_was_open_in_the_conversation_when_it_came() {
    opened("stop-limit", async |db| {
        sqlx::raw_sql(OTHERS).execute(&mut *db).await?;
        let state = "SELECT w.id,w.status,coalesce(m.reason,''),r.revision FROM work_nodes w
          JOIN personal_work_revisions r ON r.work=w.id JOIN work_admin_metadata m ON m.work=w.id ORDER BY w.id";
        let before: Vec<Seen> =
            sqlx::query_as(state).fetch_all(&mut *db).await?;
        assert_eq!(stop_open(db, "private", Some(2), "stop").await?, 4);
        let after: Vec<Seen> =
            sqlx::query_as(state).fetch_all(&mut *db).await?;
        for (was, is) in before.into_iter().zip(&after) {
            let ended = ["work-1", "bob", "bob-child", "over-child"].contains(&was.0.as_str());
            let expected: Seen = if ended {
                (was.0, "cancelled".into(), "hard_boundary".into(), was.3 + 1)
            } else {
                was
            };
            assert_eq!(*is, expected);
        }
        let run: (String, bool) =
            sqlx::query_as("SELECT state,cancelled FROM executions WHERE id='due'")
                .fetch_one(&mut *db)
                .await?;
        assert_eq!(run, ("running".into(), false));
        assert_eq!(stop_open(db, "private", Some(2), "stop").await?, 0);
        Ok(())
    })
    .await;
}

#[tokio::test]
async fn a_schedule_acts_with_the_rights_its_owner_has_now() {
    opened("schedule-rights", async |db| {
        let call = Authority::Tool {
            execution: "due".into(),
            operation: "call".into(),
        };
        let right = "control.memory.rebuild";
        let actor = authorize(db, None, &call, right).await?;
        assert_eq!(actor.source_person.as_deref(), Some(ALICE));
        sqlx::query("UPDATE persons SET admin=0")
            .execute(&mut *db)
            .await?;
        assert!(authorize(db, None, &call, right).await.is_err());
        Ok(())
    })
    .await;
}

/// A grant of Alice's computer to Bob, withdrawn since.
async fn granted(db: &mut SqliteConnection, id: &str, revoked: i64) -> Result<()> {
    sqlx::query("INSERT INTO personal_computer_grants VALUES(?,'pc',?,?,'files',1,?)")
        .bind(id)
        .bind(ALICE)
        .bind(BOB)
        .bind(revoked)
        .execute(db)
        .await?;
    Ok(())
}

#[tokio::test]
async fn a_revocation_is_not_undone_once_the_same_was_granted_again() {
    opened("later-grant", async |db| {
        granted(db, "z-first", 2).await?;
        let back = changes::grant(db, "computer", false, "z-first").await?;
        assert_eq!(back.line, format!("computer grant pc {BOB} files"));
        // The later one was withdrawn as well: what was wanted last is that there is none.
        granted(db, "a-second", 3).await?;
        assert!(
            changes::grant(db, "computer", false, "z-first")
                .await
                .is_err()
        );
        assert!(
            changes::grant(db, "computer", false, "a-second")
                .await
                .is_ok()
        );
        Ok(())
    })
    .await;
}

/// Ask for something in the turn of message 3, as the tool does, and end the turn.
async fn wished(db: &mut SqliteConnection, call: &str, line: &str) -> Result<i64> {
    let who = model::caller(db, "turn-3", call).await?;
    let found = catalog::parse(line).unwrap();
    let said = wishes::make(db, &who, &found).await?;
    assert!(said.starts_with("本轮说完后将"));
    // The call run again is the same wish.
    assert_eq!(wishes::make(db, &who, &found).await?, said);
    Ok(
        sqlx::query_scalar("SELECT id FROM session_wishes WHERE call=?")
            .bind(call)
            .fetch_one(db)
            .await?,
    )
}

async fn number(db: &mut SqliteConnection, sql: &'static str) -> Result<i64> {
    Ok(sqlx::query_scalar(sql).fetch_one(db).await?)
}

const GENERATION: &str = "SELECT generation FROM main_windows WHERE conversation='private'";
const TURN: &str = "INSERT INTO main_windows(conversation,generation) VALUES('private',1);
 INSERT INTO main_turns(execution,conversation,window,ready_after) VALUES('turn-3','private',1,0);";

#[tokio::test]
async fn a_new_session_starts_once_for_a_turn_that_completed() {
    opened("session-wish", async |db| {
        sqlx::raw_sql(TURN).execute(&mut *db).await?;
        let new = wished(db, "new", "session new").await?;
        assert_eq!(number(db, GENERATION).await?, 1);
        let stop = wished(db, "stop", "session stop").await?;
        wishes::apply(db, new, None).await?;
        wishes::apply(db, new, None).await?;
        assert_eq!(number(db, GENERATION).await?, 2);
        assert_eq!(
            number(db, "SELECT event FROM session_starts WHERE generation=2").await?,
            3
        );
        assert_eq!(
            number(
                db,
                "SELECT count(*) FROM chat_changes WHERE command='session new'"
            )
            .await?,
            1
        );
        // The Work of the session that ended went with it, and what the asking turn accepted too.
        assert_eq!(status(db, "work-1").await?, "cancelled");
        assert_eq!(status(db, "work-3").await?, "cancelled");
        // It was asked in the session that is over by now.
        wishes::apply(db, stop, None).await?;
        assert_eq!(
            number(
                db,
                "SELECT count(*) FROM session_wishes WHERE state='dropped'"
            )
            .await?,
            1
        );
        Ok(())
    })
    .await;
}

#[tokio::test]
async fn a_turn_that_did_not_complete_leaves_its_session_alone() {
    opened("session-wish-held", async |db| {
        sqlx::raw_sql(TURN).execute(&mut *db).await?;
        let new = wished(db, "new", "session new").await?;
        sqlx::query("UPDATE executions SET state='held' WHERE id='turn-3'")
            .execute(&mut *db)
            .await?;
        wishes::apply(db, new, None).await?;
        assert_eq!(number(db, GENERATION).await?, 1);
        Ok(())
    })
    .await;
}

#[tokio::test]
async fn a_group_session_is_reset_by_one_who_still_is_an_administrator() {
    opened("session-wish-group", async |db| {
        sqlx::raw_sql(TURN).execute(&mut *db).await?;
        sqlx::query(r#"UPDATE entries SET scope='group',actor_stage=NULL,bot_stage=NULL,space='["qq","qq","701"]' WHERE id='private'"#)
            .execute(&mut *db)
            .await?;
        let first = wished(db, "first", "session new").await?;
        let second = wished(db, "second", "session new").await?;
        sqlx::query("UPDATE persons SET admin=0")
            .execute(&mut *db)
            .await?;
        wishes::apply(db, first, None).await?;
        assert_eq!(number(db, GENERATION).await?, 1);
        sqlx::query("UPDATE persons SET admin=1")
            .execute(&mut *db)
            .await?;
        wishes::apply(db, second, None).await?;
        assert_eq!(number(db, GENERATION).await?, 2);
        Ok(())
    })
    .await;
}

/// Said while the turn of message 3 ran: message 4 waits in a turn with message 1, and message 5 in one of its own.
const LATER: &str = "INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,occurred_at,observed_at,envelope,mentions)
  SELECT n.value,source_scope,n.value,entry_id,account_id,raw_actor,actor_stage,bot_stage,n.value*1000,n.value*1000,
   json_set(envelope,'$.source',cast(n.value AS TEXT)),mentions FROM events,json_each('[4,5]') n WHERE events.id=3;
 INSERT INTO accepted_sources(event_id) VALUES(4),(5);
 INSERT INTO executions(id,source,original_actor,state) VALUES('mixed',1,'00000000-0000-4000-8000-000000000001','pending'),
  ('whole',5,'00000000-0000-4000-8000-000000000001','pending');
 INSERT INTO main_turns(execution,conversation,window,ready_after) VALUES('mixed','private',1,0),('whole','private',1,0);
 INSERT INTO main_inputs(event,execution) VALUES(1,'mixed'),(4,'mixed'),(5,'whole');
 INSERT INTO main_dependencies(event,execution) VALUES(1,'mixed'),(4,'mixed'),(5,'whole');";

async fn turns(db: &mut SqliteConnection) -> Result<Vec<(i64, i64, bool)>> {
    Ok(sqlx::query_as(
        "SELECT x.source,t.window,x.cancelled FROM executions x JOIN main_turns t ON t.execution=x.id
         WHERE x.source<>3 ORDER BY x.source",
    )
    .fetch_all(db)
    .await?)
}

fn head() -> crate::runtime::main::Config {
    serde_json::from_value(
        serde_json::json!({"endpoint":"http://127.0.0.1:9/v1/chat/completions","model":"fixture",
        "name":"Yuki","merge_ms":0,"root_slots":4,"max_input_units":100000,"max_output":128}),
    )
    .unwrap()
}

#[tokio::test]
async fn a_turn_not_started_is_split_where_the_new_session_starts() {
    opened("session-wish-turns", async |db| {
        sqlx::raw_sql("DELETE FROM work_nodes; DELETE FROM executions WHERE id='turn-1'")
            .execute(&mut *db)
            .await?;
        sqlx::raw_sql(TURN).execute(&mut *db).await?;
        sqlx::raw_sql(LATER).execute(&mut *db).await?;
        let new = wished(db, "new", "session new").await?;
        wishes::apply(db, new, None).await?;
        assert_eq!(turns(db).await?, [(1, 1, true), (5, 2, false)]);
        for kept in [
            "SELECT group_concat(event) FROM main_inputs WHERE execution='mixed'",
            "SELECT group_concat(event) FROM main_dependencies WHERE execution='mixed'",
        ] {
            let kept: String = sqlx::query_scalar(kept).fetch_one(&mut *db).await?;
            assert_eq!(kept, "1");
        }
        // What came after is admitted again, in the new session and on its own.
        let ready: Vec<i64> = sqlx::query_scalar(crate::runtime::main::ADMISSIBLE)
            .bind(0)
            .fetch_all(&mut *db)
            .await?;
        assert_eq!(ready, [4]);
        admit_human(db, &head(), 4, 10).await?;
        assert_eq!(
            turns(db).await?,
            [(1, 1, true), (4, 2, false), (5, 2, false)]
        );
        Ok(())
    })
    .await;
}

#[tokio::test]
async fn a_wish_ends_with_the_rights_of_its_turn_and_outlives_a_few_failures() {
    opened("session-wish-ends", async |db| {
        sqlx::raw_sql(TURN).execute(&mut *db).await?;
        let waits = "SELECT count(*) FROM session_wishes WHERE state='waiting'";
        let failing = wished(db, "failing", "session new").await?;
        for _ in 0..4 {
            wishes::apply(db, failing, Some("busy")).await?;
        }
        assert_eq!(number(db, waits).await?, 1);
        wishes::apply(db, failing, Some("busy")).await?;
        assert_eq!(number(db, waits).await?, 0);
        // The Bot's account has been taken from this conversation since the turn ended.
        let refused = wished(db, "refused", "session new").await?;
        sqlx::query("UPDATE assignments SET status='disabled' WHERE id='bot-stage'")
            .execute(&mut *db)
            .await?;
        wishes::apply(db, refused, None).await?;
        assert_eq!(
            number(
                db,
                "SELECT count(*) FROM session_wishes WHERE state='dropped' AND reason<>''"
            )
            .await?,
            2
        );
        assert_eq!(number(db, GENERATION).await?, 1);
        Ok(())
    })
    .await;
}

#[tokio::test]
async fn the_work_the_host_makes_of_a_private_message_keeps_its_person() {
    opened("host-work-person", async |db| {
        sqlx::raw_sql(
            "INSERT INTO work_accept_sources(event,work,admission) VALUES(3,'work-3','host');
             INSERT INTO work_runs(execution,work,occurrence,kind) VALUES('turn-3','work-3','3','start');
             UPDATE executions SET work_id='work-3' WHERE id='turn-3';",
        )
        .execute(&mut *db)
        .await?;
        let person = model::person(db, "turn-3").await?.unwrap();
        assert_eq!((person.id.as_str(), person.admin), (ALICE, true));
        assert_eq!(model::caller(db, "turn-3", "call").await?.event, 3);
        for other in [
            // The model accepted it, another turn owns it, or it is under another Work.
            "UPDATE work_accept_sources SET admission='model'",
            "UPDATE work_nodes SET owner_execution='turn-1' WHERE id='work-3'",
            "UPDATE work_nodes SET parent='work-1' WHERE id='work-3'",
        ] {
            sqlx::raw_sql("SAVEPOINT was").execute(&mut *db).await?;
            sqlx::query(other).execute(&mut *db).await?;
            assert!(model::person(db, "turn-3").await?.is_none(), "{other}");
            sqlx::raw_sql("ROLLBACK TO was; RELEASE was")
                .execute(&mut *db)
                .await?;
        }
        // A later run of the same Work.
        sqlx::raw_sql("INSERT INTO work_runs(execution,work,occurrence,kind) VALUES('worker','work-3','4','resume')")
            .execute(&mut *db)
            .await?;
        assert!(model::person(db, "worker").await?.is_none());
        Ok(())
    })
    .await;
}

/// Message 2 stops the conversation and nobody has carried it out yet. Message 3 is an ordinary one, and message 4 is
/// `/ai new`. None has a turn.
async fn stopping(db: &mut SqliteConnection) -> Result<()> {
    sqlx::raw_sql(
        "DELETE FROM work_nodes; DELETE FROM executions WHERE id IN('turn-1','turn-3');
         INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,occurred_at,observed_at,envelope,mentions)
          SELECT 4,source_scope,4,entry_id,account_id,raw_actor,actor_stage,bot_stage,4000,4000,
           json_set(envelope,'$.source','4','$.segments[0].text','/ai new'),mentions FROM events WHERE id=3;
         INSERT INTO accepted_sources(event_id) VALUES(4);",
    )
    .execute(&mut *db)
    .await?;
    super::route(db, 2, "/ai admin session stop").await
}

const HELD: &str = "SELECT count(*) FROM executions WHERE source=1 AND state='held' AND cancelled";

#[tokio::test]
async fn a_stop_bounds_messages_once_it_is_done() {
    opened("stop-order", async |db| {
        stopping(db).await?;
        for event in [3, 4] {
            admit_human(db, &head(), event, 10).await?;
        }
        assert_eq!(
            number(db, "SELECT count(*) FROM executions WHERE source>2").await?,
            0
        );
        assert_eq!(number(db, "SELECT count(*) FROM main_controls").await?, 0);
        super::apply(db, &super::Change::Perform(2)).await?;
        for event in [1, 3, 4] {
            admit_human(db, &head(), event, 10).await?;
        }
        assert_eq!(number(db, HELD).await?, 1);
        // Message 3 had its turn in the session that `/ai new` ended after it.
        // The unrelated group schedule has an origin and no source message.
        let turns: Vec<(String, Option<i64>, i64, bool)> = sqlx::query_as(
            "SELECT t.conversation,x.source,t.window,x.cancelled FROM main_turns t
             JOIN executions x ON x.id=t.execution ORDER BY t.conversation",
        )
        .fetch_all(&mut *db)
        .await?;
        assert_eq!(
            turns,
            [
                ("group".to_owned(), None, 1, false),
                ("private".to_owned(), Some(3), 1, true),
            ]
        );
        assert_eq!(number(db, GENERATION).await?, 2);
        Ok(())
    })
    .await;
}

#[tokio::test]
async fn a_stop_that_did_nothing_bounds_nothing() {
    opened("stop-refused", async |db| {
        stopping(db).await?;
        super::apply(db, &super::Change::Abandon(2)).await?;
        for event in [1, 3] {
            admit_human(db, &head(), event, 10).await?;
        }
        assert_eq!(number(db, HELD).await?, 0);
        assert_eq!(
            number(db, "SELECT count(*) FROM main_inputs WHERE event IN(1,3)").await?,
            2
        );
        Ok(())
    })
    .await;
}

#[tokio::test]
async fn messages_behind_a_stop_leave_room_for_the_other_conversations() {
    opened("stop-room", async |db| {
        stopping(db).await?;
        sqlx::raw_sql(
            "INSERT INTO entries(id,scope,actor_stage,bot_stage,topic) VALUES('other','private','alice-stage','bot-stage','7');
             WITH RECURSIVE n(value) AS(SELECT 10 UNION ALL SELECT value+1 FROM n WHERE value<100)
             INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,occurred_at,observed_at,envelope,mentions)
              SELECT n.value,source_scope,n.value,CASE WHEN n.value=100 THEN 'other' ELSE entry_id END,account_id,raw_actor,actor_stage,
               bot_stage,n.value*1000,n.value*1000,envelope,mentions FROM events,n WHERE id=3;
             INSERT INTO accepted_sources(event_id) SELECT id FROM events WHERE id>=10;",
        )
        .execute(&mut *db)
        .await?;
        let ready: Vec<i64> = sqlx::query_scalar(crate::runtime::main::ADMISSIBLE)
            .bind(0)
            .fetch_all(&mut *db)
            .await?;
        assert_eq!(ready, [1, 100]);
        Ok(())
    })
    .await;
}

#[tokio::test]
async fn a_boundary_tells_each_of_several_observations_on_its_own() {
    opened("stop-observed", async |db| {
        sqlx::raw_sql(
            "INSERT INTO work_nodes(id,root,owner_execution,principal,entry,budget,profile,goal,status,updated)
              SELECT 'also','also',owner_execution,principal,entry,'also',profile,goal,status,updated FROM work_nodes WHERE id='work-1';
             INSERT OR IGNORE INTO work_admin_metadata(work) VALUES('also');
             INSERT INTO work_delegations(work,plugin,device,agent,relationship,notify_turn_end,turn,state,created)
              SELECT id,'agents','pc','coder','observe',0,'watch-'||id,'running',1 FROM work_nodes WHERE id IN('work-1','also');
             INSERT INTO work_native_controls(key,work,execution,turn,revision,intent,body,state,created)
              SELECT turn,work,'turn-1',turn,'1','watch','{}','settled',1 FROM work_delegations;",
        )
        .execute(&mut *db)
        .await?;
        assert_eq!(stop_open(db, "private", Some(2), "stop").await?, 2);
        assert_eq!(
            number(db, "SELECT count(DISTINCT work) FROM work_native_controls WHERE intent='detach'").await?,
            2
        );
        Ok(())
    })
    .await;
}

#[tokio::test]
async fn a_typed_session_stop_takes_no_arguments() {
    opened("session-stop-usage", async |db| {
        let who = model::caller(db, "turn-3", "call").await?;
        let plan = |line: &str| super::plan(line, &who);
        assert!(matches!(plan("admin session stop"), super::Plan::Own("stop", _)));
        assert!(matches!(plan("admin session stop now"), super::Plan::Say(text) if text.starts_with("用法：")));
        Ok(())
    })
    .await;
}

#[tokio::test]
async fn one_message_asks_for_one_rebuild_of_the_vectors() {
    use crate::memory::embedding::Task;
    opened("one-rebuild", async |db| {
        let mut asked = Vec::new();
        for (turn, call) in [("turn-3", "one"), ("turn-3", "two"), ("turn-1", "one")] {
            let who = model::caller(db, turn, call).await?;
            asked.push(
                [Task::Rebuild, Task::Purge].map(|task| super::run::vectors_request(&who, &task)),
            );
        }
        assert_eq!(asked[0][0], asked[1][0]);
        assert_ne!(asked[0][0], asked[2][0]);
        assert_ne!(asked[0][1], asked[1][1]);
        Ok(())
    })
    .await;
}
