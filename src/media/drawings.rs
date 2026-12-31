//! What a drawing needs of the media roots: its references' bytes, the directory its pictures go
//! to, and a picture the vendor answered with an address for.
use super::{Bound, MAX_BYTES, Root, Snapshot, acquire, environment_snapshot, handles, runtime};
use crate::{
    Result,
    gateway::qq::Hub,
    model::drawing::Change,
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

/// Where a picture called `full` is written before it has its name: beside it, under a name of its own.
fn draft(full: &str) -> String {
    format!(".{full}")
}
/// The names a picture may get. `full` begins with its run's whole id, and the short one with the first of it.
fn names(full: &str) -> [String; 2] {
    [format!("{}{}", &full[..8], &full[36..]), full.to_owned()]
}

/// Writes one picture beside the others and returns the name it got and the path Yuki knows it by.
/// It gets its name whole and never replaces a file, so a drawing whose short name is taken is kept under `full`,
/// which no other run has. The records name the draft before it is there, and then the file it became.
pub(crate) async fn keep(
    store: &Store,
    run: &str,
    full: String,
    picture: Arc<Snapshot>,
) -> Result<(String, String)> {
    let kept = |name: String| Change::Kept {
        run: run.into(),
        name,
        digest: picture.digest.clone(),
    };
    let draft = draft(&full);
    change(store, kept(draft.clone())).await?;
    let (rt, data, name) = (runtime(store)?.clone(), picture.clone(), draft.clone());
    let file = tokio::task::spawn_blocking(move || -> Result<String> {
        let directory = rt.inputs.directory(DIRECTORY)?;
        directory.stage(&name, &data.data)?;
        // A configured workspace is also the environment's, which runs under another account.
        if rt.published {
            directory.share(&name)?;
        }
        for file in names(&full) {
            if directory.publish(&name, &file)? {
                directory.sync()?;
                return Ok(file);
            }
        }
        Err("drawing name taken".into())
    })
    .await??;
    change(store, kept(file.clone())).await?;
    let rt = runtime(store)?.clone();
    // What is left of it otherwise is tidied away.
    let _ =
        tokio::task::spawn_blocking(move || rt.inputs.directory(DIRECTORY)?.unlink(&draft)).await;
    let path = format!("/workspace/{DIRECTORY}/{file}");
    Ok((file, path))
}

async fn change(store: &Store, change: Change) -> Result<()> {
    store
        .write(crate::store::Mutation::Drawing(Box::new(change)))
        .await?;
    Ok(())
}

/// Takes a drawing out of the directory. It is moved aside before it is looked at, so that what is removed is what was
/// looked at. A file that is no longer the drawing is Yuki's own and gets its name back.
fn remove(directory: &Root, name: &str, digest: &str) -> Result<()> {
    let aside = format!(".{name}.gone");
    let settle = || -> Result<()> {
        if let Some(found) = directory.snapshot_optional(&aside)? {
            if found.digest != digest {
                // Taken again meanwhile, the name is a later file's, which would have replaced this one.
                directory.publish(&aside, name)?;
            }
            directory.unlink(&aside)?;
        }
        Ok(())
    };
    // From a try that was cut off.
    settle()?;
    if directory
        .snapshot_optional(name)?
        .is_some_and(|found| found.digest == digest)
    {
        directory.rename(name, &aside)?;
        settle()?;
    }
    directory.sync()
}

/// The file a draft became, if its writer died before it recorded that. While the draft is there it is the same file;
/// where the draft moved, it is the recorded picture under one of its names that no other record has (`taken`).
fn became(directory: &Root, full: &str, digest: &str, taken: &[String]) -> Result<Option<String>> {
    let written = directory.file_identity_optional(&draft(full))?;
    for name in names(full) {
        let is_it = match written {
            Some(_) => directory.file_identity_optional(&name)? == written,
            None if taken.contains(&name) => false,
            None => directory
                .snapshot_optional(&name)?
                .is_some_and(|found| found.digest == digest),
        };
        if is_it {
            return Ok(Some(name));
        }
    }
    Ok(None)
}

/// The next forgotten drawings after `last` leave the workspace, and drafts whose writer is gone. One that cannot be
/// read now is met again on the next round and holds up no other.
async fn tidy(store: &Store, last: &mut (String, String)) -> Result<()> {
    const ROUND: usize = 32;
    let found: Vec<(String, String, String)> = sqlx::query_as(
        "SELECT f.run,f.name,f.digest FROM drawing_files f JOIN drawings d ON d.id=f.run
         WHERE (f.doomed OR substr(f.name,1,1)='.') AND d.state!='running' AND (f.run,f.name)>(?,?)
         ORDER BY f.run,f.name LIMIT 32",
    )
    .bind(&last.0)
    .bind(&last.1)
    .fetch_all(store.readers())
    .await?;
    *last = match found.last() {
        Some((run, name, _)) if found.len() == ROUND => (run.clone(), name.clone()),
        _ => Default::default(),
    };
    let mut failed = None;
    for (run, name, digest) in found {
        let done = async {
            if let Some(full) = name.strip_prefix('.') {
                // Its writer may have died just after it gave the picture its name: that file is the drawing's too.
                let taken: Vec<String> = sqlx::query_scalar(
                    "SELECT name FROM drawing_files WHERE run!=? AND name IN(SELECT value FROM json_each(?))",
                )
                .bind(&run)
                .bind(serde_json::to_string(&names(full))?)
                .fetch_all(store.readers())
                .await?;
                let (full, drawn) = (full.to_owned(), digest.clone());
                let file = files(store, move |directory| {
                    became(directory, &full, &drawn, &taken)
                })
                .await?;
                if let Some(Some(name)) = file {
                    let (run, digest) = (run.clone(), digest.clone());
                    change(store, Change::Kept { run, name, digest }).await?;
                }
                let draft = name.clone();
                files(store, move |directory| directory.unlink(&draft)).await?;
            } else {
                let file = name.clone();
                files(store, move |directory| remove(directory, &file, &digest)).await?;
            }
            change(store, Change::Tidied { run, name }).await
        };
        if let Err(error) = done.await {
            failed = Some(error);
        }
    }
    failed.map_or(Ok(()), Err)
}

/// Does something with the drawings' directory, if it is there.
async fn files<T: Send + 'static>(
    store: &Store,
    work: impl FnOnce(&Root) -> Result<T> + Send + 'static,
) -> Result<Option<T>> {
    let rt = runtime(store)?.clone();
    tokio::task::spawn_blocking(move || {
        if !rt.workspace.join(DIRECTORY).try_exists()? {
            return Ok(None);
        }
        work(&rt.inputs.directory(DIRECTORY)?).map(Some)
    })
    .await?
}

