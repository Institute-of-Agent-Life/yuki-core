//! A Work asks a refused request again once its provider may have recovered (oracle `work_supervisor`).
//!
//! Only a request every attempt of which was certainly not accepted is asked again, and never one that
//! carries provider-native tools. Each time is a new request of the same root budget. One that Yuki cut herself by
//! stopping is asked again too, whatever became of it, for nobody will read its answer; one that a crash or a broken
//! connection cut is not.

use crate::Result;
use sqlx::{Row, SqliteConnection};

/// Seconds before the first, the second and every later time in a row.
const WAITS: [f64; 3] = [2.0, 10.0, 30.0];

/// The same for a Work that goes on for another reason, `before` times in a row already.
pub(crate) fn wait_ms(before: usize) -> i64 {
    (WAITS[before.min(WAITS.len() - 1)] * 1000.0) as i64
}

/// What an attempt says that a stop of this process cut.
pub(crate) const CUT: &str = "cut";

/// Marks the requests of turns that are out as cut by this process, which is about to end. A compaction's are left
/// to their own recovery.
pub(crate) async fn cut(conn: &mut SqliteConnection) -> Result<()> {
    sqlx::query(
        "UPDATE model_attempts SET state='unknown',ever_unknown=1,diagnostic=?,received_at=CURRENT_TIMESTAMP
         WHERE state='dispatched' AND logical IN(SELECT r.id FROM model_requests r JOIN activations a ON a.id=r.activation
          JOIN work_runs w ON w.execution=a.execution WHERE a.id='main:'||a.execution AND coalesce(r.request_kind,'main')='main')",
    )
    .bind(CUT)
    .execute(conn)
    .await?;
    Ok(())
}

/// What a Work waits for whose activation ended with its process.
pub(crate) const INTERRUPTED: &str = "work_activation_interrupted";

/// The Works that were being worked on when their process ended go on after 2, 10 and then 30 seconds, as long as
/// nothing is answered in between (oracle `recover_failure`). One whose request may have been taken, was refused, or
/// that has something new to read is not such a Work: the request says what comes of it, and new words go out at once.
pub(crate) async fn interrupted(conn: &mut SqliteConnection, now: i64, reason: &str) -> Result<()> {
    let left = sqlx::query(
        "WITH live AS(SELECT x.id,r.work,t.interrupted,t.interrupted_answers,
           (SELECT count(*) FROM model_requests q JOIN model_attempts p ON p.logical=q.id
             WHERE q.activation='main:'||x.id AND p.state IN('response','paired')) AS answers,
           (SELECT p.state FROM model_requests q LEFT JOIN model_attempts p ON p.logical=q.id
             WHERE q.activation='main:'||x.id ORDER BY q.ordinal DESC,p.ordinal DESC LIMIT 1) AS last
          FROM executions x JOIN main_turns t ON t.execution=x.id JOIN work_runs r ON r.execution=x.id JOIN work_nodes w ON w.id=r.work
          WHERE x.state='running' AND NOT x.cancelled AND w.status='active' AND t.ready_after<=?
           AND NOT EXISTS(SELECT 1 FROM work_held h WHERE h.work=r.work)
           AND NOT EXISTS(SELECT 1 FROM work_waits a WHERE a.work=r.work AND a.state IN('armed','proposed'))
           AND NOT EXISTS(SELECT 1 FROM main_inputs i WHERE i.execution=x.id AND NOT i.consumed))
         SELECT id,work,answers,CASE WHEN interrupted_answers=answers THEN interrupted ELSE 0 END AS before
          FROM live WHERE last IS NULL OR last IN('response','paired')",
    )
    .bind(now)
    .fetch_all(&mut *conn)
    .await?;
    for row in left {
        let exec: String = row.try_get("id")?;
        if crate::work::has_mail(conn, &exec, true).await? {
            continue;
        }
        let before: i64 = row.try_get("before")?;
        sqlx::query("UPDATE work_nodes SET status='queued' WHERE id=?")
            .bind(row.try_get::<String, _>("work")?)
            .execute(&mut *conn)
            .await?;
        sqlx::query(
            "UPDATE main_turns SET ready_after=?,diagnostic=?,interrupted=?,interrupted_answers=? WHERE execution=?",
        )
        .bind(now + wait_ms(usize::try_from(before)?))
        .bind(reason)
        .bind(before + 1)
        .bind(row.try_get::<i64, _>("answers")?)
        .bind(&exec)
        .execute(&mut *conn)
        .await?;
    }
    Ok(())
}

