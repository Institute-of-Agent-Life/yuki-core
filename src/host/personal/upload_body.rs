//! Hold an unnamed local file while the HTTP body arrives. Nothing is registered
//! before EOF, digest verification and the final writer authorization.
pub(super) use crate::media::streamed::{Transfer, copy, staging as download_stage};
use crate::{Result, media::streamed::staging};
use axum::body::Body;
use futures_util::StreamExt;
use sha2::{Digest, Sha256};
use std::fs::File;

pub(super) async fn receive(body: Body, size: i64, digest: &str) -> Result<File> {
    use tokio::io::AsyncWriteExt;
    let mut file = tokio::fs::File::from_std(staging()?);
    let mut bytes = 0i64;
    let mut hash = Sha256::new();
    let mut body = body.into_data_stream();
    while let Some(chunk) = body.next().await {
        let chunk = chunk?;
        bytes = bytes
            .checked_add(i64::try_from(chunk.len())?)
            .ok_or("validation_error")?;
        if bytes > size {
            return Err("validation_error".into());
        }
        hash.update(&chunk);
        file.write_all(&chunk).await?;
    }
    if bytes != size || format!("{:x}", hash.finalize()) != digest {
        return Err("validation_error".into());
    }
    file.flush().await?;
    Ok(file.into_std().await)
}
