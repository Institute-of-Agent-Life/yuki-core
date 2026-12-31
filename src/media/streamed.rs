//! Originals on their way through the Host, a piece at a time: into an unnamed file while they arrive, from there into
//! the store, and out of it. No more of one is in memory than a piece (upstream keeps them in files and streams those).
use super::{MAX_BYTES, Snapshot, mime_bytes};
use crate::{Result, store::Store};
use libsqlite3_sys as ffi;
use sha2::{Digest, Sha256};
use sqlx::SqliteConnection;
use std::{
    fs::{File, OpenOptions},
    io::{Read, Seek, SeekFrom, Write},
    ptr,
};
use tokio::io::AsyncWriteExt;

/// How much of an original says what it is.
const HEAD: usize = 512;

pub(crate) fn staging() -> Result<File> {
    let name = std::env::temp_dir().join(format!(
        "yuki-upload-{}.part",
        crate::host::personal::credentials::random::<24>()?
    ));
    let mut o = OpenOptions::new();
    o.read(true).write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        o.mode(0o600);
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        use windows_sys::Win32::Storage::FileSystem::FILE_FLAG_DELETE_ON_CLOSE;
        o.share_mode(0).custom_flags(FILE_FLAG_DELETE_ON_CLOSE);
    }
    let file = o.open(&name)?;
    #[cfg(unix)]
    std::fs::remove_file(name)?;
    Ok(file)
}

/// An original that is arriving.
pub(crate) struct Arriving {
    file: tokio::fs::File,
    size: usize,
    hash: Sha256,
    head: Vec<u8>,
}
impl Arriving {
    pub(crate) fn new() -> Result<Self> {
        Ok(Self {
            file: tokio::fs::File::from_std(staging()?),
            size: 0,
            hash: Sha256::new(),
            head: Vec::new(),
        })
    }
    pub(crate) fn size(&self) -> usize {
        self.size
    }
    pub(crate) async fn push(&mut self, part: &[u8], most: usize) -> Result<()> {
        if part.len() > most.min(MAX_BYTES).saturating_sub(self.size) {
            return Err("media too large".into());
        }
        let missing = HEAD.saturating_sub(self.head.len()).min(part.len());
        self.head.extend_from_slice(&part[..missing]);
        self.hash.update(part);
        self.file.write_all(part).await?;
        self.size += part.len();
        Ok(())
    }
    pub(crate) async fn done(mut self) -> Result<Arrived> {
        self.file.flush().await?;
        Ok(Arrived {
            file: self.file.into_std().await,
            size: i64::try_from(self.size)?,
            digest: format!("{:x}", self.hash.finalize()),
            head: self.head,
        })
    }
}

/// A whole original that is not stored yet.
pub struct Arrived {
    file: File,
    size: i64,
    pub(crate) digest: String,
    pub(crate) head: Vec<u8>,
}
impl Arrived {
    /// One that its receiver answered with, inside a message.
    pub(crate) async fn of(data: &[u8]) -> Result<Self> {
        let mut arriving = Arriving::new()?;
        arriving.push(data, MAX_BYTES).await?;
        arriving.done().await
    }
    /// All of it, for who needs its pixels or its sound.
    pub(crate) async fn snapshot(self) -> Result<Snapshot> {
        let Self {
            mut file, digest, ..
        } = self;
        let data = tokio::task::spawn_blocking(move || -> Result<Snapshot> {
            let mut data = Vec::new();
            file.seek(SeekFrom::Start(0))?;
            file.read_to_end(&mut data)?;
            Snapshot::new(data)
        })
        .await??;
        if data.digest != digest {
            return Err("media changed on its way".into());
        }
        Ok(data)
    }
    pub(crate) async fn store(&self, db: &mut SqliteConnection) -> Result<()> {
        let row: Option<i64> = sqlx::query_scalar(
            "INSERT INTO media_objects(digest,size,bytes) VALUES(?1,?2,zeroblob(?2)) ON CONFLICT(digest) DO NOTHING RETURNING rowid",
        )
        .bind(&self.digest)
        .bind(self.size)
        .fetch_optional(&mut *db)
        .await?;
        if let Some(row) = row
            && copy(db, row, self.size, Transfer::Write(&self.file)).await? != self.digest
        {
            return Err("media changed on its way".into());
        }
        Ok(())
    }
}

