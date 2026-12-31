//! What a drawing needs of the media roots: its references' bytes, the directory its pictures go
//! to, and a picture the vendor answered with an address for.
use super::{Bound, MAX_BYTES, Snapshot, acquire, environment_snapshot, handles, runtime};
use crate::{
    Result,
    gateway::qq::Hub,
    runtime::effects,
    store::Store,
    tools::{contract::Refusal, copy::Source},
};
use sqlx::SqliteConnection;
use std::{net::SocketAddr, sync::Arc, time::Duration};

const DIRECTORY: &str = "drawings";
/// What a vendor's own address may answer with, whichever way it is reached.
const ANSWER: Bound = Bound {
    bytes: MAX_BYTES,
    time: Duration::from_secs(60),
};

/// The original bytes view_file would look at, from the same three sources.
pub(crate) async fn reference(
    store: &Store,
    hub: &Hub,
    exec: &str,
    actor: &str,
    source: &Source,
) -> Result<Vec<u8>> {
    effects::authorize(&mut *store.readers().acquire().await?, exec, actor, true).await?;
    match source {
        Source::Path { path, .. } => {
            let data = environment_snapshot(store, path)
                .await
                .map_err(|_| Refusal::new("file_unavailable", "读不到这个文件"))?;
            Ok(data.data)
        }
        Source::Artifact(id) => sqlx::query_scalar(
            "SELECT b.bytes FROM media_versions v JOIN media_objects b ON b.digest=v.digest
             JOIN media_version_readers r ON r.version=v.id WHERE v.id=? AND r.reader=?",
        )
        .bind(id)
        .bind(exec)
        .fetch_optional(store.readers())
        .await?
        .ok_or_else(|| {
            Refusal::new(
                "artifact_not_found",
                "没有这个 artifact_id，或它的内容已经清理；用工具结果里原样给出的 ID",
            )
            .into()
        }),
        Source::Attachment { event, index } => {
            let missing = || {
                Refusal::new(
                    "attachment_not_found",
                    "这条消息没有该附件；先读聊天记录，用真实 event_id 与从 0 开始的 attachment",
                )
            };
            let found = handles::original(
                &mut *store.readers().acquire().await?,
                exec,
                actor,
                *event,
                *index,
            )
            .await
            .map_err(|_| missing())?;
            if found["state"] == "expired" {
                return Err(Refusal::new(
                    "attachment_expired",
                    "附件原件已过 24 小时保存期被清理，无法再读取",
                )
                .into());
            }
            let proof = acquire(store, hub, exec, actor, *event, *index, None)
                .await
                .map_err(|_| Refusal::new("attachment_unavailable", "附件原件暂时取不到"))?;
            let bytes: Option<Vec<u8>> =
                sqlx::query_scalar("SELECT bytes FROM media_objects WHERE digest=?")
                    .bind(proof["digest"].as_str())
                    .fetch_optional(store.readers())
                    .await?;
            bytes.ok_or_else(|| missing().into())
        }
    }
}

/// Makes the call depend on what its references came from, so erasing one reaches the drawing.
pub(crate) async fn depend(
    conn: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    sources: &[Source],
) -> Result<()> {
    for source in sources {
        match source {
            Source::Path { .. } => {}
            Source::Artifact(version) => {
                super::bind_version_sources(conn, exec, version).await?;
            }
            Source::Attachment { event, index } => {
                let found = handles::original(conn, exec, actor, *event, *index).await?;
                for id in [Some(*event), found["source"].as_i64()]
                    .into_iter()
                    .flatten()
                {
                    sqlx::query("INSERT OR IGNORE INTO main_dependencies VALUES(?,?)")
                        .bind(exec)
                        .bind(id)
                        .execute(&mut *conn)
                        .await?;
                }
            }
        }
    }
    Ok(())
}

/// Whether a picture could be kept now, asked before anything is paid for its sake.
pub(crate) async fn writable(store: &Store) -> Result<bool> {
    let rt = runtime(store)?.clone();
    tokio::task::spawn_blocking(move || {
        std::fs::create_dir_all(rt.workspace.join(DIRECTORY))?;
        rt.inputs.directory(DIRECTORY)?.writable()
    })
    .await?
}

