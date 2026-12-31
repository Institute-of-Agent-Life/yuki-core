//! Whose a number was: the stages in which a person held an account, and the control receipts, which name an
//! account by its number and the place it was held in.
use super::text::{Names, Place, redact_field};
use crate::Result;
use serde_json::Value;
use sqlx::SqliteConnection;
use std::collections::BTreeSet;

/// One stage in which somebody held an account.
#[derive(Clone)]
pub(super) struct Held {
    pub(super) stage: String,
    pub(super) platform: String,
    pub(super) namespace: String,
    pub(super) native: String,
    pub(super) account: String,
    pub(super) from: Option<i64>,
    pub(super) until: Option<i64>,
    /// Nobody else ever held it, so no time is needed to tell whose it was.
    pub(super) only: bool,
}
impl Held {
    pub(super) fn at(&self, platform: &str, namespace: &str, at: Option<i64>) -> bool {
        self.platform == platform
            && self.namespace == namespace
            && match at {
                Some(at) => {
                    self.from.is_none_or(|from| at >= from)
                        && self.until.is_none_or(|until| at < until)
                }
                None => self.only,
            }
    }

    fn within(&self, place: Place<'_>) -> bool {
        place.platform.is_none_or(|p| p == self.platform)
            && place.namespace.is_none_or(|n| n == self.namespace)
    }
}

type Stage = (
    String,
    String,
    String,
    String,
    String,
    Option<i64>,
    Option<i64>,
    bool,
);

/// The stages a condition over one JSON list selects.
pub(super) async fn stages(
    db: &mut SqliteConnection,
    which: &str,
    list: &str,
) -> Result<Vec<Held>> {
    // The first holder's unknown start is unbounded; a later holder's is when it was first seen.
    let rows: Vec<Stage> = sqlx::query_as(&format!(
        "SELECT s.id,a.platform,a.namespace,a.native,a.id,
           CASE WHEN s.previous IS NULL THEN s.started_at ELSE coalesce(s.started_at,s.first_observed) END,
           s.ended_at,(SELECT count(*) FROM assignments every WHERE every.account_id=a.id)=1
         FROM assignments s JOIN accounts a ON a.id=s.account_id
         WHERE {which} IN(SELECT value FROM json_each(?)) ORDER BY s.id",
    ))
    .bind(list)
    .fetch_all(db)
    .await?;
    Ok(rows
        .into_iter()
        .map(
            |(stage, platform, namespace, native, account, from, until, only)| Held {
                stage,
                platform,
                namespace,
                native,
                account,
                from,
                until,
                only,
            },
        )
        .collect())
}

pub(super) async fn held(db: &mut SqliteConnection, people: &str) -> Result<Vec<Held>> {
    stages(db, "s.original_person", people).await
}

pub(super) fn numbers(held: &[Held]) -> Result<String> {
    Ok(serde_json::to_string(
        &held.iter().map(|h| &h.native).collect::<BTreeSet<_>>(),
    )?)
}

/// The stages in which anybody else held one of the same numbers, on any platform.
pub(super) async fn others(db: &mut SqliteConnection, held: &[Held]) -> Result<Vec<Held>> {
    let mut others = stages(db, "a.native", &numbers(held)?).await?;
    others.retain(|other| held.iter().all(|h| h.stage != other.stage));
    Ok(others)
}

/// Control receipts of other operators, each by the numbers the person held when it was written. A receipt
/// that does not say where a number was held keeps one that somebody else also held then.
pub(super) async fn scrub_receipts(
    db: &mut SqliteConnection,
    held: &[Held],
    others: &[Held],
) -> Result<()> {
    let rows: Vec<(String, String)> = sqlx::query_as(
        "SELECT r.key,r.value FROM core_meta r WHERE r.key LIKE 'control-receipt:%'
         AND EXISTS(SELECT 1 FROM json_each(?) n WHERE instr(r.value,n.value)>0) ORDER BY r.key",
    )
    .bind(numbers(held)?)
    .fetch_all(&mut *db)
    .await?;
    for (key, raw) in rows {
        let mut receipt: Value = serde_json::from_str(&raw)?;
        let at = receipt["updated_at"]
            .as_str()
            .and_then(|at| chrono::DateTime::parse_from_rfc3339(at).ok())
            .map(|at| at.timestamp_millis());
        let before = receipt["result"].clone();
        redact_field(
            "result",
            &mut receipt["result"],
            Place::default(),
            &|place| numbers_at(held, others, place, at),
        );
        if receipt["result"] != before {
            sqlx::query("UPDATE core_meta SET value=? WHERE key=?")
                .bind(receipt.to_string())
                .bind(key)
                .execute(&mut *db)
                .await?;
        }
    }
    Ok(())
}