/// An original in the store. Its row is found and read in one snapshot: one removed in between leaves its number to
/// another original.
pub(crate) struct Stored {
    pub digest: String,
    pub size: usize,
    pub mime: &'static str,
}
impl Stored {
    /// None when it is not there.
    pub(crate) async fn find(store: &Store, digest: &str) -> Result<Option<Self>> {
        let mut conn = store.readers().begin().await?;
        let Some((row, size)) = place(&mut conn, digest).await? else {
            return Ok(None);
        };
        let head = piece(&mut conn, row, 0, HEAD).await?;
        Ok(Some(Self {
            digest: digest.into(),
            size: usize::try_from(size)?,
            mime: mime_bytes(&head),
        }))
    }
    /// Whether it is still what it was: all of it is read for that.
    pub(crate) async fn whole(&self, store: &Store) -> Result<bool> {
        let mut conn = store.readers().begin().await?;
        let Some((row, size)) = place(&mut conn, &self.digest).await? else {
            return Ok(false);
        };
        Ok(copy(&mut conn, row, size, Transfer::Verify).await? == self.digest)
    }
    /// The part from `offset`. None when it has left the store.
    pub(crate) async fn part(
        &self,
        store: &Store,
        offset: usize,
        most: usize,
    ) -> Result<Option<Vec<u8>>> {
        let mut conn = store.readers().begin().await?;
        let Some((row, _)) = place(&mut conn, &self.digest).await? else {
            return Ok(None);
        };
        piece(&mut conn, row, i64::try_from(offset)?, most)
            .await
            .map(Some)
    }
}

async fn place(db: &mut SqliteConnection, digest: &str) -> Result<Option<(i64, i64)>> {
    Ok(
        sqlx::query_as("SELECT rowid,size FROM media_objects WHERE digest=?")
            .bind(digest)
            .fetch_optional(db)
            .await?,
    )
}

