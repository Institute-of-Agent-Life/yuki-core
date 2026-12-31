//! What is left of a save that did not come to its end.
//!
//! A save is prepared, then its files are replaced one after the other. An Admin client that lost its answer
//! sends the same request again and finishes it. A chat message is not sent again: its edit is finished when a
//! file was already replaced, and dropped when none was.
use super::{Kind, Record, Root, Service, files, finish, read_record, store_record};
use crate::{Result, operator::config::Actor};
use serde_json::{Value, json};
use sqlx::{Connection, SqliteConnection};
use std::path::Path;

const ACTIVE: &str = "SELECT value FROM core_meta WHERE key='model-profile-active-operation'";
/// Stands from the moment old records are rewritten until the log is cut, whichever start that takes.
const UNCUT: &str = "model-profile-log-uncut";

/// Marks a chat edit as under way in this process, however it ends.
pub(super) struct Live<'a>(&'a Service, String);
impl<'a> Live<'a> {
    pub(super) fn of(service: &'a Service, id: &str) -> Result<Self> {
        let mut live = service
            .live
            .lock()
            .map_err(|_| "configuration_unavailable")?;
        live.insert(id.to_owned());
        Ok(Self(service, id.to_owned()))
    }
}
impl Drop for Live<'_> {
    fn drop(&mut self) {
        if let Ok(mut live) = self.0.live.lock() {
            live.remove(&self.1);
        }
    }
}

async fn active(db: &mut SqliteConnection) -> Result<Option<(String, Record)>> {
    let Some(key) = sqlx::query_scalar::<_, String>(ACTIVE)
        .fetch_optional(&mut *db)
        .await?
    else {
        return Ok(None);
    };
    Ok(read_record(db, &key).await?.map(|record| (key, record)))
}

/// End the open chat edit when nothing in this process is making it.
pub(super) async fn abandoned(db: &mut SqliteConnection, service: &Service) -> Result<()> {
    let Some((_, record)) = active(db).await? else {
        return Ok(());
    };
    let Some(chat) = &record.chat else {
        return Ok(());
    };
    let live = service
        .live
        .lock()
        .map_err(|_| "configuration_unavailable")?
        .contains(&chat.request);
    if live {
        return Ok(());
    }
    let request = chat.request.clone();
    left(db, service, &request).await
}

/// End the chat edit of one request, if it is still open.
pub(super) async fn left(db: &mut SqliteConnection, service: &Service, id: &str) -> Result<()> {
    let Some((name, record)) = active(db).await? else {
        return Ok(());
    };
    if record.chat.as_ref().is_none_or(|chat| chat.request != id) {
        return Ok(());
    }
    let plan = record.plan.as_ref().ok_or("state_mismatch")?;
    let digest = |name: &str| -> Result<Option<String>> {
        Ok(service.root.snapshot_optional(name)?.map(|s| s.digest))
    };
    let parts = [
        (
            digest(files::SECRET_FILE)?,
            &plan.before_secrets,
            plan.secrets.as_ref(),
        ),
        (
            digest(&service.filename)?,
            &plan.before_configuration,
            Some(&plan.configuration),
        ),
    ];
    let known = parts
        .iter()
        .all(|(now, before, after)| now == *before || now.as_ref() == *after);
    let begun = parts
        .iter()
        .any(|(now, before, after)| now != *before && now.as_ref() == *after);
    let actor = Actor {
        namespace: record.actor.clone(),
        source_person: record.source_person.clone(),
    };
    if known && begun {
        finish(db, service, &actor, &name, id, record).await?;
        return Ok(());
    }
    // Nothing of it is in place, or somebody wrote the files by hand since: they stay as they are.
    files::discard(&service.root, &name)?;
    crate::operator::domain::model_dropped(db, &actor, Kind::Edit.method(), id).await?;
    sqlx::query("DELETE FROM core_meta WHERE key IN(?,'model-profile-active-operation')")
        .bind(&name)
        .execute(db)
        .await?;
    Ok(())
}

