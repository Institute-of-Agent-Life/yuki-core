use crate::{
    Result,
    gateway::qq::Hub,
    ingress::admit::{self, Frame, Segment},
    store::Store,
};
use sqlx::SqliteConnection;
use std::{collections::BTreeMap, sync::Arc};
use tokio::{
    sync::{OwnedSemaphorePermit, Semaphore},
    time::Instant,
};

/// The places recordings are transcribed in, and the line in front of them.
#[derive(Clone)]
pub(crate) struct Places {
    running: Arc<Semaphore>,
    pending: Option<Arc<Semaphore>>,
}
/// Held until the recording is settled.
type Place = (OwnedSemaphorePermit, Option<OwnedSemaphorePermit>);
impl Places {
    /// `pending` counts the recordings in a place too, as upstream does; without it none waits.
    pub(crate) fn new(running: usize, pending: Option<usize>) -> Self {
        Self {
            running: Arc::new(Semaphore::new(running)),
            pending: pending.map(|count| Arc::new(Semaphore::new(count))),
        }
    }
    async fn enter(&self, deadline: Instant) -> Option<Place> {
        let Some(pending) = &self.pending else {
            let running = self.running.clone().try_acquire_owned().ok()?;
            return Some((running, None));
        };
        let line = pending.clone().try_acquire_owned().ok()?;
        let running = tokio::time::timeout_at(deadline, self.running.clone().acquire_owned())
            .await
            .ok()?
            .ok()?;
        Some((running, Some(line)))
    }
}

/// The messages whose recordings a turn waited for, and what kept those without a transcript from having one.
pub(crate) type Unheard = BTreeMap<i64, &'static str>;

/// What upstream's asr/service.py `_ERRORS` says of a recording that was not heard.
pub(crate) fn unheard(reason: &str) -> &'static str {
    match reason {
        "disabled" => "语音识别未开启",
        "not_configured" => "语音识别服务尚未配置或鉴权失败，请联系管理员",
        "busy" => "语音识别正忙，请稍后重试",
        "timeout" => "语音识别超时，请稍后重试",
        "resource_unavailable" => "无法读取这条语音，请重新发送",
        _ => "语音识别暂时失败，请稍后重试或发送文字",
    }
}

pub(super) const MISSING: &str =
    "SELECT i.event,s.slot,x.original_actor,
       s.state IN('unprepared','cached') AND coalesce(s.expires>unixepoch('subsec')*1000,1) AS eligible
     FROM main_inputs i JOIN executions x ON x.id=i.execution
     JOIN media_sources s ON s.event=i.event
     WHERE i.execution=? AND NOT i.consumed AND x.original_actor IS NOT NULL
     AND s.kind IN('audio','record')
     AND NOT EXISTS(SELECT 1 FROM invalidated_sources f WHERE f.source=i.event)
     AND NOT EXISTS(SELECT 1 FROM history_transcripts t WHERE t.source=s.event AND t.segment=s.segment)
     ORDER BY i.event,s.slot";

/// Answers each message that is only a recording nobody could transcribe with why, and gives the turn the rest (upstream
/// services/processor.py `_audio_failed`: no words, no other attachment, nothing heard). The model is not asked about it.
pub(super) async fn failed(
    conn: &mut SqliteConnection,
    fresh: Vec<i64>,
    audio: Option<&Unheard>,
) -> Result<Vec<i64>> {
    let mut rest = Vec::with_capacity(fresh.len());
    for event in fresh {
        if !alone(conn, event).await? {
            rest.push(event);
            continue;
        }
        let reason = audio.map_or("disabled", |all| {
            all.get(&event).copied().unwrap_or_default()
        });
        // One that joined this turn is answered as its own sender's.
        for statement in [
            "UPDATE main_inputs SET consumed=1 WHERE event=?1 AND execution=(SELECT id FROM executions WHERE source=?1)",
            "DELETE FROM main_inputs WHERE event=?1 AND NOT consumed",
        ] {
            sqlx::query(statement)
                .bind(event)
                .execute(&mut *conn)
                .await?;
        }
        let claim = admit::claim(conn, event).await?;
        sqlx::query("INSERT INTO limited_inputs(event,execution,notice) VALUES(?,?,?)")
            .bind(event)
            .bind(claim["execution"].as_str().ok_or("missing execution")?)
            .bind(format!("{}。", unheard(reason)))
            .execute(&mut *conn)
            .await?;
    }
    Ok(rest)
}

async fn alone(conn: &mut SqliteConnection, event: i64) -> Result<bool> {
    let nothing: Option<String> = sqlx::query_scalar(
        "SELECT e.envelope FROM events e WHERE e.id=?1
         AND EXISTS(SELECT 1 FROM media_sources WHERE event=?1 AND kind IN('audio','record') AND state!='erased')
         AND NOT EXISTS(SELECT 1 FROM media_sources WHERE event=?1 AND kind IN('image','video','file'))
         AND NOT EXISTS(SELECT 1 FROM history_transcripts WHERE source=?1)",
    )
    .bind(event)
    .fetch_optional(&mut *conn)
    .await?;
    let Some(frame) = nothing.and_then(|raw| serde_json::from_str::<Frame>(&raw).ok()) else {
        return Ok(false);
    };
    let said = frame.segments.iter().any(|segment| {
        matches!(segment, Segment::Media { kind, .. } if matches!(kind.as_str(), "audio" | "record"))
    });
    Ok(said
        && crate::ingress::reading::words(conn, &frame)
            .await?
            .trim()
            .is_empty())
}