/// Incremental SQLite blob I/O keeps the working set bounded by a single chunk.
/// The caller owns the writer transaction or a read snapshot for this handle.
/// The blob is always closed before the SQLx handle lock is released.
pub(crate) enum Transfer<'a> {
    Write(&'a File),
    Read(&'a File),
    Verify,
}
pub(crate) async fn copy(
    db: &mut SqliteConnection,
    row: i64,
    size: i64,
    op: Transfer<'_>,
) -> Result<String> {
    let mut conn = db.lock_handle().await?;
    tokio::task::block_in_place(|| transfer(conn.as_raw_handle().as_ptr(), row, size, op))
}
/// `most` bytes of a stored original from `offset`, without the rest of it.
async fn piece(db: &mut SqliteConnection, row: i64, offset: i64, most: usize) -> Result<Vec<u8>> {
    let mut conn = db.lock_handle().await?;
    tokio::task::block_in_place(|| {
        let blob = Blob::open(conn.as_raw_handle().as_ptr(), row, false)?;
        let left = i64::from(blob.length()).saturating_sub(offset).max(0);
        let mut part = vec![0u8; most.min(usize::try_from(left)?)];
        blob.read(&mut part, i32::try_from(offset)?)?;
        Ok(part)
    })
}
struct Blob(*mut ffi::sqlite3_blob);
impl Blob {
    /// The caller holds `raw` exclusively for as long as this lives.
    fn open(raw: *mut ffi::sqlite3, row: i64, write: bool) -> Result<Self> {
        let mut blob = ptr::null_mut();
        // SAFETY: raw is exclusively held by LockedSqliteHandle for this entire synchronous scope.
        let rc = unsafe {
            ffi::sqlite3_blob_open(
                raw,
                c"main".as_ptr(),
                c"media_objects".as_ptr(),
                c"bytes".as_ptr(),
                row,
                i32::from(write),
                &mut blob,
            )
        };
        if rc != ffi::SQLITE_OK {
            return Err(format!("media blob open failed ({rc})").into());
        }
        Ok(Self(blob))
    }
    fn length(&self) -> i32 {
        unsafe { ffi::sqlite3_blob_bytes(self.0) }
    }
    fn read(&self, buf: &mut [u8], offset: i32) -> Result<()> {
        let count = i32::try_from(buf.len())?;
        done(unsafe { ffi::sqlite3_blob_read(self.0, buf.as_mut_ptr().cast(), count, offset) })
    }
    fn write(&self, buf: &[u8], offset: i32) -> Result<()> {
        let count = i32::try_from(buf.len())?;
        done(unsafe { ffi::sqlite3_blob_write(self.0, buf.as_ptr().cast(), count, offset) })
    }
    fn close(self) -> Result<()> {
        let rc = unsafe { ffi::sqlite3_blob_close(self.0) };
        std::mem::forget(self);
        if rc != ffi::SQLITE_OK {
            return Err(format!("media blob close failed ({rc})").into());
        }
        Ok(())
    }
}
impl Drop for Blob {
    fn drop(&mut self) {
        unsafe {
            ffi::sqlite3_blob_close(self.0);
        }
    }
}
fn done(rc: i32) -> Result<()> {
    if rc != ffi::SQLITE_OK {
        return Err(format!("media blob transfer failed ({rc})").into());
    }
    Ok(())
}
fn transfer(raw: *mut ffi::sqlite3, row: i64, size: i64, op: Transfer<'_>) -> Result<String> {
    let write = matches!(op, Transfer::Write(_));
    let blob = Blob::open(raw, row, write)?;
    let length = blob.length();
    if i64::from(length) != size {
        return Err("original_content_unavailable".into());
    }
    let mut file = match op {
        Transfer::Read(file) | Transfer::Write(file) => {
            let mut file = file.try_clone()?;
            file.seek(SeekFrom::Start(0))?;
            Some(file)
        }
        Transfer::Verify => None,
    };
    let mut hash = Sha256::new();
    let mut buf = vec![0u8; 64 * 1024];
    let mut offset = 0;
    while offset < length {
        let count = (length - offset).min(buf.len() as i32);
        let buf = &mut buf[..count as usize];
        if write {
            file.as_mut()
                .ok_or("missing upload file")?
                .read_exact(buf)?;
            blob.write(buf, offset)?;
        } else {
            blob.read(buf, offset)?;
            if let Some(file) = file.as_mut() {
                file.write_all(buf)?;
            }
        }
        hash.update(&*buf);
        offset += count;
    }
    blob.close()?;
    Ok(format!("{:x}", hash.finalize()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use sqlx::Connection;

    #[tokio::test(flavor = "multi_thread")]
    async fn an_original_passes_through_the_store_in_pieces() {
        let data = std::env::temp_dir().join(format!("yuki-streamed-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&data);
        std::fs::create_dir_all(&data).unwrap();
        crate::store::bootstrap(&data).await.unwrap();
        let options = sqlx::sqlite::SqliteConnectOptions::new().filename(data.join("core.sqlite"));
        let mut db = SqliteConnection::connect_with(&options).await.unwrap();
        let original: Vec<u8> = (0..200_001_u32).flat_map(u32::to_le_bytes).collect();
        let mut arriving = Arriving::new().unwrap();
        for part in original.chunks(24_576) {
            arriving.push(part, original.len()).await.unwrap();
        }
        assert!(arriving.push(b"x", original.len()).await.is_err());
        let arrived = arriving.done().await.unwrap();
        let digest = format!("{:x}", Sha256::digest(&original));
        assert_eq!(
            (&arrived.digest, &arrived.head[..]),
            (&digest, &original[..HEAD])
        );
        arrived.store(&mut db).await.unwrap();
        // The same one again changes nothing.
        arrived.store(&mut db).await.unwrap();
        let (row, size) = place(&mut db, &digest).await.unwrap().unwrap();
        assert_eq!(
            copy(&mut db, row, size, Transfer::Verify).await.unwrap(),
            digest
        );
        let mut read = Vec::new();
        while read.len() < original.len() {
            let offset = i64::try_from(read.len()).unwrap();
            let part = piece(&mut db, row, offset, 32 * 1024).await.unwrap();
            assert!(!part.is_empty() && part.len() <= 32 * 1024);
            read.extend(part);
        }
        assert!(read == original && arrived.snapshot().await.unwrap().data == original);

        // Another original takes its row while it is being read.
        let owner = crate::config::Owner::acquire(&data).unwrap();
        let store = Store::open(&owner).await.unwrap();
        let stored = Stored::find(&store, &digest).await.unwrap().unwrap();
        let mut reading = store.readers().begin().await.unwrap();
        let found = place(&mut reading, &digest).await.unwrap().unwrap();
        sqlx::query("DELETE FROM media_objects")
            .execute(&mut db)
            .await
            .unwrap();
        let other = Arrived::of(b"another picture").await.unwrap();
        other.store(&mut db).await.unwrap();
        assert_eq!(place(&mut db, &other.digest).await.unwrap().unwrap().0, row);
        assert_eq!(
            piece(&mut reading, found.0, 8, 32).await.unwrap(),
            original[8..40]
        );
        drop(reading);
        assert!(stored.part(&store, 8, 32).await.unwrap().is_none());
    }
}