/// Version 1 kept the bytes of an open save, the secret file among them, in its record.
/// `root` is where the file is, when it is there to write.
async fn scrub(db: &mut SqliteConnection, root: Option<&Root>) -> Result<()> {
    let old: Vec<(String, String)> = sqlx::query_as(
        "SELECT key,value FROM core_meta WHERE CASE WHEN key LIKE 'model-profile-operation:%'
         THEN json_type(value,'$.plan.configuration')='array' ELSE 0 END",
    )
    .fetch_all(&mut *db)
    .await?;
    if old.is_empty() {
        return Ok(());
    }
    let open: Option<String> = sqlx::query_scalar(ACTIVE).fetch_optional(&mut *db).await?;
    if root.is_none() && old.iter().any(|(name, _)| open.as_ref() == Some(name)) {
        // Its bytes are nowhere else, and it may have replaced one file of two.
        return Err(crate::refused(
            "an earlier save of the model configuration was never finished, and its file is not there to write; make model_profiles_file writable again and start once more",
        ));
    }
    sqlx::query("INSERT INTO core_meta(key,value) VALUES(?,'1') ON CONFLICT(key) DO NOTHING")
        .bind(UNCUT)
        .execute(&mut *db)
        .await?;
    // The pages the old text stood on are overwritten, not only released.
    let secure: i64 = sqlx::query_scalar("PRAGMA secure_delete")
        .fetch_one(&mut *db)
        .await?;
    sqlx::query("PRAGMA secure_delete=ON")
        .fetch_all(&mut *db)
        .await?;
    for (name, value) in old {
        let mut value: Value = serde_json::from_str(&value)?;
        let plan = value["plan"].take();
        let bytes = |field: &str| -> Result<Option<Vec<u8>>> {
            Ok(serde_json::from_value(plan[field].clone())?)
        };
        let prepared = files::Prepared {
            before_configuration: serde_json::from_value(plan["before_configuration"].clone())?,
            before_secrets: serde_json::from_value(plan["before_secrets"].clone())?,
            configuration: bytes("configuration")?.ok_or("state_mismatch")?,
            secrets: bytes("secrets")?,
            revision: plan["revision"].as_u64().ok_or("state_mismatch")?,
        };
        if let Some(root) = root
            && open.as_ref() == Some(&name)
        {
            prepared.stage(root, &name)?;
        }
        value["plan"] = serde_json::to_value(prepared.plan())?;
        value["version"] = json!(2);
        let record: Record = serde_json::from_value(value)?;
        store_record(db, &name, &record).await?;
    }
    sqlx::query(if secure == 0 {
        "PRAGMA secure_delete=OFF"
    } else {
        "PRAGMA secure_delete=ON"
    })
    .fetch_all(db)
    .await?;
    Ok(())
}

/// Whether a name is one `files::staged` gives, whole. Anything else in the directory is somebody else's.
fn ours(name: &str) -> bool {
    name.strip_prefix(".profile-")
        .and_then(|rest| rest.strip_suffix(".tmp"))
        .and_then(|rest| rest.split_once('-'))
        .is_some_and(|(operation, part)| {
            operation.len() == 32
                && operation
                    .bytes()
                    .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
                && matches!(part, "secret" | "config")
        })
}

/// Remove the staged files of saves that are not open.
fn sweep(service: &Service, open: Option<&str>) -> Result<()> {
    let keep = open.map(files::staged).unwrap_or_default();
    let directory = Path::new(&service.target).parent();
    for entry in std::fs::read_dir(directory.ok_or("configuration_unavailable")?)? {
        let name = entry?.file_name();
        let Some(name) = name.to_str() else { continue };
        if ours(name) && !keep.iter().any(|k| k == name) {
            service.root.unlink(name)?;
        }
    }
    Ok(())
}

pub(super) async fn start(db: &mut SqliteConnection, service: &Service) -> Result<Value> {
    if service.root.writable()? {
        scrub(db, Some(&service.root)).await?;
        abandoned(db, service).await?;
        let open: Option<String> = sqlx::query_scalar(ACTIVE).fetch_optional(&mut *db).await?;
        sweep(service, open.as_deref())?;
    }
    let uncut: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM core_meta WHERE key=?)")
        .bind(UNCUT)
        .fetch_one(db)
        .await?;
    Ok(json!({"uncut":uncut}))
}

/// The log was cut.
pub(super) async fn cut(db: &mut SqliteConnection) -> Result<()> {
    sqlx::query("DELETE FROM core_meta WHERE key=?")
        .bind(UNCUT)
        .execute(db)
        .await?;
    Ok(())
}

