use super::*;
use chrono::TimeZone;

#[test]
fn a_slot_is_the_latest_reached_hour_of_its_zone() {
    let at = |hour, minute| Utc.with_ymd_and_hms(2026, 3, 2, hour, minute, 0).unwrap();
    let night = |now| slot(now, "Asia/Shanghai", &[5]).unwrap();
    // 05:00 in Shanghai is 21:00 UTC of the day before.
    assert_eq!(night(at(20, 59)), "2026-03-02:05");
    assert_eq!(night(at(21, 0)), "2026-03-03:05");
    let cycle = |now| slot(now, "UTC", &[20, 4, 12]).unwrap();
    assert_eq!(cycle(at(3, 0)), "2026-03-01:20");
    assert_eq!(cycle(at(4, 0)), "2026-03-02:04");
    assert_eq!(cycle(at(19, 59)), "2026-03-02:12");
}

fn row(number: i64, text: &str, vector: Option<&[f32]>) -> Compared {
    let bytes: Option<Vec<u8>> =
        vector.map(|values| values.iter().flat_map(|v| v.to_le_bytes()).collect());
    Compared {
        number,
        changed: true,
        tried: None,
        text: text.into(),
        vector: bytes.and_then(|bytes| normalized(&bytes)),
    }
}

#[test]
fn closeness_is_the_cosine_of_vectors_and_the_words_without_them() {
    let rows = [
        row(1, "a", Some(&[2.0, 0.0])),
        row(2, "b", Some(&[1.0, 1.0])),
        row(3, "c", Some(&[0.0, 5.0])),
    ];
    let near: Vec<(i64, i64)> = neighbors(&rows, 0.7).iter().map(|p| (p.0, p.1)).collect();
    assert_eq!(near, [(1, 2), (2, 3)]);
    let rows = [
        row(1, "likes green tea in the morning", None),
        row(2, "likes green tea in the evening", None),
        row(3, "owns a bicycle", None),
    ];
    let near = neighbors(&rows, 0.7);
    assert!(near.iter().any(|p| (p.0, p.1) == (1, 2)));
    assert!(near.iter().all(|p| p.0 < p.1));
    assert!(normalized(&[0; 8]).is_none());
}

#[test]
fn a_page_ends_at_a_partition_and_names_the_last_one_shown() {
    let part = |key: &str, from: i64, count: i64| Partition {
        key: key.into(),
        rows: (from..from + count)
            .map(|n| row(n, "", Some(&[1.0, n as f32])))
            .collect(),
    };
    let parts = [part("a", 1, 150), part("b", 500, 150), part("c", 1000, 2)];
    let first = page(&parts);
    let shown = first["partitions"].as_array().unwrap();
    assert_eq!(first["next"], shown[shown.len() - 1]["key"]);
    assert!(shown.len() < 3);
    assert!(page(&parts[2..])["next"].is_null());
}

const PLACE: Place<'static> = Place {
    name: "Yuki",
    zone: "Asia/Shanghai",
    vectors: None,
};
const WHO: &str = "00000000-0000-4000-8000-000000000088";