/// Looks for forgotten drawings while the Host runs, those an earlier process left among them.
pub(crate) async fn serve(store: Store, mut end: tokio::sync::watch::Receiver<bool>) {
    let mut interval = tokio::time::interval(Duration::from_secs(1));
    let mut last = Default::default();
    loop {
        tokio::select! {_=end.changed()=>break,_=interval.tick()=>{}}
        if let Err(error) = tidy(&store, &mut last).await {
            eprintln!("Forgotten drawing still in the workspace: {error}");
            tokio::time::sleep(Duration::from_secs(5)).await;
        }
    }
}

/// Downloads a picture from the short-lived address its vendor answered with. Only a configured
/// origin may be private; any other host must resolve to public addresses alone, and the
/// connection goes to the addresses that were checked. `allowed` judges every address before it is asked, those it is
/// sent on to among them.
pub(crate) async fn fetch(
    store: &Store,
    address: &str,
    allowed: impl Fn(&str) -> bool,
) -> Result<Vec<u8>> {
    if !allowed(address) {
        return Err("picture address not allowed".into());
    }
    if let Some(found) = runtime(store)?.direct(address, ANSWER).await? {
        return Ok(found.snapshot().await?.data);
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
            if !allowed(&next) {
                return Err("picture address not allowed".into());
            }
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_name_is_taken_once_and_only_the_drawing_itself_is_removed() {
        let dir = std::env::temp_dir().join(format!("yuki-drawings-{}", std::process::id()));
        std::fs::create_dir(&dir).unwrap();
        let root = Root::open(&dir).unwrap();
        let read = |name: &str| std::fs::read(dir.join(name)).ok();
        let drawn = Snapshot::new(b"drawn".to_vec()).unwrap();
        let [short, full] = names("6ccf1ac1-af55-5c6a-bcfd-02241e876715-1.png");
        assert_eq!(short, "6ccf1ac1-1.png");
        std::fs::write(dir.join(&short), b"drawn").unwrap();
        root.stage(&draft(&full), &drawn.data).unwrap();
        assert!(!root.publish(&draft(&full), &short).unwrap());
        assert!(root.publish(&draft(&full), &full).unwrap());
        root.unlink(&draft(&full)).unwrap();
        remove(&root, &full, &drawn.digest).unwrap();
        // The other drawing looks the same, and is not this one's file.
        assert_eq!((read(&full), read(&short)), (None, Some(b"drawn".to_vec())));
        // Changed since, also while an earlier try had it aside.
        std::fs::write(dir.join(format!(".{full}.gone")), b"Yuki's").unwrap();
        remove(&root, &full, &drawn.digest).unwrap();
        assert_eq!(read(&full), Some(b"Yuki's".to_vec()));
        assert_eq!(std::fs::read_dir(&dir).unwrap().count(), 2);
        drop(root);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_file_whose_draft_moved_is_found_by_its_bytes_unless_another_drawing_has_it() {
        let dir = std::env::temp_dir().join(format!("yuki-became-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir(&dir).unwrap();
        let root = Root::open(&dir).unwrap();
        let drawn = Snapshot::new(b"drawn".to_vec()).unwrap().digest;
        let name = "6ccf1ac1-af55-5c6a-bcfd-02241e876715-1.png";
        let [short, full] = names(name);
        let find = |taken: &[String]| became(&root, name, &drawn, taken);
        assert_eq!(find(&[]).unwrap(), None);
        std::fs::write(dir.join(&short), b"drawn").unwrap();
        assert_eq!(find(&[]).unwrap(), Some(short.clone()));
        let other = [short];
        std::fs::write(dir.join(&full), b"drawn").unwrap();
        assert_eq!(find(&other).unwrap(), Some(full.clone()));
        std::fs::write(dir.join(&full), b"Yuki's").unwrap();
        assert_eq!(find(&other).unwrap(), None);
        // One that cannot be read now is no answer: the record stays.
        std::fs::remove_file(dir.join(&full)).unwrap();
        std::fs::create_dir(dir.join(&full)).unwrap();
        assert!(find(&other).is_err());
        drop(root);
        std::fs::remove_dir_all(dir).unwrap();
    }
}
