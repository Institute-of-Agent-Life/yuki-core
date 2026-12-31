use super::{authorize, handed_on};
use crate::store::tests::Tea;

/// A subtask of the person who wrote message 1, whose account somebody else holds since. `Tea` seeds the
/// message and the run that read it.
const HANDED_ON: &str = "
    INSERT INTO persons(id) VALUES('00000000-0000-4000-8000-000000000099');
    UPDATE assignments SET status='ended',ended_at=5 WHERE id='human';
    INSERT INTO assignments(id,account_id,original_person,kind,status,first_observed,previous)
      VALUES('next','a','00000000-0000-4000-8000-000000000099','person','active',5,'human');
    UPDATE entries SET closed_at=5 WHERE id='private';
    INSERT INTO main_origins(ref,kind,conversation,parent) VALUES('task','child','private','run');
    INSERT INTO executions(id,state,origin) VALUES('sub','pending','task');
    INSERT INTO main_turns(execution,conversation,window,origin,occurrence,material,ready_after)
      VALUES('sub','private',1,'task','first','{\"text\":\"go on\"}',0);";

/// It goes on for the person who asked. Whatever else would stop a run stops it as well.
#[tokio::test]
async fn a_handed_over_subtask_goes_on_only_while_nothing_else_stops_it() {
    let mut tea = Tea::new().await;
    let conn = tea.conn();
    sqlx::raw_sql(HANDED_ON).execute(&mut *conn).await.unwrap();
    let cases = [
        ("nothing", "SELECT 1", true, true),
        (
            "the run is cancelled",
            "UPDATE executions SET cancelled=1 WHERE id='sub'",
            false,
            true,
        ),
        (
            "the Bot is not in use any more",
            "UPDATE assignments SET status='ended',ended_at=6 WHERE id='self'",
            false,
            true,
        ),
        (
            "the conversation was closed at another time",
            "UPDATE entries SET closed_at=6 WHERE id='private'",
            false,
            false,
        ),
        (
            "nobody has the account since",
            "UPDATE assignments SET previous=NULL WHERE id='next'",
            false,
            false,
        ),
        (
            "the person who asked is paused",
            "UPDATE persons SET enabled=0 WHERE id='00000000-0000-4000-8000-000000000088'",
            false,
            false,
        ),
    ];
    for (what, change, sends, reads) in cases {
        for sql in ["SAVEPOINT probe", change] {
            sqlx::raw_sql(sql).execute(&mut *conn).await.unwrap();
        }
        let sent = authorize(conn, "sub", "task", true).await.is_ok();
        let read = authorize(conn, "sub", "task", false).await.is_ok();
        assert_eq!((sent, read), (sends, reads), "{what}");
        sqlx::raw_sql("ROLLBACK TO probe; RELEASE probe")
            .execute(&mut *conn)
            .await
            .unwrap();
    }
    // The run that asked is no subtask: it does not go on.
    assert_eq!(handed_on(conn, "run").await.unwrap(), None);
}