async fn run_sql(db: &mut SqliteConnection, sql: &str) {
    sqlx::raw_sql(sql).execute(db).await.unwrap();
}
async fn number(db: &mut SqliteConnection, fact: &str) -> i64 {
    sqlx::query_scalar("SELECT number FROM memory_facts WHERE id=?")
        .bind(fact)
        .fetch_one(db)
        .await
        .unwrap()
}
async fn states(db: &mut SqliteConnection) -> Vec<String> {
    sqlx::query_scalar("SELECT DISTINCT state FROM memory_upkeep_sent ORDER BY state")
        .fetch_all(db)
        .await
        .unwrap()
}
/// A run asked for by hand, with nothing in it yet.
async fn started(db: &mut SqliteConnection, run: &str, event: i64) {
    sqlx::query("INSERT INTO memory_upkeep_runs(id,plugin,kind,event,state,phase) VALUES(?,'memory','dream',?,'running','organize')")
        .bind(run).bind(event).execute(db).await.unwrap();
}
/// Ask about one group in a run and let its request leave. The item.
async fn sent_out(db: &mut SqliteConnection, run: &str, group: Vec<i64>, call: &str) -> String {
    let id = written(db, run, group, call).await;
    current(db, call).await.unwrap();
    leaving(db, call).await.unwrap();
    id
}
/// The same with nothing sent yet.
async fn written(db: &mut SqliteConnection, run: &str, group: Vec<i64>, call: &str) -> String {
    queue(db, "memory", run, &[group], &[]).await.unwrap();
    let Claim::New(id, prepared) = claim(db, "memory", run, &PLACE).await.unwrap() else {
        panic!("a group is due")
    };
    sqlx::query("INSERT INTO main_origins(ref,kind,conversation) VALUES(?1,'plugin','private')")
        .bind(call)
        .execute(&mut *db)
        .await
        .unwrap();
    sqlx::query("INSERT INTO executions(id,origin,state) VALUES(?1,?1,'running')")
        .bind(call)
        .execute(&mut *db)
        .await
        .unwrap();
    bind(db, call, &prepared).await.unwrap();
    opened(db, "memory", &id, call, &prepared).await.unwrap();
    id
}
async fn offered(db: &mut SqliteConnection, run: &str) -> Vec<i64> {
    let found = partitions(db, "memory", run, "", None).await.unwrap();
    let mut facts: Vec<i64> = found
        .iter()
        .flat_map(|p| p.rows.iter().map(|r| r.number))
        .collect();
    facts.sort_unstable();
    facts
}
async fn finished(db: &mut SqliteConnection, run: &str) {
    sqlx::query("UPDATE memory_upkeep_runs SET state='completed',completed_at='now' WHERE id=?")
        .bind(run)
        .execute(db)
        .await
        .unwrap();
}