/// Writes one picture beside the others and returns the name it got and the path Yuki knows it by.
/// A name is written once; an existing file is never replaced, so a drawing whose `name` is taken
/// is kept under `full`, which no other run has.
pub(crate) async fn keep(
    store: &Store,
    name: String,
    full: String,
    picture: Arc<Snapshot>,
) -> Result<(String, String)> {
    let rt = runtime(store)?.clone();
    let file = tokio::task::spawn_blocking(move || -> Result<String> {
        let directory = rt.inputs.directory(DIRECTORY)?;
        let file = match directory.stage(&name, &picture.data) {
            Ok(()) => name,
            Err(_) if directory.file(&name).is_ok() => {
                directory.stage(&full, &picture.data)?;
                full
            }
            Err(error) => return Err(error),
        };
        // A configured workspace is also the environment's, which runs under another account.
        if rt.published {
            directory.share(&file)?;
        }
        directory.sync()?;
        Ok(file)
    })
    .await??;
    let path = format!("/workspace/{DIRECTORY}/{file}");
    Ok((file, path))
}

/// Takes the drawings whose sources were forgotten out of the workspace. A file that is no longer the drawing, or no
/// longer there, is Yuki's own and stays as it is. One still being drawn may yet write its file, and waits.
pub(crate) async fn tidy(store: &Store) -> Result<()> {
    let doomed: Vec<(String, String, String)> = sqlx::query_as(
        "SELECT f.run,f.name,f.digest FROM drawing_files f JOIN drawings d ON d.id=f.run
         WHERE f.doomed AND d.state!='running' ORDER BY f.run,f.name LIMIT 32",
    )
    .fetch_all(store.readers())
    .await?;
    let mut kept = None;
    for (run, name, digest) in doomed {
        let rt = runtime(store)?.clone();
        let file = name.clone();
        let removed = tokio::task::spawn_blocking(move || -> Result<()> {
            if !rt.workspace.join(DIRECTORY).try_exists()? {
                return Ok(());
            }
            let directory = rt.inputs.directory(DIRECTORY)?;
            if directory
                .snapshot_optional(&file)?
                .is_some_and(|kept| kept.digest == digest)
            {
                directory.unlink(&file)?;
                directory.sync()?;
            }
            Ok(())
        })
        .await?;
        // One that cannot be read now is tried again and holds up no other.
        if let Err(error) = removed {
            kept = Some(error);
            continue;
        }
        let change = crate::model::drawing::Change::Tidied { run, name };
        store
            .write(crate::store::Mutation::Drawing(Box::new(change)))
            .await?;
    }
    kept.map_or(Ok(()), Err)
}

/// Looks for forgotten drawings while the Host runs, those an earlier process left among them.
pub(crate) async fn serve(store: Store, mut end: tokio::sync::watch::Receiver<bool>) {
    let mut interval = tokio::time::interval(Duration::from_secs(1));
    loop {
        tokio::select! {_=end.changed()=>break,_=interval.tick()=>{}}
        if let Err(error) = tidy(&store).await {
            eprintln!("Forgotten drawing still in the workspace: {error}");
            tokio::time::sleep(Duration::from_secs(5)).await;
        }
    }
}

/// Downloads a picture from the short-lived address its vendor answered with. Only a configured
/// origin may be private; any other host must resolve to public addresses alone, and the
/// connection goes to the addresses that were checked.
pub(crate) async fn fetch(store: &Store, address: &str) -> Result<Vec<u8>> {
    if let Some(found) = runtime(store)?.direct(address, ANSWER).await? {
        return Ok(found.data);
    }
    let mut next = address.to_owned();
    for _ in 0..4 {
        let (url, host) =
            crate::model::search::public_url(&next).ok_or("picture address is not public")?;
        let url = reqwest::Url::parse(&url)?;
        let port = url.port_or_known_default().ok_or("picture address port")?;
        let found: Vec<SocketAddr> = tokio::net::lookup_host((host.as_str(), port))
            .await?
            .collect();
        if found.is_empty()
            || !found
                .iter()
                .all(|a| crate::model::search::public_ip(a.ip()))
        {
            return Err("picture address is not public".into());
        }
        let client = reqwest::Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .resolve_to_addrs(url.host_str().ok_or("picture address host")?, &found)
            .timeout(ANSWER.time)
            .build()?;
        let mut response = client.get(url.clone()).send().await?;
        if response.status().is_redirection() {
            let target = response
                .headers()
                .get("location")
                .and_then(|v| v.to_str().ok())
                .ok_or("picture redirect")?;
            next = url.join(target)?.to_string();
            continue;
        }
        if !response.status().is_success() {
            return Err("picture address refused".into());
        }
        let mut bytes = Vec::new();
        while let Some(part) = response.chunk().await? {
            if part.len() > ANSWER.bytes - bytes.len() {
                return Err("media too large".into());
            }
            bytes.extend_from_slice(&part);
        }
        return Ok(bytes);
    }
    Err("picture redirect".into())
}