/// Whether the database refused because another connection held it. An error whose commit may have been made is
/// no such error any more when it gets here (`store`).
pub(crate) fn busy(error: &(dyn std::error::Error + 'static)) -> bool {
    error
        .downcast_ref::<sqlx::Error>()
        .and_then(|error| error.as_database_error()?.code()?.parse::<i32>().ok())
        .is_some_and(|code| code & 255 == 5)
}

/// How a request nobody accepted ended.
struct Refused {
    class: &'static str,
    /// The first millisecond after the second it was recorded in.
    since: i64,
    retry_after: f64,
}

/// The refusal or the stop `logical` ended with, if the same request may be answered later.
async fn refused(conn: &mut SqliteConnection, logical: &str) -> Result<Option<Refused>> {
    let attempts = sqlx::query(
        "SELECT t.state='rejected' AND t.not_accepted AND NOT t.ever_unknown AND NOT r.native_tools AS free,t.state='unknown' AND t.diagnostic='cut' AS cut,t.refusal,
         coalesce(t.retry_after,0.0) AS retry_after,(CAST(strftime('%s',t.received_at) AS INTEGER)+1)*1000 AS since
         FROM model_attempts t JOIN model_requests r ON r.id=t.logical WHERE t.logical=? ORDER BY t.ordinal",
    )
    .bind(logical)
    .fetch_all(conn)
    .await?;
    if let Some(row) = attempts.last()
        && row.try_get::<Option<bool>, _>("cut")? == Some(true)
        && let Some(since) = row.try_get::<Option<i64>, _>("since")?
    {
        return Ok(Some(Refused {
            class: super::ended::CANCELLED,
            since,
            retry_after: 0.0,
        }));
    }
    let mut last = None;
    for row in &attempts {
        if !row.try_get::<bool, _>("free")? {
            return Ok(None);
        }
        let refusal: Option<String> = row.try_get("refusal")?;
        // What a hop that sent nothing says does not replace what a provider said.
        if !matches!(refusal.as_deref(), Some("not_sent" | "credential_missing")) {
            last = Some((refusal, row));
        }
    }
    let Some((refusal, row)) = last else {
        return Ok(None);
    };
    let class = match refusal.as_deref() {
        Some("rate_limited") => "rate_limited",
        Some("unavailable" | "connect_failed") => "unavailable",
        _ => return Ok(None),
    };
    let Some(since) = row.try_get::<Option<i64>, _>("since")? else {
        return Ok(None);
    };
    Ok(Some(Refused {
        class,
        since,
        retry_after: row.try_get("retry_after")?,
    }))
}

/// What a Work that asks again waits for, in milliseconds.
pub(crate) struct Due {
    pub at: i64,
    pub reason: &'static str,
}

/// When a Work may ask `logical` again, if it may.
pub(crate) async fn due(conn: &mut SqliteConnection, logical: &str) -> Result<Option<Due>> {
    let Some(last) = refused(conn, logical).await? else {
        return Ok(None);
    };
    let mut times = 1;
    let mut current = logical.to_owned();
    while times < WAITS.len() {
        let before: Option<String> =
            sqlx::query_scalar("SELECT retry_of FROM model_requests WHERE id=?")
                .bind(&current)
                .fetch_one(&mut *conn)
                .await?;
        let Some(before) = before else { break };
        match refused(conn, &before).await? {
            Some(earlier) if earlier.class == last.class => times += 1,
            _ => break,
        }
        current = before;
    }
    // At most a day, which is where the header's own bound is.
    let wait = WAITS[times - 1].max(last.retry_after);
    Ok(Some(Due {
        at: last.since + (wait * 1000.0).ceil() as i64,
        reason: last.class,
    }))
}

/// When a Work whose refused request no profile but one could take may begin a new chain, whose first request
/// carries no provider's own state and so may take any profile of the route. Every attempt has to be a certain
/// refusal, for any other may have been answered and paid for, and the provider's own search was not at stake.
pub(crate) async fn renewal(conn: &mut SqliteConnection, logical: &str) -> Result<Option<Due>> {
    let row = sqlx::query(
        "SELECT t.refusal,coalesce(t.retry_after,0.0) AS retry_after,(CAST(strftime('%s',t.received_at) AS INTEGER)+1)*1000 AS since,
         (SELECT count(*) FROM work_runs w WHERE w.work=x.work_id AND w.occurrence LIKE 'chain:%') AS before
         FROM model_attempts t JOIN model_requests r ON r.id=t.logical JOIN activations a ON a.id=r.activation
         JOIN executions x ON x.id=a.execution
         WHERE r.id=? AND r.ask_json IS NULL AND coalesce(t.refusal,'') NOT IN('not_sent','credential_missing')
          AND NOT EXISTS(SELECT 1 FROM model_attempts o WHERE o.logical=r.id AND (o.state!='rejected' OR o.ever_unknown
           OR NOT o.not_accepted OR r.native_tools AND coalesce(o.refusal,'') IN('unavailable','connect_failed','rate_limited')))
         ORDER BY t.ordinal DESC LIMIT 1",
    )
    .bind(logical)
    .fetch_optional(conn)
    .await?;
    let Some(row) = row else {
        return Ok(None);
    };
    let before = usize::try_from(row.try_get::<i64, _>("before")?)?.min(WAITS.len() - 1);
    let wait = WAITS[before].max(row.try_get("retry_after")?);
    let reason = match row.try_get::<Option<&str>, _>("refusal")? {
        Some("rate_limited") => "rate_limited",
        Some("unavailable" | "connect_failed") => "unavailable",
        Some("authentication") => "authentication",
        Some("quota_exhausted") => "quota_exhausted",
        Some("model_unavailable") => "model_unavailable",
        Some("invalid_request") => "invalid_request",
        _ => "rejected",
    };
    let since: Option<i64> = row.try_get("since")?;
    Ok(since.map(|since| Due {
        at: since + (wait * 1000.0).ceil() as i64,
        reason,
    }))
}

/// Whether words that first rode on `logical` are still to be read: its provider refused it for good, and did no
/// work for it (oracle: they stay `staged`, and open the failed Work again). The request made for them is
/// another, so this happens once.
pub(crate) async fn unread(conn: &mut SqliteConnection, logical: &str) -> Result<bool> {
    let attempts = sqlx::query(
        "SELECT coalesce(state='rejected' AND NOT ever_unknown AND refusal NOT IN('gateway_timeout','not_sent','credential_missing'),0) AS refused,
          coalesce(response,'') AS response,coalesce(usage_json,'null') AS usage FROM model_attempts
         WHERE logical=?1 AND (EXISTS(SELECT 1 FROM main_inputs i JOIN executions x ON x.id=i.execution
          WHERE i.asked=?1 AND i.event IS NOT x.source)
          OR EXISTS(SELECT 1 FROM model_requests r JOIN activations a ON a.id=r.activation JOIN work_runs w ON w.execution=a.execution
           JOIN work_consumption c ON c.work=w.work JOIN work_mail m ON m.work=w.work AND m.id>r.mail_before AND m.id<=c.watermark
           WHERE r.id=?1 AND m.body IS NOT NULL
            AND m.kind NOT IN('assignment','sandbox_completion','child_suspended','child_terminal')
            AND m.body!=?2 AND NOT(m.kind='message' AND EXISTS(SELECT 1 FROM work_runs s JOIN work_nodes n ON n.id=s.work
             WHERE s.execution=m.origin_execution AND n.parent=m.work))))",
    )
    .bind(logical)
    .bind(crate::work::failed::RESUMED)
    .fetch_all(conn)
    .await?;
    for row in &attempts {
        if !row.try_get::<bool, _>("refused")?
            || super::attempt::accepted(row.try_get("response")?, row.try_get("usage")?)
        {
            return Ok(false);
        }
    }
    Ok(!attempts.is_empty())
}

/// Reserves the request `logical` once more as `again`. False when its root cannot pay for it.
pub(crate) async fn reserve(
    conn: &mut SqliteConnection,
    logical: &str,
    again: &str,
) -> Result<bool> {
    let paid = sqlx::query(
        "UPDATE root_budgets SET reserved_requests=reserved_requests+1,reserved_units=reserved_units+r.units
         FROM (SELECT root AS owner,estimated_input+max_output AS units FROM model_requests WHERE id=?) AS r
         WHERE root=r.owner AND reserved_requests<max_requests AND reserved_units+r.units<=max_units",
    )
    .bind(logical)
    .execute(&mut *conn)
    .await?;
    if paid.rows_affected() != 1 {
        return Ok(false);
    }
    sqlx::query(
        "INSERT INTO model_requests(id,activation,ordinal,root,original_work_id,estimated_input,max_output,retry_unbilled,
             native_tools,request_json,request_kind,request_chain,route_task,continuation,ask_json,retry_of)
         SELECT ?1,activation,ordinal+1,root,original_work_id,estimated_input,max_output,retry_unbilled,
             native_tools,request_json,request_kind,request_chain,route_task,continuation,ask_json,id
         FROM model_requests WHERE id=?2",
    )
    .bind(again)
    .bind(logical)
    .execute(conn)
    .await?;
    Ok(true)
}