/// What is out is in no other run, whatever became of its own. The answer that comes late is taken note of and changes
/// nothing, and until its run applies it or is over for good nobody buys it again; one nobody knows of bars it for good,
/// and only a certain refusal frees it.
#[tokio::test]
async fn a_cancelled_request_is_never_sent_again_and_still_settled() {
    let mut tea = crate::store::tests::Tea::new().await;
    let db = tea.conn();
    let (one, two, here) = (
        number(db, "one").await,
        number(db, "two").await,
        number(db, "here").await,
    );
    run_sql(db, "INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
        SELECT 2,source_scope,'again',entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions FROM events WHERE id=1").await;
    started(db, "first", 1).await;
    let item = sent_out(db, "first", vec![one, two], "call").await;
    manual::cancel(db, "first").await.unwrap();
    started(db, "second", 2).await;
    assert_eq!(offered(db, "second").await, [here]);
    let waiting = late(db, "memory").await.unwrap();
    assert_eq!(waiting.as_slice(), std::slice::from_ref(&item));
    // Nobody knows yet: it goes on waiting, and goes on barring.
    settle(db, "memory", &item, Reply::Failed("not_sent"))
        .await
        .unwrap();
    assert_eq!(states(db).await, ["out"]);
    let merge = json!({"actions":[{"operation":"merge","source_refs":["memory_1","memory_2"],"anchor_ref":"memory_2"}]});
    let (after, repair) = settle(db, "memory", &item, Reply::Value(merge))
        .await
        .unwrap();
    assert_eq!((after.state.as_str(), repair), ("open", false));
    assert_eq!(states(db).await, ["answered"]);
    assert!(late(db, "memory").await.unwrap().is_empty());
    let changed: i64 = sqlx::query_scalar("SELECT count(*) FROM memory_upkeep_operations")
        .fetch_one(&mut *db)
        .await
        .unwrap();
    assert_eq!(changed, 0);
    // The first run may go on and use the answer it paid for.
    assert_eq!(offered(db, "second").await, [here]);
    run_sql(db, "UPDATE memory_upkeep_sent SET state='out'").await;
    refused(db, &item).await.unwrap();
    assert_eq!(offered(db, "second").await, [one, two, here]);
    run_sql(db, "UPDATE memory_upkeep_sent SET state='out'").await;
    let (after, _) = settle(db, "memory", &item, Reply::Failed(UNKNOWN))
        .await
        .unwrap();
    assert_eq!(after.reason.as_deref(), Some(UNKNOWN));
    assert_eq!(states(db).await, ["unknown"]);
    assert_eq!(offered(db, "second").await, [here]);
    // The record holds no text and outlives what it is about.
    run_sql(db, "UPDATE memory_facts SET status='erased' WHERE id='one'").await;
    assert_eq!(states(db).await, ["unknown"]);
}

/// A request written before another run sent the same is not sent beside it, whatever became of that one.
#[tokio::test]
async fn what_another_item_holds_does_not_leave() {
    let mut tea = crate::store::tests::Tea::new().await;
    let db = tea.conn();
    let pair = vec![number(db, "one").await, number(db, "two").await];
    run_sql(db, "INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
        SELECT 2,source_scope,'again',entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions FROM events WHERE id=1").await;
    started(db, "first", 1).await;
    let older = written(db, "first", pair.clone(), "a").await;
    current(db, "a").await.unwrap();
    manual::cancel(db, "first").await.unwrap();
    started(db, "second", 2).await;
    let newer = sent_out(db, "second", pair, "b").await;
    // Its own repair and fallbacks leave.
    leaving(db, "b").await.unwrap();
    settle(db, "memory", &newer, Reply::Failed(UNKNOWN))
        .await
        .unwrap();
    finished(db, "second").await;
    run_sql(
        db,
        "UPDATE memory_upkeep_runs SET state='running',completed_at=NULL WHERE id='first'",
    )
    .await;
    let Claim::Open(again) = claim(db, "memory", "first", &PLACE).await.unwrap() else {
        panic!("the older request is still written")
    };
    assert_eq!(again.id, older);
    assert!(current(db, "a").await.is_err());
    assert!(leaving(db, "a").await.is_err());
    let left: (i64, i64) = sqlx::query_as(
        "SELECT (SELECT calls FROM memory_upkeep_runs WHERE id='first'),(SELECT count(*) FROM memory_upkeep_sent WHERE item=?)",
    )
    .bind(&older)
    .fetch_one(&mut *db)
    .await
    .unwrap();
    assert_eq!(left, (0, 0));
}

/// A request is settled by itself when its run is over for good: refused it is free again, answered it is thrown away.
#[tokio::test]
async fn a_request_is_settled_after_its_run_is_over() {
    let mut tea = crate::store::tests::Tea::new().await;
    let db = tea.conn();
    let (one, two, here) = (
        number(db, "one").await,
        number(db, "two").await,
        number(db, "here").await,
    );
    run_sql(db, "INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
        SELECT 2,source_scope,'again',entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions FROM events WHERE id=1").await;
    started(db, "first", 1).await;
    let id = sent_out(db, "first", vec![one, two], "call").await;
    close(db, "first", "failed").await.unwrap();
    let ended = item(db, "memory", &id).await.unwrap();
    assert_eq!(
        (ended.state.as_str(), ended.reason.as_deref()),
        ("failed", Some(UNKNOWN))
    );
    started(db, "second", 2).await;
    assert_eq!(offered(db, "second").await, [here]);
    for state in ["rolled_back", "rolling_back", "partial_failed", "failed"] {
        sqlx::query("UPDATE memory_upkeep_runs SET state=? WHERE id='first'")
            .bind(state)
            .execute(&mut *db)
            .await
            .unwrap();
        let waiting = late(db, "memory").await.unwrap();
        assert_eq!(waiting.as_slice(), std::slice::from_ref(&id));
        // Nor is it asked again by hand before that.
        assert_eq!(manual::requeue(db, "first", None).await.unwrap(), 0);
    }
    refused(db, &id).await.unwrap();
    let ended = item(db, "memory", &id).await.unwrap();
    assert_eq!(
        (ended.state.as_str(), ended.reason.as_deref()),
        ("skipped", Some("run_closed"))
    );
    assert!(late(db, "memory").await.unwrap().is_empty());
    assert_eq!(offered(db, "second").await, [one, two, here]);
    run_sql(db, "UPDATE memory_upkeep_sent SET state='out'").await;
    heard(db, &id, "answered").await.unwrap();
    assert_eq!(offered(db, "second").await, [one, two, here]);
    let changed: i64 = sqlx::query_scalar("SELECT count(*) FROM memory_upkeep_operations")
        .fetch_one(&mut *db)
        .await
        .unwrap();
    assert_eq!(changed, 0);
}

/// An answer that changes nothing, or says nothing of some of what it was shown, has looked at all of it.
#[tokio::test]
async fn an_answer_without_a_change_is_not_bought_twice() {
    let mut tea = crate::store::tests::Tea::new().await;
    let db = tea.conn();
    let pair = vec![number(db, "one").await, number(db, "two").await];
    started(db, "first", 1).await;
    let item = sent_out(db, "first", pair.clone(), "call").await;
    let (after, _) = settle(db, "memory", &item, Reply::Value(json!({"actions":[]})))
        .await
        .unwrap();
    assert_eq!(
        (after.state.as_str(), after.reason.as_deref()),
        ("applied", Some("kept"))
    );
    let shown = facts::all(db, &pair).await.unwrap();
    for number in pair {
        let seen: String =
            sqlx::query_scalar("SELECT signature FROM memory_upkeep_checkpoints WHERE fact=?")
                .bind(&shown[&number].id)
                .fetch_one(&mut *db)
                .await
                .unwrap();
        assert_eq!(seen, shown[&number].signature);
    }
}

/// A group that cannot be sent says why, takes no place from the others and comes behind them the next time.
#[tokio::test]
async fn what_cannot_be_sent_takes_no_place() {
    let mut tea = crate::store::tests::Tea::new().await;
    let db = tea.conn();
    let pair = vec![number(db, "one").await, number(db, "two").await];
    run_sql(db, "UPDATE memory_versions SET body=replace(hex(zeroblob(20000)),'00','tea ') WHERE fact='one'").await;
    started(db, "first", 1).await;
    let done = queue(db, "memory", "first", &[pair], &[]).await.unwrap();
    assert_eq!(done["queued"], 0);
    let left: (String, Option<String>) =
        sqlx::query_as("SELECT state,reason FROM memory_upkeep_items")
            .fetch_one(&mut *db)
            .await
            .unwrap();
    assert_eq!(left, ("skipped".into(), Some("input_too_large".into())));
    assert_eq!(count(db, "first", "cluster").await.unwrap(), 0);
    let tried: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM memory_upkeep_checkpoints WHERE tried_at IS NOT NULL",
    )
    .fetch_one(&mut *db)
    .await
    .unwrap();
    assert_eq!(tried, 2);
}

/// What a call was shown and what it may read are looked at again before it leaves: a title is part of it, and an
/// account that is no longer its person's ends it.
#[tokio::test]
async fn a_request_leaves_only_as_it_was_written() {
    for change in [
        "UPDATE memory_facts SET title='another' WHERE id='one'",
        "UPDATE extract_fact_details SET valid_from='2026-01-01T00:00:00Z' WHERE fact='one'",
        "UPDATE memory_evidence SET quote=NULL WHERE fact='one'",
        "UPDATE assignments SET status='ended',ended_at=2 WHERE id='human'",
    ] {
        let mut tea = crate::store::tests::Tea::new().await;
        let db = tea.conn();
        let pair = vec![number(db, "one").await, number(db, "two").await];
        started(db, "first", 1).await;
        written(db, "first", pair, "call").await;
        current(db, "call").await.unwrap();
        run_sql(db, change).await;
        assert!(current(db, "call").await.is_err(), "{change}");
    }
}

/// What an account that is no longer its person's said is in no choice either: what was chosen keeps its place unasked.
#[tokio::test]
async fn a_choice_is_not_asked_about_what_may_not_be_read() {
    let mut tea = crate::store::tests::Tea::new().await;
    let db = tea.conn();
    run_sql(db, "INSERT INTO entries(id,scope,space) VALUES('red','group','red');
        INSERT INTO persons(id) VALUES('00000000-0000-4000-8000-0000000000be');
        INSERT INTO accounts VALUES('c','qq','history','3');
        INSERT INTO assignments(id,account_id,original_person,kind,status,first_observed) VALUES('hers','c','00000000-0000-4000-8000-0000000000be','person','active',1);
        INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
         SELECT 2,source_scope,'red','red',account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions FROM events WHERE id=1;
        INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
         SELECT 3,source_scope,'hers','red','c','00000000-0000-4000-8000-0000000000be','hers',bot_stage,observed_at,envelope,mentions FROM events WHERE id=1;
        INSERT INTO memory_facts(id,kind,space,visibility,fact_key,created_execution,status) SELECT value,'group','red','subject','tea','run','active' FROM json_each('[\"kept\",\"went\",\"new\"]');
        INSERT INTO memory_versions(fact,revision,body,confidence,execution) SELECT id,1,'the group drinks '||id,0.9,'run' FROM memory_facts WHERE space='red';
        INSERT INTO memory_evidence(fact,kind,source_key,source_version,entry,author,origin_execution,event,quote) VALUES
         ('kept','event','3','a','red','00000000-0000-4000-8000-0000000000be','run',3,'canary'),('went','event','3','b','red','00000000-0000-4000-8000-0000000000be','run',3,'canary'),
         ('new','event','2','c','red','00000000-0000-4000-8000-000000000088','run',2,'canary');
        UPDATE assignments SET status='ended',ended_at=2 WHERE id='hers'").await;
    let (kept, went, new) = (
        number(db, "kept").await,
        number(db, "went").await,
        number(db, "new").await,
    );
    let subject = json!({"space":"red","kept":[kept],"unseen":[went,new]});
    let made = material::prepare(db, "resident", &subject, &PLACE)
        .await
        .unwrap();
    let material::Outcome::Ready(made) = made else {
        panic!("one of them may be read")
    };
    assert_eq!(made.facts, [new]);
    assert_eq!(made.aliases["stays"], json!([kept]));
    assert_eq!(made.aliases["offered"], json!([went, new]));
}

/// The night and the hour reached before a takeover are not made up for, whether or not the earlier image began them.
#[tokio::test]
async fn a_takeover_closes_what_was_reached() {
    let mut tea = crate::store::tests::Tea::new().await;
    let db = tea.conn();
    // At six in the morning, and at the same hour of the next day.
    let now = 1_767_218_400_000;
    taken_over(db, 0, &[], &[], now).await.unwrap();
    for (at, due) in [(now, false), (now + 86_400_000, true)] {
        let at = DateTime::from_timestamp_millis(at).unwrap();
        for kind in ["dream", "reflection"] {
            let next = open_at(db, "memory", kind, PLACE.zone, true, at)
                .await
                .unwrap();
            assert_eq!(next["run"].is_string(), due, "{next}");
        }
    }
}

/// `dream rollback operation` is for a Dream's.
#[tokio::test]
async fn a_reflections_operation_is_not_undone_as_a_dreams() {
    let mut tea = crate::store::tests::Tea::new().await;
    let db = tea.conn();
    let pair = vec![number(db, "one").await, number(db, "two").await];
    started(db, "first", 1).await;
    let item = sent_out(db, "first", pair, "call").await;
    let merge = json!({"actions":[{"operation":"merge","source_refs":["memory_1","memory_2"],"anchor_ref":"memory_2"}]});
    settle(db, "memory", &item, Reply::Value(merge))
        .await
        .unwrap();
    finished(db, "first").await;
    let operation: i64 = sqlx::query_scalar("SELECT id FROM memory_upkeep_operations")
        .fetch_one(&mut *db)
        .await
        .unwrap();
    let operation = operation.to_string();
    run_sql(db, "UPDATE memory_upkeep_runs SET kind='reflection'").await;
    let refused = manual::back(db, "operation", &operation).await.err();
    assert!(crate::said(&*refused.unwrap()).contains("Self Reflection"));
    run_sql(db, "UPDATE memory_upkeep_runs SET kind='dream'").await;
    assert!(
        manual::back(db, "operation", &operation)
            .await
            .unwrap()
            .changed
    );
}

/// An undo stops at a pin set since. Without one the group's core set and how far it was looked through are as they were.
#[tokio::test]
async fn an_undo_gives_the_choices_back_and_stops_at_a_later_pin() {
    let mut tea = crate::store::tests::Tea::new().await;
    let db = tea.conn();
    run_sql(db, "INSERT INTO entries(id,scope,space) VALUES('red','group','red');
        INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
         SELECT 2,source_scope,'red','red',account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions FROM events WHERE id=1;
        INSERT INTO memory_facts(id,kind,space,visibility,fact_key,created_execution,status) VALUES
         ('left','group','red','subject','tea','run','active'),('right','group','red','subject','tea','run','active');
        INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES
         ('left',1,'the group drinks tea',0.9,'run'),('right',1,'the group drinks green tea',0.9,'run');
        INSERT INTO extract_fact_details(fact,category,kind,importance,temporal_mode) SELECT id,'preference','preference',3,'persistent' FROM memory_facts WHERE space='red';
        INSERT INTO memory_evidence(fact,kind,source_key,source_version,entry,author,origin_execution,event,quote)
         SELECT id,'event','2','v'||id,'red','00000000-0000-4000-8000-000000000088','run',2,'canary' FROM memory_facts WHERE space='red';").await;
    let (left, right) = (number(db, "left").await, number(db, "right").await);
    let set = async |db: &mut SqliteConnection| -> (String, i64) {
        sqlx::query_as("SELECT fact_numbers,considered_through FROM memory_resident_sets WHERE owner_kind='space'")
            .fetch_one(db).await.unwrap()
    };
    // The first was chosen; the second had not been looked at yet.
    sqlx::query("INSERT INTO memory_resident_sets(owner_kind,owner_space,fact_numbers,source,considered_through,revision,created_at,updated_at)
        VALUES('space','red',json_array(?1),'dream',?1,1,'then','then')").bind(left).execute(&mut *db).await.unwrap();
    started(db, "first", 1).await;
    let item = sent_out(db, "first", vec![left, right], "call").await;
    let join = json!({"actions":[{"operation":"synthesize","source_refs":["memory_1","memory_2"],
        "content":"the group drinks green tea together","importance":3}]});
    let (after, _) = settle(db, "memory", &item, Reply::Value(join))
        .await
        .unwrap();
    assert_eq!((after.state.as_str(), after.reason), ("applied", None));
    let made: i64 = sqlx::query_scalar("SELECT max(number) FROM memory_facts")
        .fetch_one(&mut *db)
        .await
        .unwrap();
    assert!(made > right);
    finished(db, "first").await;
    // The night published the new one in the place of the first.
    sqlx::query("UPDATE memory_resident_sets SET fact_numbers=json_array(?1),considered_through=?1,revision=2")
        .bind(made).execute(&mut *db).await.unwrap();
    sqlx::query("INSERT INTO memory_resident_sets(owner_kind,fact_numbers,source,created_at,updated_at) VALUES('self',json_array(?),'owner','now','now')")
        .bind(made).execute(&mut *db).await.unwrap();
    let undo = async |db: &mut SqliteConnection| {
        let done = rollback(db, Some("memory"), Some("first"), None).await;
        done.unwrap()["operations"][0].clone()
    };
    let stopped = undo(&mut *db).await;
    assert_eq!(stopped["reason"], "changed_since");
    run_sql(
        db,
        "DELETE FROM memory_resident_sets WHERE owner_kind='self'",
    )
    .await;
    assert_eq!(undo(&mut *db).await["rolled_back"], true);
    assert_eq!(set(&mut *db).await, (json!([left]).to_string(), left));
}

/// Forgetting what only an undone change was made of leaves the restored memory alone.
#[tokio::test]
async fn an_undone_change_binds_nothing_any_more() {
    let mut tea = crate::store::tests::Tea::new().await;
    let db = tea.conn();
    let pair = vec![number(db, "one").await, number(db, "two").await];
    run_sql(db, "INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
        SELECT 2,source_scope,'again',entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions FROM events WHERE id=1").await;
    started(db, "first", 1).await;
    let item = sent_out(db, "first", pair, "call").await;
    let merge = json!({"actions":[{"operation":"merge","source_refs":["memory_1","memory_2"],"anchor_ref":"memory_2"}]});
    settle(db, "memory", &item, Reply::Value(merge))
        .await
        .unwrap();
    finished(db, "first").await;
    run_sql(db, "INSERT INTO main_dependencies(execution,event) SELECT execution,2 FROM memory_versions WHERE fact='one' AND revision=2").await;
    let undone = rollback(db, Some("memory"), Some("first"), None)
        .await
        .unwrap();
    assert_eq!(undone["operations"][0]["rolled_back"], true);
    crate::privacy::apply(
        db,
        &crate::privacy::Action::Erase {
            key: "forget".into(),
            person: WHO.into(),
            sources: "[2]".into(),
        },
    )
    .await
    .unwrap();
    let status: String = sqlx::query_scalar("SELECT status FROM memory_facts WHERE id='one'")
        .fetch_one(&mut *db)
        .await
        .unwrap();
    assert_eq!(status, "active");
}

/// A fact somebody corrected by hand is theirs: a model may read it and not rewrite it.
#[tokio::test]
async fn a_correction_by_hand_makes_a_fact_the_persons_own() {
    let mut tea = crate::store::tests::Tea::new().await;
    let db = tea.conn();
    let one = number(db, "one").await;
    let held =
        async |db: &mut SqliteConnection| facts::load(db, Some(&[one])).await.unwrap()[&one].held();
    assert!(!held(&mut *db).await);
    run_sql(db, "INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
         SELECT 2,source_scope,'hand',entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions FROM events WHERE id=1;
        INSERT INTO accepted_sources VALUES(2);
        INSERT INTO executions(id,source,original_actor,state) VALUES('hand',2,'00000000-0000-4000-8000-000000000088','completed');
        INSERT INTO memory_command_events(event,execution) VALUES(2,'hand');
        INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES('one',2,'likes black tea',0.9,'hand');
        UPDATE memory_facts SET revision=2 WHERE id='one'").await;
    assert!(held(&mut *db).await);
}

async fn dream(db: &mut SqliteConnection, stage: Option<Value>, status: &str) -> Value {
    use crate::memory::layers::{Change, apply};
    let begun = apply(
        db,
        &Change::DreamBegin {
            zone: PLACE.zone.into(),
        },
    )
    .await
    .unwrap();
    let run = begun["run"].as_str().unwrap().to_owned();
    let outcome = |value: Value| Box::new(serde_json::from_value(value).unwrap());
    if let Some(stage) = stage {
        let done = apply(
            db,
            &Change::DreamStage {
                run: run.clone(),
                outcome: outcome(stage),
            },
        )
        .await
        .unwrap();
        assert!(done["profiles"][0]["code"].is_null(), "{done}");
    }
    apply(
        db,
        &Change::DreamFinish {
            run,
            outcome: outcome(json!({"status":status})),
            zone: PLACE.zone.into(),
        },
    )
    .await
    .unwrap()
}
async fn own_facts(db: &mut SqliteConnection) -> Value {
    use crate::memory::profiles::{Seen, read};
    let whose = json!({"person_id":WHO,"audience":"private"});
    let shown = read(db, "memory.profile.show", &whose, &Seen::All).await;
    shown.unwrap()["available"].clone()
}

/// A person called Bea with a private chat of their own, a preference, a day and a principle of Yuki's told there.
const BEA: &str = "INSERT INTO persons(id) VALUES('00000000-0000-4000-8000-0000000000be');
    INSERT INTO accounts VALUES('c','qq','history','3');
    INSERT INTO assignments(id,account_id,original_person,kind,status,first_observed) VALUES('hers','c','00000000-0000-4000-8000-0000000000be','person','active',1);
    INSERT INTO entries(id,scope,actor_stage,bot_stage) VALUES('hers','private','hers','self');
    INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
     SELECT 2,source_scope,'hers','hers','c','00000000-0000-4000-8000-0000000000be','hers',bot_stage,observed_at,envelope,mentions FROM events WHERE id=1;
    INSERT INTO memory_facts(id,kind,person,visibility,visibility_entry,fact_key,created_execution,status) VALUES
     ('hers','person','00000000-0000-4000-8000-0000000000be','subject',NULL,'drink','run','active'),('her-day','person','00000000-0000-4000-8000-0000000000be','subject',NULL,'day','run','active'),
     ('promise','self',NULL,'private','hers','promise','run','active');
    INSERT INTO memory_versions(fact,revision,body,confidence,execution) SELECT id,1,'a talk',0.9,'run' FROM memory_facts WHERE id IN('hers','her-day','promise');
    INSERT INTO extract_fact_details(fact,kind,importance,temporal_mode) VALUES('hers','preference',3,'persistent'),('her-day','episode',3,'persistent'),('promise','fact',3,'persistent');
    INSERT INTO memory_evidence(fact,kind,source_key,source_version,entry,author,origin_execution,event,quote)
     SELECT id,'event','2',id,'hers','00000000-0000-4000-8000-0000000000be','run',2,'canary' FROM memory_facts WHERE id IN('hers','her-day','promise')";
const MERGE: &str = "UPDATE persons SET current_root='00000000-0000-4000-8000-000000000088' WHERE id='00000000-0000-4000-8000-0000000000be'";
async fn directory(db: &mut SqliteConnection) -> (String, Option<i64>) {
    sqlx::query_as("SELECT recent,(SELECT sum(value) FROM json_each(months)) FROM memory_episode_indexes WHERE owner_kind='private' AND owner_id=?")
        .bind(WHO)
        .fetch_one(db)
        .await
        .unwrap()
}

/// A merged person is read as one with the root, as upstream does: the root's private profile may cite what the person
/// merged said in private, the directory counts their days from before by month, and Yuki's principles of either chat
/// hold in both. Nothing of it is public.
#[tokio::test]
async fn a_merge_reads_both_private_chats_as_one_persons() {
    let mut tea = crate::store::tests::Tea::new().await;
    let db = tea.conn();
    run_sql(db, BEA).await;
    run_sql(db, "INSERT INTO memory_facts(id,kind,person,visibility,fact_key,created_execution,status) VALUES('my-day','person','00000000-0000-4000-8000-000000000088','subject','day','run','active');
        INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES('my-day',1,'a talk',0.9,'run');
        INSERT INTO extract_fact_details(fact,kind,importance,temporal_mode) VALUES('my-day','episode',3,'persistent');
        INSERT INTO memory_evidence(fact,kind,source_key,source_version,entry,author,origin_execution,event,quote)
         VALUES('my-day','event','1','c','private','00000000-0000-4000-8000-000000000088','run',1,'canary')").await;
    let reader = crate::memory::scope::Reader {
        archived_evidence: false,
        write_subject: None,
        base: crate::history::query::Scope {
            entries: vec!["private".into()],
            home: "private".into(),
            subject: WHO.into(),
        },
        root: WHO.into(),
        actor: WHO.into(),
        admin: false,
        delegated: false,
        myself: false,
    };
    let reads = async |db: &mut SqliteConnection| {
        let found = crate::memory::scope::visible(db, &reader, None, "", 100).await;
        let found = found.unwrap();
        ["hers", "promise"].map(|id| found.iter().any(|f| f == id))
    };
    assert_eq!(own_facts(db).await["facts"], 2);
    assert_eq!(reads(&mut *db).await, [false, false]);
    dream(db, None, "completed").await;
    let own = json!([number(db, "my-day").await]).to_string();
    assert_eq!(directory(db).await, (own.clone(), None));
    run_sql(db, MERGE).await;
    assert_eq!(own_facts(db).await["facts"], 3);
    assert_eq!(reads(&mut *db).await, [true, true]);
    dream(db, None, "completed").await;
    assert_eq!(directory(db).await, (own, Some(1)));
    let public = json!({"person_id":WHO,"audience":"public"});
    let public = crate::memory::profiles::read(
        db,
        "memory.profile.show",
        &public,
        &crate::memory::profiles::Seen::All,
    )
    .await
    .unwrap();
    assert_eq!(public["available"]["facts"], 0);
}

/// Without a day of their own the root still has a directory of the merged person's.
#[tokio::test]
async fn a_directory_begins_with_a_merged_persons_days() {
    let mut tea = crate::store::tests::Tea::new().await;
    let db = tea.conn();
    run_sql(db, BEA).await;
    run_sql(db, MERGE).await;
    dream(db, None, "completed").await;
    let hers = json!([number(db, "her-day").await]).to_string();
    assert_eq!(directory(db).await, (hers, None));
}

/// A failed run's profile is gone when the next one publishes, and a corrected fact takes the line written from its old
/// text out until it is written anew.
#[tokio::test]
async fn a_profile_shows_only_a_finished_run_and_the_text_it_was_written_from() {
    let mut tea = crate::store::tests::Tea::new().await;
    let db = tea.conn();
    let one = number(db, "one").await;
    let written = async |db: &mut SqliteConnection, version: i64| {
        json!({"profiles":[{"person_id":WHO,"audience":"private","base_version":version,"signature":own_facts(db).await["signature"],
            "profile":{"entries":[{"section":null,"text":"drinks green tea","fact_ids":[one]}],"topics":[],"reason":"night"}}]})
    };
    let shown = async |db: &mut SqliteConnection| {
        crate::memory::profiles::private_lines(db, WHO)
            .await
            .unwrap()
            .lines
            .iter()
            .any(|line| line.contains("green tea"))
    };
    let stage = written(&mut *db, 0).await;
    dream(db, Some(stage), "failed").await;
    dream(db, None, "completed").await;
    assert!(!shown(&mut *db).await);
    let left: (i64, Option<String>) =
        sqlx::query_as("SELECT version,signature FROM memory_profiles WHERE audience='private'")
            .fetch_one(&mut *db)
            .await
            .unwrap();
    assert_eq!(left, (0, None));
    let stage = written(&mut *db, 0).await;
    dream(db, Some(stage), "completed").await;
    assert!(shown(&mut *db).await);
    let before = own_facts(db).await;
    run_sql(db, "INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES('one',2,'likes black tea',0.9,'run');
        UPDATE memory_facts SET revision=2 WHERE id='one'").await;
    dream(db, None, "completed").await;
    assert_ne!(own_facts(db).await["signature"], before["signature"]);
    assert!(!shown(&mut *db).await);
    // The old text again is the text the line was written from.
    run_sql(db, "INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES('one',3,'likes green tea with honey',0.9,'run');
        UPDATE memory_facts SET revision=3 WHERE id='one'").await;
    dream(db, None, "completed").await;
    assert_eq!(own_facts(db).await, before);
    assert!(shown(&mut *db).await);
}
