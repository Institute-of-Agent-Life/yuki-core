//! QQ display transport. Only the operator's configured RFB server receives VNC authentication.
use super::devices_api::{allowed, bridge};
use crate::{Result, store::Store};
use axum::extract::ws::{Message, WebSocket};
use des::{
    Des,
    cipher::{Block, BlockEncrypt, KeyInit},
};
use std::{
    sync::atomic::{AtomicUsize, Ordering},
    time::Duration,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpStream,
    sync::Semaphore,
    time::timeout,
};

const VERSION: &[u8; 12] = b"RFB 003.008\n";
static ACTIVE: AtomicUsize = AtomicUsize::new(0);
static CONTROL: Semaphore = Semaphore::const_new(1);

pub(crate) fn active() -> bool {
    ACTIVE.load(Ordering::Acquire) != 0
}

pub(super) fn configured() -> bool {
    std::env::var("SNOWLUMA_VNC_HOST").is_ok_and(|s| !s.trim().is_empty())
}

pub(super) fn busy() -> bool {
    CONTROL.available_permits() == 0
}

struct Screen;
impl Drop for Screen {
    fn drop(&mut self) {
        ACTIVE.fetch_sub(1, Ordering::AcqRel);
    }
}

pub(super) fn upgrade(
    s: Store,
    device: String,
    control: bool,
    ws: axum::extract::ws::WebSocketUpgrade,
) -> axum::response::Response {
    use axum::{http::StatusCode, response::IntoResponse};
    // Multiple unspent tickets can exist. Claim exclusivity at redemption, before accepting.
    let permit = if control {
        let Ok(permit) = CONTROL.try_acquire() else {
            return StatusCode::FORBIDDEN.into_response();
        };
        Some(permit)
    } else {
        None
    };
    ws.protocols(["binary"])
        .max_message_size(1 << 20)
        .on_upgrade(move |socket| async move {
            let _permit = permit;
            ACTIVE.fetch_add(1, Ordering::AcqRel);
            let _screen = Screen;
            let _ = run(s, device, control, socket).await;
        })
}

async fn run(s: Store, device: String, control: bool, mut socket: WebSocket) -> Result<()> {
    let host = std::env::var("SNOWLUMA_VNC_HOST")?;
    let port = std::env::var("SNOWLUMA_VNC_PORT")
        .unwrap_or_else(|_| "5900".into())
        .parse::<u16>()?;
    if host.trim().is_empty() || port == 0 {
        return Err("invalid display endpoint".into());
    }
    let mut stream = timeout(
        Duration::from_secs(10),
        TcpStream::connect((host.as_str(), port)),
    )
    .await??;
    timeout(Duration::from_secs(15), async {
        allowed(&s, &device).await?;
        authenticate(&mut stream).await?;
        allowed(&s, &device).await?;
        // The downstream peer has already redeemed its short-lived, device-bound ticket.
        socket
            .send(Message::Binary(VERSION.to_vec().into()))
            .await?;
        receive(&mut socket, VERSION).await?;
        socket.send(Message::Binary(vec![1, 1].into())).await?;
        receive(&mut socket, &[1]).await?;
        allowed(&s, &device).await?;
        socket.send(Message::Binary(vec![0; 4].into())).await?;
        Ok::<(), Box<dyn std::error::Error + Send + Sync>>(())
    })
    .await??;
    bridge(s, device, stream, socket, Some(control)).await
}

async fn receive(socket: &mut WebSocket, expected: &[u8]) -> Result<()> {
    if !matches!(socket.recv().await, Some(Ok(Message::Binary(value))) if value.as_ref() == expected)
    {
        return Err("invalid RFB client handshake".into());
    }
    Ok(())
}

async fn authenticate(stream: &mut TcpStream) -> Result<()> {
    let mut version = [0; 12];
    stream.read_exact(&mut version).await?;
    if &version != VERSION {
        return Err("unsupported RFB version".into());
    }
    stream.write_all(VERSION).await?;
    let mut types = vec![0; usize::from(stream.read_u8().await?)];
    stream.read_exact(&mut types).await?;
    if !types.contains(&2) {
        return Err("VNC authentication required".into());
    }
    stream.write_all(&[2]).await?;
    let mut challenge = [0; 16];
    stream.read_exact(&mut challenge).await?;
    // RFB security type 2 specifies the first eight password bytes in reverse bit order.
    let password = std::env::var("SNOWLUMA_VNC_PASSWORD")?;
    if password.is_empty() {
        return Err("VNC authentication unavailable".into());
    }
    let mut key = [0_u8; 8];
    for (out, byte) in key.iter_mut().zip(password.bytes()) {
        *out = byte.reverse_bits();
    }
    let cipher = Des::new_from_slice(&key).map_err(|_| "invalid VNC key")?;
    for chunk in challenge.chunks_exact_mut(8) {
        let mut block = Block::<Des>::default();
        block.copy_from_slice(chunk);
        cipher.encrypt_block(&mut block);
        chunk.copy_from_slice(&block);
    }
    stream.write_all(&challenge).await?;
    if stream.read_u32().await? != 0 {
        return Err("VNC authentication rejected".into());
    }
    Ok(())
}