/// The records and the log, without the file. The mark goes last, so that a start that stops in between owes the cut.
pub(super) async fn clear(data: &Path, root: Option<&Root>) -> Result<()> {
    let options = sqlx::sqlite::SqliteConnectOptions::new().filename(data.join("core.sqlite"));
    let mut conn = SqliteConnection::connect_with(&options).await?;
    let mut write = conn.begin().await?;
    scrub(&mut write, root).await?;
    write.commit().await?;
    let uncut: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM core_meta WHERE key=?)")
        .bind(UNCUT)
        .fetch_one(&mut conn)
        .await?;
    if uncut {
        truncate(data).await?;
        cut(&mut conn).await?;
    }
    conn.close().await?;
    Ok(())
}

/// The log still has the pages as they were until it is written back and cut.
pub(super) async fn truncate(data: &Path) -> Result<()> {
    let options = sqlx::sqlite::SqliteConnectOptions::new().filename(data.join("core.sqlite"));
    let mut conn = SqliteConnection::connect_with(&options).await?;
    let (busy, _, _): (i64, i64, i64) = sqlx::query_as("PRAGMA wal_checkpoint(TRUNCATE)")
        .fetch_one(&mut conn)
        .await?;
    conn.close().await?;
    if busy != 0 {
        return Err("the model configuration record could not be cleared from the log".into());
    }
    Ok(())
}

#[cfg(all(test, unix))]
mod tests {
    use super::super::{Request, invoke, recover, resume};
    use super::*;
    use crate::{operator::config::Authority, store::Store};
    use std::os::unix::fs::PermissionsExt;

    const FILE: &str = "model_profiles.toml";
    const ID: &str = "00000000-0000-4000-8000-000000000031";