/// The seconds a refusal asks its caller to wait, as the oracle reads them: a number, at most a day.
pub(crate) fn asked(headers: &reqwest::header::HeaderMap) -> Option<f64> {
    let told = headers.get(reqwest::header::RETRY_AFTER)?.to_str().ok()?;
    let seconds: f64 = told.trim().parse().ok()?;
    (seconds > 0.0 && seconds <= 86400.0).then_some(seconds)
}

#[cfg(test)]
mod tests {
    use super::asked;
    use reqwest::header::{HeaderMap, HeaderValue, RETRY_AFTER};

    #[tokio::test]
    async fn a_busy_database_is_told_from_other_errors() {
        use sqlx::{Connection, SqliteConnection, sqlite::SqliteConnectOptions};
        let file = std::env::temp_dir().join(format!("yuki-busy-{}.sqlite", std::process::id()));
        let _ = std::fs::remove_file(&file);
        let options = SqliteConnectOptions::new()
            .filename(&file)
            .create_if_missing(true)
            .busy_timeout(std::time::Duration::ZERO);
        let mut first = SqliteConnection::connect_with(&options).await.unwrap();
        let mut second = SqliteConnection::connect_with(&options).await.unwrap();
        sqlx::query("BEGIN IMMEDIATE")
            .execute(&mut first)
            .await
            .unwrap();
        let error = sqlx::query("BEGIN IMMEDIATE")
            .execute(&mut second)
            .await
            .unwrap_err();
        assert!(super::busy(&error), "{error}");
        let error = sqlx::query("SELECT nothing")
            .execute(&mut second)
            .await
            .unwrap_err();
        assert!(!super::busy(&error), "{error}");
        first.close().await.unwrap();
        second.close().await.unwrap();
        std::fs::remove_file(&file).unwrap();
    }

