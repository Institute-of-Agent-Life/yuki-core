use crate::Result;
use chrono::{DateTime, NaiveDateTime, Utc};
use chrono_tz::Tz;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::SqliteConnection;

#[derive(Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(crate) struct ReflectionBudget {
    timezone: String,
    max_daily_calls: u32,
    quiet_seconds: Option<u32>,
}

impl Default for ReflectionBudget {
    fn default() -> Self {
        Self {
            timezone: "Asia/Shanghai".into(),
            max_daily_calls: 96,
            quiet_seconds: None,
        }
    }
}

impl ReflectionBudget {
    pub(crate) fn validate(&self) -> Result<()> {
        self.timezone.parse::<Tz>()?;
        Ok(())
    }

    /// Take each value that is given and keep the others.
    pub(crate) fn replace(
        &mut self,
        timezone: &Option<String>,
        max_daily_calls: Option<u32>,
        quiet_seconds: Option<u32>,
    ) {
        if let Some(timezone) = timezone {
            self.timezone.clone_from(timezone);
        }
        self.max_daily_calls = max_daily_calls.unwrap_or(self.max_daily_calls);
        self.quiet_seconds = quiet_seconds.or(self.quiet_seconds);
    }

    /// Upstream's wait after a person's turn, where nothing else is set.
    pub(crate) fn yield_to_people(&mut self) {
        self.quiet_seconds = self.quiet_seconds.or(Some(300));
    }

    /// The timezone and the calls of a day.
    pub(crate) fn bounds(&self) -> (&str, u32) {
        (&self.timezone, self.max_daily_calls)
    }

    pub(crate) fn quiet_seconds(&self) -> Option<u32> {
        self.quiet_seconds
    }

    fn day_bounds(&self, utc: NaiveDateTime) -> Result<(String, String)> {
        let timezone: Tz = self.timezone.parse()?;
        let day = utc.and_utc().with_timezone(&timezone).date_naive();
        let midnight = day.and_hms_opt(0, 0, 0).ok_or("invalid reflection day")?;
        let next = day
            .succ_opt()
            .and_then(|date| date.and_hms_opt(0, 0, 0))
            .ok_or("invalid next reflection day")?;
        let boundary = |wall| -> Result<String> {
            let utc = crate::work::schedule::wall_to_utc(wall, timezone)?;
            Ok(DateTime::<Utc>::from_timestamp_millis(utc)
                .ok_or("invalid reflection day boundary")?
                .format("%Y-%m-%d %H:%M:%S")
                .to_string())
        };
        Ok((boundary(midnight)?, boundary(next)?))
    }

    /// Physical provider attempts, including retries, share the quota's
    /// calendar. A reservation without a dispatch does not consume a call.
    pub(crate) async fn health(&self, db: &mut SqliteConnection, result: &mut Value) -> Result<()> {
        let now = DateTime::<Utc>::from(std::time::SystemTime::now());
        let (start, end) = self.day_bounds(now.naive_utc())?;
        let groups = sqlx::query_as::<_, (String, String, i64, Option<i64>, i64)>(
            "SELECT CASE WHEN a.ordinal=0 THEN 'initial' ELSE 'retry' END AS kind,
                    CASE a.state WHEN 'response' THEN 'succeeded' WHEN 'paired' THEN 'succeeded'
                      WHEN 'rejected' THEN 'failed' ELSE a.state END AS outcome,
                    count(*),sum(CASE WHEN json_valid(a.usage_json)
                      AND json_type(a.usage_json,'$.output')='integer'
                      THEN json_extract(a.usage_json,'$.output') END),
                    sum(a.dispatched_at>=? AND a.dispatched_at<?)
             FROM host_aux_requests q JOIN model_attempts a ON a.logical=q.logical
             WHERE q.purpose='reflect' AND json_type(q.origin,'$.maintenance')='text'
             GROUP BY kind,outcome ORDER BY kind,outcome",
        )
        .bind(start)
        .bind(end)
        .fetch_all(&mut *db)
        .await?;
        let mut requests = Vec::new();
        let mut today = 0i64;
        for (kind, status, count, tokens, calls) in groups {
            today += calls;
            requests.push(json!({
                "attempt_kind":kind,"status":status,"count":count,"output_tokens":tokens
            }));
        }
        // A model response alone does not prove the reviewed edits were applied.
        let last: Option<String> = sqlx::query_scalar(
            "SELECT CASE WHEN p.state='erased' OR u.reason='source_erased' THEN 'erased'
                      WHEN u.state='applied' THEN 'completed'
                      WHEN u.state='failed' THEN 'failed'
                      WHEN EXISTS(SELECT 1 FROM maintenance_apply m WHERE m.preview=p.id)
                        THEN 'completed'
                      WHEN a.state='rejected' THEN 'failed'
                      WHEN a.state IN ('unknown','response_held') THEN 'unknown'
                      ELSE 'processing' END
             FROM host_aux_requests q JOIN model_attempts a ON a.logical=q.logical
             LEFT JOIN maintenance_previews p ON p.plugin=q.plugin AND p.request=q.id
             LEFT JOIN memory_upkeep_items u ON u.execution=json_extract(q.origin,'$.maintenance')
             WHERE q.purpose='reflect' AND json_type(q.origin,'$.maintenance')='text'
             ORDER BY a.dispatched_at DESC,a.rowid DESC LIMIT 1",
        )
        .fetch_optional(db)
        .await?;
        result["timezone"] = json!(self.timezone);
        result["calls_today"] = json!(today);
        result["last_run_status"] = json!(last);
        result["backlog"] = json!({"calls_today":today,"provider_requests":requests});
        Ok(())
    }

    /// Whether the day has no request left.
    pub(crate) async fn spent(&self, db: &mut SqliteConnection) -> Result<bool> {
        let now = DateTime::<Utc>::from(std::time::SystemTime::now());
        Ok(self.sent(db, now.naive_utc()).await? >= i64::from(self.max_daily_calls))
    }
    /// Requests that left on the calendar day of this moment.
    async fn sent(&self, db: &mut SqliteConnection, at: NaiveDateTime) -> Result<i64> {
        let (start, end) = self.day_bounds(at)?;
        Ok(sqlx::query_scalar(
            "SELECT count(*) FROM host_aux_requests q
             JOIN model_attempts a ON a.logical=q.logical
             WHERE q.purpose='reflect' AND json_type(q.origin,'$.maintenance')='text'
               AND a.dispatched_at>=? AND a.dispatched_at<?",
        )
        .bind(start)
        .bind(end)
        .fetch_one(db)
        .await?)
    }

    pub(crate) async fn admit(
        &self,
        db: &mut SqliteConnection,
        attempt: &str,
        purpose: &str,
        origin: &serde_json::Value,
    ) -> Result<()> {
        if purpose != "reflect" || !origin["maintenance"].is_string() {
            return Ok(());
        }
        let dispatched: String =
            sqlx::query_scalar("SELECT dispatched_at FROM model_attempts WHERE id=?")
                .bind(attempt)
                .fetch_one(&mut *db)
                .await?;
        let at = NaiveDateTime::parse_from_str(&dispatched, "%Y-%m-%d %H:%M:%S")?;
        let attempts = self.sent(db, at).await?;
        if attempts > i64::from(self.max_daily_calls) {
            return Err(Box::new(crate::model::attempt::BudgetExhausted(
                "reflection_daily_limit_reached",
            )));
        }
        Ok(())
    }
}