    fn write_private(path: &Path, text: &str) {
        std::fs::write(path, text).unwrap();
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600)).unwrap();
    }

    /// The staged files of a save, by name.
    fn waiting(data: &Path) -> Vec<String> {
        let mut names: Vec<String> = std::fs::read_dir(data)
            .unwrap()
            .map(|entry| entry.unwrap().file_name().into_string().unwrap())
            .filter(|name| name.starts_with(".profile-"))
            .collect();
        names.sort();
        names
    }

    /// Whether the database or its log holds a key, as text or as the list of bytes version 1 wrote.
    fn stored(data: &Path, key: &str) -> bool {
        let list = serde_json::to_string(key.as_bytes()).unwrap();
        let list = list.trim_matches(['[', ']']);
        ["core.sqlite", "core.sqlite-wal"].iter().any(|name| {
            let bytes = std::fs::read(data.join(name)).unwrap_or_default();
            [key, list]
                .iter()
                .any(|part| bytes.windows(part.len()).any(|w| w == part.as_bytes()))
        })
    }

    async fn open_saves(store: &Store) -> i64 {
        sqlx::query_scalar(
            "SELECT count(*) FROM core_meta WHERE key='model-profile-active-operation'",
        )
        .fetch_one(store.readers())
        .await
        .unwrap()
    }

    /// Put a new key for the one profile, and stop before any file is replaced.
    async fn interrupted(store: &Store, key: &str) {
        let service = store.profile_files.as_ref().unwrap();
        let revision = files::Bundle::read(&service.root, FILE).unwrap().revision;
        let body = json!({"request_id":ID,"expected_revision":revision,"edits":[],
            "api_keys":{"MODEL_TEST_KEY":key},"answer":{"change":"fixture"}});
        invoke(store, Request::Edit(Authority::Os, body))
            .await
            .unwrap();
    }

    #[test]
    fn only_a_whole_staged_name_is_swept() {
        for name in files::staged(&format!("model-profile-operation:{}", "0a".repeat(32))) {
            assert!(ours(&name), "{name}");
            assert!(!ours(&name.replacen("0a", "", 1)), "{name}");
        }
        assert!(!ours(".profile-mine.tmp"));
        assert!(!ours(&format!(".profile-{}-notes.tmp", "0a".repeat(16))));
    }

    #[tokio::test]
    async fn old_records_are_cleared_without_a_model_file_unless_one_is_open() {
        let data = std::env::temp_dir().join(format!("yuki-save-clear-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&data);
        std::fs::create_dir_all(&data).unwrap();
        crate::store::bootstrap(&data).await.unwrap();
        let options = sqlx::sqlite::SqliteConnectOptions::new().filename(data.join("core.sqlite"));
        let name = "model-profile-operation:fixture";
        let bytes = "canary-old".as_bytes();
        let record = json!({"version":1,"target":"gone","digest":"fixture","actor":"os-operator",
            "source_person":null,"configurations":{},"connections":"","receipt":{},
            "plan":{"before_configuration":null,"before_secrets":null,"configuration":bytes,"secrets":bytes,"revision":7}});
        let mut db = SqliteConnection::connect_with(&options).await.unwrap();
        for (key, value) in [
            (name, record.to_string()),
            ("model-profile-active-operation", name.to_owned()),
        ] {
            sqlx::query("INSERT INTO core_meta(key,value) VALUES(?,?)")
                .bind(key)
                .bind(value)
                .execute(&mut db)
                .await
                .unwrap();
        }
        assert!(super::super::clear(&data, None).await.is_err());
        assert!(stored(&data, "canary-old"));
        sqlx::query("DELETE FROM core_meta WHERE key='model-profile-active-operation'")
            .execute(&mut db)
            .await
            .unwrap();
        db.close().await.unwrap();
        super::super::clear(&data, None).await.unwrap();
        assert!(!stored(&data, "canary-old"));
        std::fs::remove_dir_all(&data).unwrap();
    }

    #[tokio::test]
    async fn an_interrupted_save_ends_at_the_next_start_and_leaves_no_key_in_the_database() {
        let data = std::env::temp_dir().join(format!("yuki-save-recovery-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&data);
        std::fs::create_dir_all(&data).unwrap();
        crate::store::bootstrap(&data).await.unwrap();
        std::fs::write(data.join(FILE), super::super::catalog::ORIGINAL).unwrap();
        let secret = data.join(files::SECRET_FILE);
        write_private(
            &secret,
            r#"{"version":1,"keys":{"MODEL_TEST_KEY":"canary-first"}}"#,
        );
        let baseline = serde_json::from_value(json!({
            "endpoint":"http://127.0.0.1:12001/v1/chat/completions","model":"before","name":"Yuki",
            "merge_ms":0,"root_slots":8,"max_input_units":4000000,"max_output":128
        }))
        .unwrap();
        let owner = crate::config::Owner::acquire(&data).unwrap();
        let mut store = Store::open(&owner).await.unwrap();
        store.profile_files = Some(Service::open(&data, Path::new(FILE), None, baseline).unwrap());
        invoke(&store, Request::Start).await.unwrap();

        // Stopped before a file changed: nothing of it is left.
        interrupted(&store, "canary-second").await;
        let names = waiting(&data);
        assert_eq!(names.len(), 1);
        let mode = std::fs::metadata(data.join(&names[0]))
            .unwrap()
            .permissions()
            .mode();
        assert_eq!(mode & 0o777, 0o600);
        assert!(!stored(&data, "canary-second"));
        recover(&store, &data).await.unwrap();
        assert!(waiting(&data).is_empty());
        assert_eq!(open_saves(&store).await, 0);
        assert!(
            std::fs::read_to_string(&secret)
                .unwrap()
                .contains("canary-first")
        );
        let earlier = resume(&store, Authority::Os, ID.into()).await.unwrap();
        assert!(earlier.is_null());

        // Stopped after one was replaced: it is finished, and a repeat has its answer.
        interrupted(&store, "canary-third").await;
        std::fs::rename(data.join(&waiting(&data)[0]), &secret).unwrap();
        recover(&store, &data).await.unwrap();
        assert_eq!(open_saves(&store).await, 0);
        let earlier = resume(&store, Authority::Os, ID.into()).await.unwrap();
        assert_eq!(earlier["answer"], json!({"change":"fixture"}));
        assert_eq!(earlier["receipt"]["success"], true);
        assert!(!stored(&data, "canary-third"));
        drop(store);
        std::fs::remove_dir_all(&data).unwrap();
    }

    #[tokio::test]
    async fn an_old_record_loses_its_key_and_its_save_can_still_be_finished() {
        let data = std::env::temp_dir().join(format!("yuki-save-scrub-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&data);
        std::fs::create_dir_all(&data).unwrap();
        crate::store::bootstrap(&data).await.unwrap();
        let text = super::super::catalog::ORIGINAL;
        std::fs::write(data.join(FILE), text).unwrap();
        let old = r#"{"version":1,"keys":{"MODEL_TEST_KEY":"canary-old"}}"#;
        let new = r#"{"version":1,"keys":{"MODEL_TEST_KEY":"canary-new"}}"#;
        write_private(&data.join(files::SECRET_FILE), old);
        let baseline = serde_json::from_value(json!({
            "endpoint":"http://127.0.0.1:12001/v1/chat/completions","model":"before","name":"Yuki",
            "merge_ms":0,"root_slots":8,"max_input_units":4000000,"max_output":128
        }))
        .unwrap();
        let service = Service::open(&data, Path::new(FILE), None, baseline).unwrap();
        let actor = Actor {
            namespace: "os-operator".into(),
            source_person: None,
        };
        let name = super::super::key(&actor, ID);
        // As version 1 wrote it, with its files' bytes.
        let record = json!({"version":1,"target":service.target,"digest":"fixture",
            "actor":actor.namespace,"source_person":null,"configurations":{},"connections":"","receipt":{},
            "plan":{"before_configuration":super::super::digest(text.as_bytes()),
                "before_secrets":super::super::digest(old.as_bytes()),
                "configuration":text.as_bytes(),"secrets":new.as_bytes(),"revision":7}});
        let options = sqlx::sqlite::SqliteConnectOptions::new().filename(data.join("core.sqlite"));
        let mut db = SqliteConnection::connect_with(&options).await.unwrap();
        for (key, value) in [
            (name.as_str(), record.to_string()),
            ("model-profile-active-operation", name.clone()),
        ] {
            sqlx::query("INSERT INTO core_meta(key,value) VALUES(?,?)")
                .bind(key)
                .bind(value)
                .execute(&mut db)
                .await
                .unwrap();
        }
        db.close().await.unwrap();
        assert!(stored(&data, new));

        let owner = crate::config::Owner::acquire(&data).unwrap();
        let mut store = Store::open(&owner).await.unwrap();
        store.profile_files = Some(service);
        recover(&store, &data).await.unwrap();
        assert!(!stored(&data, new));
        assert!(!stored(&data, "canary-new"));
        let uncut = async || {
            sqlx::query_scalar::<_, i64>("SELECT count(*) FROM core_meta WHERE key=?")
                .bind(UNCUT)
                .fetch_one(store.readers())
                .await
                .unwrap()
        };
        assert_eq!(uncut().await, 0);
        // A cut that failed is owed until one succeeds, though the records are rewritten by then.
        let mut db = SqliteConnection::connect_with(&options).await.unwrap();
        sqlx::query("UPDATE core_meta SET value=? WHERE key=?")
            .bind(record.to_string())
            .bind(&name)
            .execute(&mut db)
            .await
            .unwrap();
        invoke(&store, Request::Recover).await.unwrap();
        assert_eq!(uncut().await, 1);
        let mut reader = store.readers().begin().await.unwrap();
        sqlx::query("SELECT count(*) FROM core_meta")
            .fetch_all(&mut *reader)
            .await
            .unwrap();
        sqlx::query("INSERT INTO core_meta(key,value) VALUES('fixture-later','1')")
            .execute(&mut db)
            .await
            .unwrap();
        db.close().await.unwrap();
        assert!(recover(&store, &data).await.is_err());
        assert_eq!(uncut().await, 1);
        reader.rollback().await.unwrap();
        recover(&store, &data).await.unwrap();
        assert_eq!(uncut().await, 0);
        assert!(!stored(&data, new));
        // An Admin client sends its own request again, so the save waits for it with its bytes beside the file.
        assert_eq!(open_saves(&store).await, 1);
        let names = waiting(&data);
        assert_eq!(names.len(), 1);
        assert_eq!(std::fs::read_to_string(data.join(&names[0])).unwrap(), new);
        drop(store);
        std::fs::remove_dir_all(&data).unwrap();
    }
}