    #[tokio::test]
    async fn a_new_chain_begins_only_when_every_attempt_was_certainly_refused() {
        crate::commands::tests::opened("new-chain", async |db| {
            sqlx::raw_sql(
                "INSERT INTO activations(id,execution,profile_contract) VALUES('main:turn-3','turn-3','fixture');
                 INSERT INTO root_budgets(root,max_requests,max_units) VALUES('turn-3',4,100000);
                 INSERT INTO model_requests(id,activation,ordinal,root,estimated_input,max_output,retry_unbilled,native_tools,request_json)
                  VALUES('request','main:turn-3',0,'turn-3',1,128,0,0,'{}');
                 INSERT INTO model_attempts(id,logical,ordinal,state,refusal,not_accepted,received_at)
                  VALUES('first','request',0,'rejected','unavailable',1,'2026-01-01 00:00:00');",
            )
            .execute(&mut *db)
            .await?;
            let first = super::renewal(db, "request").await?.map(|due| due.reason);
            assert_eq!(first, Some("unavailable"));
            sqlx::raw_sql(
                "INSERT INTO model_attempts(id,logical,ordinal,state,refusal,not_accepted,received_at)
                  VALUES('second','request',1,'rejected','authentication',1,'2026-01-01 00:00:01');",
            )
            .execute(&mut *db)
            .await?;
            let last = super::renewal(db, "request").await?.map(|due| due.reason);
            assert_eq!(last, Some("authentication"));
            // What a stop cut is asked again after two seconds, once its attempt says so.
            sqlx::query("UPDATE model_attempts SET state='unknown',ever_unknown=1,not_accepted=0 WHERE id='second'")
                .execute(&mut *db)
                .await?;
            assert!(super::due(db, "request").await?.is_none());
            sqlx::query("UPDATE model_attempts SET diagnostic='cut' WHERE id='second'")
                .execute(&mut *db)
                .await?;
            let cut = super::due(db, "request").await?.map(|due| (due.reason, due.at));
            assert_eq!(cut, Some(("activation_cancelled", 1_767_225_604_000)));
            for (state, unknown, not_accepted) in [
                ("unknown", true, false),
                ("dispatched", false, false),
                ("response_held", false, false),
                ("rejected", true, false),
                ("rejected", false, false),
            ] {
                sqlx::query("UPDATE model_attempts SET state=?,ever_unknown=?,not_accepted=? WHERE id='second'")
                    .bind(state)
                    .bind(unknown)
                    .bind(not_accepted)
                    .execute(&mut *db)
                    .await?;
                let due = super::renewal(db, "request").await?;
                assert!(due.is_none(), "{state} {unknown} {not_accepted}");
            }
            Ok(())
        })
        .await;
    }