/// The numbers that were the person's and nobody else's at one time, as far as the place is known.
fn numbers_at(held: &[Held], others: &[Held], place: Place<'_>, at: Option<i64>) -> Names {
    let rivals = |h: &Held, at: Option<i64>| {
        others.iter().any(|other| {
            other.native == h.native
                && other.within(place)
                && at.is_none_or(|at| other.at(&other.platform, &other.namespace, Some(at)))
        })
    };
    held.iter()
        .filter(|h| h.within(place))
        .filter(|h| {
            !rivals(h, None)
                || at.is_some_and(|at| {
                    h.at(&h.platform, &h.namespace, Some(at)) && !rivals(h, Some(at))
                })
        })
        .map(|h| h.native.clone())
        .collect()
}

#[cfg(test)]
mod tests {
    use super::super::text::MARKER;
    use super::*;
    use serde_json::json;

    fn stage(place: (&str, &str), from: Option<i64>, until: Option<i64>, only: bool) -> Held {
        Held {
            stage: format!("{place:?}{from:?}"),
            platform: place.0.into(),
            namespace: place.1.into(),
            native: "1001".into(),
            account: "x".into(),
            from,
            until,
            only,
        }
    }

    #[test]
    fn a_receipt_loses_only_what_was_the_persons_when_it_was_written() {
        let held = [stage(("qq", "n"), None, Some(200), false)];
        let others = [
            stage(("qq", "n"), Some(200), None, false),
            stage(("telegram", "n"), Some(150), None, false),
        ];
        let at = |platform, at| {
            let place = Place {
                platform,
                namespace: None,
            };
            !numbers_at(&held, &others, place, at).is_empty()
        };
        assert!(at(None, Some(100)));
        assert!(!at(None, Some(160)));
        assert!(at(Some("qq"), Some(160)));
        assert!(!at(Some("telegram"), Some(100)));
        assert!(!at(Some("qq"), Some(200)));
        assert!(!at(Some("qq"), None));
        assert!(!numbers_at(&held, &[], Place::default(), None).is_empty());
        let mut result = json!({"revision":1001,"result_revision":"1001","user_id":1001,"note":"问 1001",
            "accounts":[{"platform":"telegram","native":"1001"},{"platform":"qq","native":"1001"}]});
        redact_field("result", &mut result, Place::default(), &|place| {
            numbers_at(&held, &others, place, Some(100))
        });
        assert_eq!(
            result,
            json!({"revision":1001,"result_revision":"1001","user_id":MARKER,"note":format!("问 {MARKER}"),
                "accounts":[{"platform":"telegram","native":"1001"},{"platform":"qq","native":MARKER}]})
        );
    }

    #[test]
    fn a_receipt_that_names_the_account_space_is_cleaned_there_and_nowhere_else() {
        let held = [stage(("qq", "a"), None, None, true)];
        let others = [stage(("qq", "b"), None, None, true)];
        let mut result = json!({"changes":[
            {"platform":"qq","namespace":"a","account":"1001","count":"1001"},
            {"platform":"qq","namespace":"b","account":"1001"},
            {"platform":"qq","account":"1001"},
            {"platform":"qq","namespace":"a","linked":{"account":1001},"elsewhere":{"platform":"telegram","account":"1001"}}]});
        redact_field("result", &mut result, Place::default(), &|place| {
            numbers_at(&held, &others, place, Some(100))
        });
        assert_eq!(
            result,
            json!({"changes":[
                {"platform":"qq","namespace":"a","account":MARKER,"count":"1001"},
                {"platform":"qq","namespace":"b","account":"1001"},
                {"platform":"qq","account":"1001"},
                {"platform":"qq","namespace":"a","linked":{"account":MARKER},"elsewhere":{"platform":"telegram","account":"1001"}}]})
        );
    }

    #[test]
    fn a_number_belongs_to_whoever_held_it_then() {
        let first = stage(("qq", "n"), None, Some(200), false);
        assert!(first.at("qq", "n", Some(199)));
        assert!(!first.at("qq", "n", Some(200)));
        assert!(!first.at("qq", "other", Some(1)));
        assert!(!first.at("qq", "n", None));
        assert!(stage(("qq", "n"), Some(5), None, true).at("qq", "n", None));
    }
}
