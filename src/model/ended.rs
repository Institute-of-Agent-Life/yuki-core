//! Why a request that is not asked again ended, under the name the oracle gives it (`llm/base.py`): the
//! reason its Work failed with, and what an operator and the watchdog read of it.

use super::answered;
use crate::Result;
use sqlx::{Row, SqliteConnection};

pub(crate) const INVALID: &str = "LLMInvalidResponseError";
pub(crate) const NATIVE: &str = "LLMNativeToolError";
pub(crate) const UNSUPPORTED: &str = "LLMUnsupportedFeatureError";
/// No usable profile, or none of its key.
pub(crate) const UNCONFIGURED: &str = "LLMConfigurationError";
const UNAVAILABLE: &str = "LLMUnavailableError";
/// Yuki cut her own request; its Work asks again.
pub(crate) const CANCELLED: &str = "activation_cancelled";
/// The process died while its request was out.
pub(crate) const LOST: &str = "work_response_not_persisted";

/// Why `logical` got no answer to go on from: that of the last attempt that sent something, if any did.
/// Nothing when its provider answered in full, and what stopped it is the turn's own authority.
pub(crate) async fn reason(
    conn: &mut SqliteConnection,
    logical: &str,
) -> Result<Option<&'static str>> {
    let attempts = sqlx::query(
        "SELECT t.state,t.refusal,t.diagnostic,t.response,r.native_tools FROM model_attempts t
         JOIN model_requests r ON r.id=t.logical WHERE t.logical=? ORDER BY t.ordinal",
    )
    .bind(logical)
    .fetch_all(conn)
    .await?;
    let mut last: Option<(&sqlx::sqlite::SqliteRow, bool)> = None;
    for row in &attempts {
        let refusal: Option<&str> = row.try_get("refusal")?;
        let sent = !matches!(refusal, Some("not_sent" | "credential_missing"));
        if sent || last.is_none_or(|(_, sent)| !sent) {
            last = Some((row, sent));
        }
    }
    let Some((row, sent)) = last else {
        return Ok(None);
    };
    let name = named(
        row.try_get("state")?,
        row.try_get("refusal")?,
        row.try_get("diagnostic")?,
        row.try_get("response")?,
    );
    let native = sent && row.try_get::<bool, _>("native_tools")?;
    Ok(name.map(|name| if native { searched(name) } else { name }))
}

fn named(
    state: &str,
    refusal: Option<&str>,
    diagnostic: Option<&str>,
    response: Option<&str>,
) -> Option<&'static str> {
    Some(match (state, refusal) {
        ("rejected", Some("connect_failed")) if diagnostic == Some("connect_timeout") => {
            "LLMTimeoutError"
        }
        ("rejected", Some("unavailable" | "gateway_timeout" | "connect_failed" | "not_sent")) => {
            UNAVAILABLE
        }
        ("rejected", Some("rate_limited")) => "LLMRateLimitError",
        ("rejected", Some("authentication")) => "LLMAuthenticationError",
        ("rejected", Some("quota_exhausted")) => "LLMQuotaExhaustedError",
        ("rejected", Some("model_unavailable")) => "LLMModelUnavailableError",
        ("rejected", Some("invalid_request")) => "LLMInvalidRequestError",
        ("rejected", Some("credential_missing")) => UNCONFIGURED,
        ("rejected", _) => "LLMError",
        ("unknown" | "dispatched", _) => match diagnostic {
            Some("timeout") => "LLMTimeoutError",
            None | Some("interrupted") => LOST,
            Some(super::retry::CUT) => CANCELLED,
            Some(_) => UNAVAILABLE,
        },
        _ => match response.and_then(answered::incomplete) {
            Some(cut) if cut["incomplete_reason"] == "max_output_tokens" => {
                "LLMIncompleteResponseError"
            }
            None if diagnostic.is_none() => return None,
            None => refused_whole(response.unwrap_or_default()),
            Some(_) => INVALID,
        },
    })
}

/// An answer that came whole and says itself that there is none.
fn refused_whole(response: &str) -> &'static str {
    let body: serde_json::Value = serde_json::from_str(response).unwrap_or_default();
    if body["candidates"][0]["finishReason"] == "MALFORMED_FUNCTION_CALL" {
        "LLMMalformedFunctionCallError"
    } else if body["status"] == "failed" {
        UNAVAILABLE
    } else {
        INVALID
    }
}

/// What the provider searched itself may have been done whatever became of the answer.
fn searched(name: &'static str) -> &'static str {
    match name {
        "LLMTimeoutError" | "LLMRateLimitError" | UNAVAILABLE => NATIVE,
        "LLMMalformedFunctionCallError" => INVALID,
        other => other,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_request_that_ended_has_the_name_the_original_gives_it() {
        let cut = r#"{"choices":[{"finish_reason":"length","message":{"content":"a"}}]}"#;
        for (state, refusal, diagnostic, response, name) in [
            (
                "rejected",
                Some("quota_exhausted"),
                None,
                None,
                Some("LLMQuotaExhaustedError"),
            ),
            (
                "rejected",
                Some("gateway_timeout"),
                None,
                None,
                Some(UNAVAILABLE),
            ),
            ("rejected", Some("rejected"), None, None, Some("LLMError")),
            (
                "unknown",
                None,
                Some("timeout"),
                None,
                Some("LLMTimeoutError"),
            ),
            (
                "unknown",
                None,
                Some("body_interrupted"),
                None,
                Some(UNAVAILABLE),
            ),
            ("unknown", None, None, None, Some(LOST)),
            (
                "response_held",
                None,
                Some("invalid_or_incomplete_choice"),
                Some(cut),
                Some("LLMIncompleteResponseError"),
            ),
            (
                "response_held",
                None,
                Some("invalid_or_incomplete_choice"),
                Some("{}"),
                Some(INVALID),
            ),
            (
                "response_held",
                None,
                Some("invalid_or_incomplete_choice"),
                Some(r#"{"candidates":[{"finishReason":"MALFORMED_FUNCTION_CALL"}]}"#),
                Some("LLMMalformedFunctionCallError"),
            ),
            ("response_held", None, None, Some("{}"), None),
        ] {
            assert_eq!(
                named(state, refusal, diagnostic, response),
                name,
                "{state} {refusal:?} {diagnostic:?}"
            );
        }
        assert_eq!(searched("LLMTimeoutError"), NATIVE);
        assert_eq!(searched("LLMAuthenticationError"), "LLMAuthenticationError");
    }
}
