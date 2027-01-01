use super::{Change, Hub, write};
use crate::{Result, gateway::qq, runtime::effects, store::Store};
use serde_json::json;
use std::sync::Arc;
use tokio::sync::watch;

async fn report(
    hub: &Hub,
    store: &Store,
    qq: &qq::Hub,
    operation: String,
    text: String,
    exec: &str,
    actor: &str,
) -> Result<Option<String>> {
    let notice = json!({"text":text});
    effects::invoke(
        store,
        effects::Action::Intent {
            execution: exec.into(),
            id: operation.clone(),
            actor: actor.into(),
            action: effects::Operation::External,
            target: "send".into(),
            payload: notice.to_string(),
            parent: None,
            ordinal: None,
        },
    )
    .await?;
    let receipt = match hub.deliver(store, exec, actor, &operation).await? {
        Some(out) => out,
        None => crate::social::deliver(store, qq, exec, &operation, actor).await?,
    };
    Ok(receipt["state"]
        .as_str()
        .filter(|state| matches!(*state, "confirmed" | "unknown" | "failed"))
        .map(str::to_owned))
}
pub async fn serve(hub: Arc<Hub>, store: Store, qq: qq::Hub, mut end: watch::Receiver<bool>) {
    let mut interval = tokio::time::interval(std::time::Duration::from_millis(250));
    loop {
        tokio::select! {_=end.changed()=>break,_=interval.tick()=>{}}
        let rows=sqlx::query_as::<_,(i64,String,String,String)>("SELECT c.event,c.path,c.execution,e.raw_actor FROM host_command_events c JOIN events e ON e.id=c.event
          WHERE c.state='unavailable' AND c.reply_state IS NULL AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id) ORDER BY c.event LIMIT 32").fetch_all(store.readers()).await;
        if let Ok(rows) = rows {
            for (event, path, exec, actor) in rows {
                let operation = format!("command-unavailable:{event}");
                let text = format!("{path} 暫時不可用。");
                if let Ok(Some(state)) =
                    report(&hub, &store, &qq, operation, text, &exec, &actor).await
                {
                    let _ = write(&store, Change::Reported(event, state)).await;
                }
            }
        }
        let rows=sqlx::query_as::<_,(i64,String,String,String)>("SELECT l.event,l.notice,l.execution,e.raw_actor FROM limited_inputs l JOIN events e ON e.id=l.event
          WHERE l.reply_state IS NULL AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id) ORDER BY l.event LIMIT 32").fetch_all(store.readers()).await;
        for (event, text, exec, actor) in rows.unwrap_or_default() {
            let operation = format!("input-limited:{event}");
            if let Ok(Some(state)) = report(&hub, &store, &qq, operation, text, &exec, &actor).await
            {
                let _ = write(&store, Change::LimitReported(event, state)).await;
            }
        }
    }
}
