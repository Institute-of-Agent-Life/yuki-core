use super::{Change, Route, jev, write};
use crate::{
    Result,
    model::{attempt, chain, chat::Task},
    runtime::main,
    store::Store,
};
use serde_json::json;

pub(super) async fn run(
    store: &Store,
    plugin: &str,
    generation: &str,
    request: &str,
) -> Result<()> {
    // Check original credential availability before recording a physical dispatch.
    // A cold restart with a rotated key holds the original request without buying another attempt.
    if let Some(value) = sqlx::query_scalar::<_,String>(
        "SELECT m.value FROM core_meta m JOIN host_aux_requests q ON m.key='aux-model-profile:'||q.logical WHERE q.id=? AND q.plugin=?",
    ).bind(request).bind(plugin).fetch_optional(store.readers()).await? {
        let mut profile: main::Config = serde_json::from_str(&value)?;
        crate::model::profile_store::runtime::ready(store, &mut profile)?;
    }
    let foreground = super::super::maintenance::reflection_foreground(store);
    let dispatch = |next: Option<crate::model::attempt::Hop>| {
        let granted = write(
            store,
            Change::Dispatch {
                plugin: plugin.into(),
                generation: generation.into(),
                request: request.into(),
                reflection_budget: store.reflection_budget.clone(),
                foreground: foreground.clone(),
                next: next.map(Box::new),
            },
        );
        async move {
            let permit = granted.await?;
            // A walk stopped for the foreground answers as a deferral, and goes on when called again.
            if permit["stopped"] == "deferred" {
                return Err(super::super::maintenance::ReflectionDeferred.into());
            }
            Ok(permit)
        }
    };
    let place = &chain::place().await;
    let permit = dispatch(None).await?;
    if permit["dispatch_now"] != true {
        return Ok(());
    }
    #[cfg(test)]
    crate::store::tests::commit_barrier("aux-dispatched-before-http").await;
    // From here this call alone walks the chain, so its end is the end of the request, however it comes.
    let walked: Result<()> = async {
        let mut route: Route = serde_json::from_value(permit["route"].clone())?;
        crate::model::profile_store::runtime::ready(store, &mut route.profile)?;
        let task: Option<Task> = serde_json::from_value(permit["task"].clone())?;
        let timeout = match &route.jev {
            Some(jev) => Some(jev.timeout()?),
            None if permit["reflection"] == true => crate::settings::get().reflection.timeout,
            None if permit["transcript"] == true => crate::settings::get().audio.timeout,
            None => None,
        };
        // Upkeep reads and writes far more than a plugin's question does, and nobody waits for it.
        let patience = if permit["upkeep"] == true { 180 } else { 30 };
        let client = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .connect_timeout(chain::CONNECT_TIMEOUT)
            .timeout(timeout.unwrap_or(std::time::Duration::from_secs(patience)))
            .build()?;
        let jev = route.jev.is_some();
        let walked = chain::walk(
            store,
            &route.profile,
            permit,
            chain::Caller {
                fixed: jev,
                finish: chain::finished,
                incomplete: "auxiliary_incomplete_response",
            },
            |hop| dispatch(Some(hop)),
            |hop, raw, permit| {
                let client = &client;
                let preempted = foreground
                    .clone()
                    .zip(permit["foreground_generation"].as_u64());
                async move {
                    let physical = chain::send_in(place, client, &hop, &raw);
                    match preempted {
                        Some(((active, _), generation)) => tokio::select! {
                            biased;
                            () = active.foreground_since(generation) => None,
                            exchange = physical => Some(exchange),
                        },
                        None => Some(physical.await),
                    }
                }
            },
            |hop, body| {
                if jev {
                    jev::usage(body)
                } else {
                    hop.protocol.usage(body)
                }
            },
        )
        .await?;
        let chain::Answer {
            attempt,
            cfg: profile,
            request: raw,
            status,
            bytes,
        } = match walked {
            chain::Walk::Answer(answer) => *answer,
            chain::Walk::Settled => return Ok(()),
            chain::Walk::Interrupted => {
                return Err(super::super::maintenance::ReflectionDeferred.into());
            }
        };
        let body = String::from_utf8_lossy(&bytes).into_owned();
        let usage = if jev {
            jev::usage(&body)
        } else {
            profile.protocol.usage(&body)
        }
        .to_string();
        let action = if status != 200 {
            attempt::Action::Rejected {
                attempt,
                status: status.into(),
                unbilled_before_model: false,
                body,
                usage,
                retry_after: None,
            }
        } else if if let Some(jev) = &route.jev {
            jev.result(&body).is_err()
        } else {
            let protocol = profile.protocol;
            !protocol.complete(&serde_json::from_str(&body).unwrap_or_default())
                || protocol
                    .decode(&body, task.as_ref(), &profile, &serde_json::from_str(&raw)?)
                    .is_err()
        } {
            attempt::Action::Hold {
                attempt,
                body,
                usage,
                partial_bytes: None,
                diagnostic: "auxiliary_invalid_output".into(),
                unknown: false,
                status: 200,
            }
        } else {
            attempt::Action::Response {
                attempt,
                body,
                usage,
                intents: json!([]).to_string(),
            }
        };
        attempt::invoke(store, action).await?;
        #[cfg(test)]
        crate::store::tests::commit_barrier("aux-response-before-reply").await;
        Ok(())
    }
    .await;
    let ended = write(
        store,
        Change::Ended {
            request: request.into(),
        },
    )
    .await;
    walked?;
    ended.map(|_| ())
}
