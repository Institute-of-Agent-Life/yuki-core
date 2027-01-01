//! One HTTPS request for a program beside this one that has no TLS of its own. It comes whole on
//! standard input, so neither its credential nor its body stands in a process list.
use crate::Result;
use serde::Deserialize;
use serde_json::{Value, json};
use std::{io::Read, time::Duration};

const LIMIT: usize = 1 << 20;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    method: String,
    url: String,
    #[serde(default)]
    bearer: Option<String>,
    /// JSON text, sent as it is.
    #[serde(default)]
    body: Option<String>,
    timeout_seconds: f64,
}

/// What every client of this program is built from. Where the environment names certificate authorities, they are the
/// only ones trusted, a file before a directory (oracle http_environment.py).
pub(crate) fn client() -> Result<reqwest::ClientBuilder> {
    let named = |name| std::env::var_os(name).filter(|value| !value.is_empty());
    authorities(named("SSL_CERT_FILE"), named("SSL_CERT_DIR"))
}
fn authorities(
    file: Option<std::ffi::OsString>,
    folder: Option<std::ffi::OsString>,
) -> Result<reqwest::ClientBuilder> {
    const UNREADABLE: &str = "SSL_CERT_FILE or SSL_CERT_DIR names no readable certificates";
    let read = |path: &std::path::Path| -> Result<Vec<reqwest::Certificate>> {
        let bytes = std::fs::read(path).map_err(|_| UNREADABLE)?;
        Ok(reqwest::Certificate::from_pem_bundle(&bytes).map_err(|_| UNREADABLE)?)
    };
    let found = if let Some(file) = file {
        let found = read(file.as_ref())?;
        if found.is_empty() {
            return Err(UNREADABLE.into());
        }
        found
    } else if let Some(folder) = folder {
        // What is no certificate there is passed over, as OpenSSL does.
        std::fs::read_dir(folder)
            .map_err(|_| UNREADABLE)?
            .flatten()
            .filter_map(|entry| read(&entry.path()).ok())
            .flatten()
            .collect()
    } else {
        return Ok(reqwest::Client::builder());
    };
    Ok(found.into_iter().fold(
        reqwest::Client::builder().tls_built_in_root_certs(false),
        reqwest::ClientBuilder::add_root_certificate,
    ))
}

/// Up to 1 MiB of standard input.
pub fn input() -> Result<String> {
    let mut text = String::new();
    std::io::stdin()
        .take(LIMIT as u64 + 1)
        .read_to_string(&mut text)?;
    if text.len() > LIMIT {
        return Err("standard input is too long".into());
    }
    Ok(text)
}

/// The reply's status and text. No error repeats the address, the credential or the body.
pub async fn send(input: &str) -> Result<Value> {
    let request: Request = serde_json::from_str(input).map_err(|_| "invalid HTTPS request")?;
    let url = reqwest::Url::parse(&request.url).map_err(|_| "invalid HTTPS address")?;
    if url.scheme() != "https"
        || !url.username().is_empty()
        || url.password().is_some()
        || url.fragment().is_some()
    {
        return Err("an https address without an account or fragment is required".into());
    }
    let limit = Duration::try_from_secs_f64(request.timeout_seconds)
        .map_err(|_| "invalid HTTPS timeout")?;
    let method = match request.method.as_str() {
        "GET" => reqwest::Method::GET,
        "POST" => reqwest::Method::POST,
        _ => return Err("unsupported HTTPS method".into()),
    };
    let client = client()?
        .https_only(true)
        .redirect(reqwest::redirect::Policy::none())
        .retry(reqwest::retry::never())
        .timeout(limit)
        .build()?;
    let mut call = client
        .request(method, url)
        .header("Accept", "application/json");
    if let Some(bearer) = request.bearer {
        call = call.bearer_auth(bearer);
    }
    if let Some(body) = request.body {
        call = call.header("Content-Type", "application/json").body(body);
    }
    let mut reply = call.send().await.map_err(|error| {
        if error.is_timeout() {
            "the HTTPS request timed out"
        } else if error.is_connect() {
            "no HTTPS connection with a valid certificate"
        } else {
            "the HTTPS request failed"
        }
    })?;
    let status = reply.status().as_u16();
    let mut bytes = Vec::new();
    while let Some(part) = reply
        .chunk()
        .await
        .map_err(|_| "the HTTPS reply was cut short")?
    {
        if bytes.len() + part.len() > LIMIT {
            return Err("the HTTPS reply is too long".into());
        }
        bytes.extend_from_slice(&part);
    }
    let body = String::from_utf8(bytes).map_err(|_| "the HTTPS reply is not text")?;
    Ok(json!({"status":status,"body":body}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn named_authorities_have_to_be_there() {
        let folder = std::env::temp_dir().join(format!("yuki-ca-{}", std::process::id()));
        std::fs::create_dir_all(&folder).unwrap();
        let file = folder.join("ca.pem");
        assert!(authorities(Some(file.clone().into()), None).is_err());
        std::fs::write(&file, "no certificate").unwrap();
        assert!(authorities(Some(file.into()), None).is_err());
        assert!(authorities(None, Some(folder.clone().into())).is_ok());
        assert!(authorities(None, None).is_ok());
        std::fs::remove_dir_all(folder).unwrap();
    }

    #[tokio::test]
    async fn only_https_is_sent_and_a_refusal_repeats_nothing() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let port = listener.local_addr().unwrap().port();
        for url in [
            format!("http://127.0.0.1:{port}/"),
            format!("https://private-word@127.0.0.1:{port}/"),
            format!("https://127.0.0.1:{port}/#private-word"),
        ] {
            let request =
                json!({"method":"GET","url":url,"bearer":"private-word","timeout_seconds":2.0});
            let error = send(&request.to_string()).await.unwrap_err().to_string();
            assert!(!error.contains("private-word"), "{error}");
        }
        assert!(listener.accept().is_err());
        assert!(send("private-word").await.is_err());
    }
}