/// Only fresh audio in an admitted human turn uses the decoder or paid route.
/// Keep the bounded wait outside the writer and out of other Main lanes.
pub(super) async fn prepare(
    store: &Store,
    gateway: &Hub,
    exec: &str,
    processor: &str,
    deadline: Instant,
) -> Result<Unheard> {
    let inputs: Vec<(i64, i64, String, bool)> = sqlx::query_as(MISSING)
        .bind(exec)
        .fetch_all(store.readers())
        .await?;
    let every = |reason| -> Unheard { inputs.iter().map(|item| (item.0, reason)).collect() };
    if inputs.is_empty() || Instant::now() >= deadline {
        return Ok(every("timeout"));
    }
    if crate::host::grants::methods()["methods"]
        .get("media.process")
        .is_none()
    {
        return Ok(every("not_configured"));
    }
    let Some(host) = store.host.as_ref() else {
        return Ok(every("not_configured"));
    };
    // An unavailable processor must not fetch an attachment or claim a model slot.
    let revision: Option<String> = sqlx::query_scalar(
        "SELECT i.revision FROM host_installations i
         JOIN events e ON e.id=(SELECT source FROM executions WHERE id=?1)
         WHERE i.plugin=?2 AND i.online AND i.enabled
         AND NOT EXISTS(SELECT 1 FROM owner_erasures f WHERE f.owner=i.plugin AND f.proof IS NULL)
         AND (SELECT count(DISTINCT g.value) FROM json_each(i.grants) g
              WHERE g.value IN('media.process','media.open','llm.complete','llm.result','forget.owner'))=5
         AND EXISTS(SELECT 1 FROM host_aux_routes r JOIN json_each(r.body,'$.entries') entries
              WHERE r.plugin=i.plugin AND r.revision=i.revision AND entries.value=e.entry_id
              AND EXISTS(SELECT 1 FROM json_each(r.body,'$.origins') v WHERE v.value='call')
              AND EXISTS(SELECT 1 FROM json_each(r.body,'$.purposes') v WHERE v.value='transcript')
              AND EXISTS(SELECT 1 FROM json_each(r.body,'$.media') v WHERE v.value='audio'))",
    )
    .bind(exec)
    .bind(processor)
    .fetch_optional(store.readers())
    .await?;
    let Some(revision) = revision else {
        return Ok(every("not_configured"));
    };
    let mut expected = every("resource_unavailable");
    // What stops the first recording stops those after it.
    let rest = |expected: &mut Unheard, from: i64, reason| {
        for (_, held) in expected.range_mut(from..) {
            *held = reason;
        }
    };
    for (event, slot, actor, _) in inputs.iter().filter(|item| item.3) {
        let (event, slot) = (*event, *slot);
        // Leave a slot for the foreground request when ASR is optional.
        let spare_slot: bool = sqlx::query_scalar(
            "SELECT b.max_requests-b.reserved_requests>1
             FROM budget_members m JOIN root_budgets b USING(root) WHERE m.execution=?",
        )
        .bind(exec)
        .fetch_one(store.readers())
        .await?;
        if !spare_slot || Instant::now() >= deadline {
            let reason = if spare_slot { "timeout" } else { "busy" };
            rest(&mut expected, event, reason);
            break;
        }
        let Some(permit) = store.audio_preparation.enter(deadline).await else {
            let late = Instant::now() >= deadline;
            rest(&mut expected, event, if late { "timeout" } else { "busy" });
            break;
        };
        let selected = tokio::time::timeout_at(deadline, async {
            let mut read = store.readers().begin().await?;
            crate::history::authorize_audio_source(&mut read, exec, actor, event).await?;
            read.rollback().await?;
            crate::media::acquire(store, gateway, exec, actor, event, slot, None).await
        })
        .await;
        match selected {
            Ok(Ok(_)) => {}
            Ok(Err(_)) => continue,
            Err(_) => {
                rest(&mut expected, event, "timeout");
                break;
            }
        }
        let host = host.clone();
        let store = store.clone();
        let processor = processor.to_owned();
        let revision = revision.clone();
        let exec = exec.to_owned();
        // Main may stop waiting while the original Host call still owns an
        // in-flight model request. Hold its slot through native settlement.
        let task = tokio::spawn(async move {
            let _permit = permit;
            let _ = host
                .transcribe(&store, &processor, revision, &exec, event, slot)
                .await;
        });
        expected.insert(event, "failed");
        let ended = tokio::time::timeout_at(deadline, task).await;
        if !matches!(ended, Ok(Ok(()))) {
            let reason = if ended.is_err() { "timeout" } else { "failed" };
            rest(&mut expected, event, reason);
            break;
        }
    }
    Ok(expected)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[tokio::test]
    async fn a_recording_waits_only_while_the_line_has_room() {
        let soon = || Instant::now() + Duration::from_millis(20);
        let places = Places::new(1, None);
        let first = places.enter(soon()).await;
        assert!(first.is_some() && places.enter(soon()).await.is_none());

        let places = Places::new(1, Some(2));
        let first = places.enter(soon()).await.unwrap();
        assert!(places.enter(soon()).await.is_none());
        let later = Instant::now() + Duration::from_secs(5);
        let waiting = tokio::spawn({
            let places = places.clone();
            async move { places.enter(later).await.is_some() }
        });
        while places.pending.as_ref().unwrap().available_permits() > 0 {
            tokio::task::yield_now().await;
        }
        assert!(places.enter(later).await.is_none());
        assert!(!waiting.is_finished());
        drop(first);
        assert!(waiting.await.unwrap());
    }
}
