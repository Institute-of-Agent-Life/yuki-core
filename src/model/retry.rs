//! A Work asks a refused request again once its provider may have recovered (oracle `work_supervisor`).
//!
//! Only a request every attempt of which was certainly not accepted is asked again, and never one that
//! carries provider-native tools. Each time is a new request of the same root budget.

use crate::Result;
use sqlx::{Row, SqliteConnection};

/// Seconds before the first, the second and every later time in a row.
const WAITS: [f64; 3] = [2.0, 10.0, 30.0];

/// How a request nobody accepted ended.
struct Refused {
    class: &'static str,
    /// The first millisecond after the second it was recorded in.
    since: i64,
    retry_after: f64,
}

/// The refusal `logical` ended with, if the same request may be answered later.
async fn refused(conn: &mut SqliteConnection, logical: &str) -> Result<Option<Refused>> {
    let attempts = sqlx::query(
        "SELECT t.state='rejected' AND t.not_accepted AND NOT t.ever_unknown AND NOT r.native_tools AS free,t.refusal,
         coalesce(t.retry_after,0.0) AS retry_after,(CAST(strftime('%s',t.received_at) AS INTEGER)+1)*1000 AS since
         FROM model_attempts t JOIN model_requests r ON r.id=t.logical WHERE t.logical=? ORDER BY t.ordinal",
    )
    .bind(logical)
    .fetch_all(conn)
    .await?;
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
    pub since: i64,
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
        since: last.since,
        reason: last.class,
    }))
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