    #[tokio::test]
    async fn a_work_whose_process_ended_goes_on_after_a_wait_that_an_answer_shortens() {
        crate::commands::tests::opened("interrupted", async |db| {
            sqlx::raw_sql(
                "UPDATE executions SET state='running',work_id='work-3' WHERE id='turn-3';
                 INSERT INTO main_turns(execution,conversation,window,ready_after) VALUES('turn-3','private',1,0);
                 INSERT INTO work_runs(execution,work,occurrence,kind) VALUES('turn-3','work-3','3','start');
                 INSERT INTO activations(id,execution,profile_contract) VALUES('main:turn-3','turn-3','fixture');
                 INSERT INTO root_budgets(root,max_requests,max_units) VALUES('turn-3',4,100000);
                 INSERT INTO model_requests(id,activation,ordinal,root,estimated_input,max_output,retry_unbilled,native_tools,request_json)
                  VALUES('request','main:turn-3',0,'turn-3',1,128,0,0,'{}');",
            )
            .execute(&mut *db)
            .await?;
            const SEEN: &str = "SELECT w.status,t.ready_after,t.diagnostic FROM main_turns t JOIN work_nodes w ON w.id='work-3' WHERE t.execution='turn-3'";
            // Its request was reserved and never sent, twice in a row; then one was answered.
            for (now, due, change) in [
                (100_000, 102_000, ""),
                (200_000, 210_000, "INSERT INTO model_attempts(id,logical,ordinal,state) VALUES('one','request',0,'paired');"),
                (300_000, 302_000, ""),
            ] {
                sqlx::query("UPDATE work_nodes SET status='active' WHERE id='work-3'")
                    .execute(&mut *db)
                    .await?;
                super::interrupted(db, now, super::INTERRUPTED).await?;
                // A second look finds nothing that was being worked on.
                super::interrupted(db, now, super::INTERRUPTED).await?;
                let seen: (String, i64, Option<String>) =
                    sqlx::query_as(SEEN).fetch_one(&mut *db).await?;
                assert_eq!(seen, ("queued".to_owned(), due, Some(super::INTERRUPTED.to_owned())));
                sqlx::raw_sql(change).execute(&mut *db).await?;
            }
            // A request that may have been taken says itself what comes of it, and new words do not wait.
            for change in [
                "UPDATE model_attempts SET state='dispatched'",
                "UPDATE model_attempts SET state='paired';
                 INSERT INTO main_inputs(event,execution,consumed) VALUES(3,'turn-3',0)",
            ] {
                sqlx::raw_sql("UPDATE work_nodes SET status='active' WHERE id='work-3'; UPDATE main_turns SET ready_after=0 WHERE execution='turn-3'")
                    .execute(&mut *db)
                    .await?;
                sqlx::raw_sql(change).execute(&mut *db).await?;
                super::interrupted(db, 400_000, super::INTERRUPTED).await?;
                let status: String = sqlx::query_scalar("SELECT status FROM work_nodes WHERE id='work-3'")
                    .fetch_one(&mut *db)
                    .await?;
                assert_eq!(status, "active", "{change}");
            }
            Ok(())
        })
        .await;
    }

    #[test]
    fn a_wait_is_a_number_of_seconds_within_a_day() {
        for (told, seconds) in [
            ("20", Some(20.0)),
            ("0.5", Some(0.5)),
            ("86400", Some(86400.0)),
            ("86401", None),
            ("0", None),
            ("-3", None),
            ("inf", None),
            ("nan", None),
            ("Wed, 21 Oct 2026 07:28:00 GMT", None),
        ] {
            let mut headers = HeaderMap::new();
            headers.insert(RETRY_AFTER, HeaderValue::from_str(told).unwrap());
            assert_eq!(asked(&headers), seconds, "{told}");
        }
        assert_eq!(asked(&HeaderMap::new()), None);
    }
}
