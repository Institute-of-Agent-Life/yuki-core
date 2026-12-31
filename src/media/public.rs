//! Downloads from an address somebody else chose: a platform, a vendor or a link (upstream `media/resolver.py`).
//! Only public hosts are contacted. The connection goes to the addresses that were checked, under the name the URL
//! has, and each redirect is checked like the first address. An origin of `[media] download_origins` may be private.
use super::{
    Bound,
    streamed::{Arrived, Arriving},
};
use crate::{Result, refused};
use reqwest::{Client, StatusCode, Url, redirect};
use std::{
    future::Future,
    net::{IpAddr, Ipv4Addr, SocketAddr},
    pin::Pin,
};

const REDIRECTS: usize = 3;
const LONGEST: usize = 4096;
/// Names of a network's own machines, beside those `public_url` refuses.
const INSIDE: [&str; 3] = [".lan", ".home", ".docker"];

type Found = Pin<Box<dyn Future<Output = std::io::Result<Vec<SocketAddr>>> + Send>>;

/// How a name is looked up, and which addresses it may have.
#[derive(Clone, Copy)]
pub(super) struct Guard {
    lookup: fn(String, u16) -> Found,
    global: fn(IpAddr) -> bool,
}

pub(super) const GUARD: Guard = Guard {
    lookup: |host, port| {
        Box::pin(async move {
            let found = tokio::net::lookup_host((host.as_str(), port)).await?;
            Ok(found.collect())
        })
    },
    global,
};

/// Python's `is_global`, which upstream asks, and what it lets through that leads inside all the same: multicast, and
/// an IPv4 address inside an IPv6 one, which is judged as itself.
fn global(ip: IpAddr) -> bool {
    if let IpAddr::V6(v6) = ip {
        match v6.segments() {
            // NAT64: the packets go to the IPv4 address in it.
            [0x64, 0xff9b, 0, 0, 0, 0, high, low] => {
                let inside = Ipv4Addr::from((u32::from(high) << 16) | u32::from(low));
                return global(IpAddr::V4(inside));
            }
            // 6to4, and the later range for documentation.
            [0x2002, ..] | [0x3fff, 0..=0x0fff, ..] => return false,
            _ => {}
        }
    }
    crate::model::search::public_ip(ip)
}

impl Guard {
    /// The host of a URL that may be asked at all.
    fn host(&self, url: &Url) -> Result<String> {
        if !matches!(url.scheme(), "http" | "https")
            || !url.username().is_empty()
            || url.password().is_some()
        {
            return Err(refused("invalid_url"));
        }
        let host = url.host_str().ok_or_else(|| refused("invalid_url"))?;
        let host = host.trim_matches(['[', ']']).trim_end_matches('.');
        let allowed = match host.parse::<IpAddr>() {
            Ok(ip) => (self.global)(ip),
            Err(_) => {
                crate::model::search::public_url(url.as_str()).is_some()
                    && !INSIDE.iter().any(|end| host.ends_with(end))
            }
        };
        if !allowed {
            return Err(refused("private_url"));
        }
        Ok(host.to_owned())
    }

    /// Where a URL's host is, if it is nowhere but in public.
    async fn places(&self, url: &Url) -> Result<Vec<SocketAddr>> {
        let host = self.host(url)?;
        let port = url
            .port_or_known_default()
            .ok_or_else(|| refused("invalid_url"))?;
        let found = (self.lookup)(host, port)
            .await
            .map_err(|_| refused("dns_failed"))?;
        if found.is_empty() {
            return Err(refused("dns_failed"));
        }
        if !found.iter().all(|place| (self.global)(place.ip())) {
            return Err(refused("private_url"));
        }
        Ok(found)
    }
}

/// Whether a reference is an address to download from.
pub(super) fn is_address(value: &str) -> bool {
    let value = value.trim_start();
    ["http://", "https://"].iter().any(|scheme| {
        value
            .get(..scheme.len())
            .is_some_and(|start| start.eq_ignore_ascii_case(scheme))
    })
}

/// `allowed` judges each address it is sent on to; the caller has judged the first one. `origins` are the
/// deployment's own, which one may be sent on to only by another of them.
pub(super) async fn download(
    guard: Guard,
    origins: &[Url],
    address: &str,
    bound: Bound,
    allowed: impl Fn(&str) -> bool,
) -> Result<Arrived> {
    tokio::time::timeout(bound.time, follow(guard, origins, address, bound, allowed))
        .await
        .map_err(|_| refused("timeout"))?
}

async fn follow(
    guard: Guard,
    origins: &[Url],
    address: &str,
    bound: Bound,
    allowed: impl Fn(&str) -> bool,
) -> Result<Arrived> {
    let address = address.trim();
    if address.len() > LONGEST {
        return Err(refused("invalid_url"));
    }
    let mut url = Url::parse(address).map_err(|_| refused("invalid_url"))?;
    let mut own = true;
    for _ in 0..=REDIRECTS {
        url.set_fragment(None);
        own = own
            && url.username().is_empty()
            && url.password().is_none()
            && origins.iter().any(|origin| origin.origin() == url.origin());
        // Nothing of the process goes along: no proxy, no cookie, no credentials, and no connection is used twice.
        let mut client = Client::builder()
            .no_proxy()
            .redirect(redirect::Policy::none());
        if !own {
            let places = guard.places(&url).await?;
            let name = url.host_str().ok_or_else(|| refused("invalid_url"))?;
            client = client.resolve_to_addrs(name, &places);
        }
        let mut response = client
            .build()?
            .get(url.clone())
            .send()
            .await
            .map_err(|_| refused("download_failed"))?;
        let status = response.status();
        if matches!(status.as_u16(), 301 | 302 | 303 | 307 | 308) {
            let next = response
                .headers()
                .get("location")
                .and_then(|place| place.to_str().ok())
                .and_then(|place| url.join(place).ok())
                .filter(|next| next.as_str().len() <= LONGEST)
                .ok_or_else(|| refused("redirect_rejected"))?;
            if !allowed(next.as_str()) {
                return Err(refused("redirect_rejected"));
            }
            url = next;
            continue;
        }
        if status >= StatusCode::BAD_REQUEST {
            return Err(refused("download_failed"));
        }
        if response
            .content_length()
            .is_some_and(|size| size > bound.bytes as u64)
        {
            return Err(refused("too_large"));
        }
        let mut arriving = Arriving::new()?;
        while let Some(part) = response
            .chunk()
            .await
            .map_err(|_| refused("download_failed"))?
        {
            if part.len() > bound.bytes.saturating_sub(arriving.size()) {
                return Err(refused("too_large"));
            }
            arriving.push(&part, bound.bytes).await?;
        }
        if arriving.size() == 0 {
            return Err(refused("empty_media"));
        }
        return arriving.done().await;
    }
    Err(refused("redirect_rejected"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        sync::{Arc, Mutex},
        time::Duration,
    };
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    #[test]
    fn only_a_global_address_is_public() {
        for inside in [
            "0.0.0.0",
            "0.1.2.3",
            "10.0.0.1",
            "100.64.0.1",
            "100.127.255.255",
            "127.0.0.1",
            "169.254.169.254",
            "172.16.0.1",
            "172.31.255.255",
            "192.0.0.1",
            "192.0.0.170",
            "192.0.2.1",
            "192.168.0.1",
            "198.18.0.1",
            "198.19.255.255",
            "198.51.100.1",
            "203.0.113.1",
            "224.0.0.1",
            "239.255.255.250",
            "240.0.0.1",
            "255.255.255.255",
            "::",
            "::1",
            "::7f00:1",
            "::ffff:10.0.0.1",
            "::ffff:127.0.0.1",
            "::ffff:100.64.0.1",
            "64:ff9b::7f00:1",
            "64:ff9b::a00:1",
            "64:ff9b::a9fe:a9fe",
            "64:ff9b:1::1",
            "100::1",
            "2001::1",
            "2001:0:a00:1::1",
            "2001:2::1",
            "2001:10::1",
            "2001:db8::1",
            "2002:7f00:1::1",
            "2002:808:808::1",
            "3fff::1",
            "3fff:fff::1",
            "5f00::1",
            "fc00::1",
            "fdff::1",
            "fe80::1",
            "fec0::1",
            "ff02::1",
            "ff0e::1",
        ] {
            assert!(!global(inside.parse().unwrap()), "{inside}");
        }
        for public in [
            "8.8.8.8",
            "100.63.255.255",
            "100.128.0.1",
            "172.32.0.1",
            "192.0.1.1",
            "198.17.255.255",
            "198.20.0.1",
            "223.255.255.255",
            "::ffff:8.8.8.8",
            "64:ff9b::808:808",
            "2001:200::1",
            "2606:4700::1111",
            "3ffe::1",
            "3fff:1000::1",
        ] {
            assert!(global(public.parse().unwrap()), "{public}");
        }
    }

    #[tokio::test]
    async fn a_host_is_public_only_when_all_its_addresses_are() {
        let guard = Guard {
            lookup: |host, port| {
                Box::pin(async move {
                    let found: &[&str] = match host.as_str() {
                        "public.example" => &["8.8.8.8", "2606:4700::1111"],
                        "mixed.example" => &["8.8.8.8", "10.0.0.1"],
                        "inside.example" => &["::ffff:127.0.0.1"],
                        "empty.example" => &[],
                        "8.8.8.8" => &["8.8.8.8"],
                        _ => return Err(std::io::Error::other("no such host")),
                    };
                    Ok(found
                        .iter()
                        .map(|ip| SocketAddr::new(ip.parse().unwrap(), port))
                        .collect())
                })
            },
            global,
        };
        let mut told = Vec::new();
        for address in [
            "https://public.example/a",
            "https://public.example.:8443/a",
            "http://8.8.8.8/a",
            "http://mixed.example/a",
            "http://inside.example/a",
            "http://empty.example/a",
            "http://unknown.example/a",
            "http://127.0.0.1/a",
            "http://2130706433/a",
            "http://0x7f.1/a",
            "http://[::1]/a",
            "http://localhost/a",
            "http://localhost./a",
            "http://router/a",
            "http://nas.local/a",
            "http://nas.lan/a",
            "http://nas.home./a",
            "http://web.docker/a",
            "http://metadata.internal/a",
            "http://user@public.example/a",
            "http://user:word@public.example/a",
            "ftp://public.example/a",
        ] {
            told.push(match guard.places(&Url::parse(address).unwrap()).await {
                Ok(places) => places[0].to_string(),
                Err(error) => crate::said(error.as_ref()),
            });
        }
        let private = "private_url";
        let mut expected = vec!["8.8.8.8:443", "8.8.8.8:8443", "8.8.8.8:80"];
        expected.extend([private, private, "dns_failed", "dns_failed"]);
        expected.extend([private; 12]);
        expected.extend(["invalid_url"; 3]);
        assert_eq!(told, expected);
    }

    /// The server of these tests is its one public place, under any name.
    const NEAR: Guard = Guard {
        lookup: |_, port| {
            Box::pin(async move { Ok(vec![SocketAddr::from(([127, 0, 0, 1], port))]) })
        },
        global: |ip| ip == IpAddr::from([127, 0, 0, 1]) || global(ip),
    };

    /// What was downloaded, or why nothing was.
    async fn read(guard: Guard, origins: &[Url], address: &str, bound: Bound) -> String {
        match download(guard, origins, address, bound, |_| true).await {
            Ok(arrived) => String::from_utf8(arrived.head).unwrap(),
            Err(error) => crate::said(error.as_ref()),
        }
    }

    /// A server whose answer depends on the path, and the head of every request it got.
    async fn server() -> (u16, Arc<Mutex<Vec<String>>>) {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let heads = Arc::new(Mutex::new(Vec::new()));
        let kept = heads.clone();
        tokio::spawn(async move {
            while let Ok((mut socket, _)) = listener.accept().await {
                let mut head = Vec::new();
                let mut byte = [0];
                while !head.ends_with(b"\r\n\r\n") && matches!(socket.read(&mut byte).await, Ok(1))
                {
                    head.push(byte[0]);
                }
                let head = String::from_utf8(head).unwrap();
                let path = head.split(' ').nth(1).unwrap_or("").to_owned();
                kept.lock().unwrap().push(head);
                let (status, line, body) = match path.as_str() {
                    "/picture?a=1" => ("200 OK", "Content-Length: 5".into(), "bytes"),
                    "/empty" => ("200 OK", "Content-Length: 0".into(), ""),
                    "/declared" => ("200 OK", "Content-Length: 900".into(), "x"),
                    "/longer" => ("200 OK", "X-Length: unknown".into(), "more than ten bytes"),
                    "/missing" => ("404 Not Found", "Content-Length: 0".into(), ""),
                    "/silent" => {
                        tokio::time::sleep(Duration::from_secs(30)).await;
                        continue;
                    }
                    "/nowhere" => ("302 Found", "Content-Length: 0".into(), ""),
                    "/moved" => ("302 Found", "Location: /picture?a=1#part".to_owned(), ""),
                    "/inside" => ("307 Temporary", "Location: http://10.0.0.1/".into(), ""),
                    "/named" => ("301 Moved", "Location: http://localhost/".into(), ""),
                    "/own" => {
                        let own = format!("Location: http://localhost:{port}/picture?a=1");
                        ("308 Permanent", own, "")
                    }
                    "/user" => (
                        "302 Found",
                        "Location: http://a:b@media.example/".into(),
                        "",
                    ),
                    _ => ("302 Found", "Location: /around".into(), ""),
                };
                let answer =
                    format!("HTTP/1.1 {status}\r\n{line}\r\nConnection: close\r\n\r\n{body}");
                let _ = socket.write_all(answer.as_bytes()).await;
            }
        });
        (port, heads)
    }

    #[tokio::test]
    async fn a_download_goes_where_it_was_checked_and_each_redirect_is_checked_again() {
        let (port, heads) = server().await;
        let bound = Bound {
            bytes: 10,
            time: Duration::from_secs(2),
        };
        let named = format!("http://media.example:{port}");
        assert_eq!(
            read(NEAR, &[], &format!("{named}/moved"), bound).await,
            "bytes"
        );
        let asked = std::mem::take(&mut *heads.lock().unwrap());
        assert_eq!(asked.len(), 2);
        assert!(asked[1].starts_with("GET /picture?a=1 HTTP/1.1\r\n"));
        for head in &asked {
            let head = head.to_ascii_lowercase();
            assert!(head.contains(&format!("host: media.example:{port}\r\n")));
            for word in ["authorization", "cookie", "referer", "proxy"] {
                assert!(!head.contains(word), "{word}");
            }
        }
        for (path, told, requests) in [
            ("/empty", "empty_media", 1),
            ("/declared", "too_large", 1),
            ("/longer", "too_large", 1),
            ("/missing", "download_failed", 1),
            ("/nowhere", "redirect_rejected", 1),
            ("/inside", "private_url", 1),
            ("/named", "private_url", 1),
            ("/user", "invalid_url", 1),
            // The first request and three redirects.
            ("/around", "redirect_rejected", 4),
            ("/silent", "timeout", 1),
        ] {
            assert_eq!(
                read(NEAR, &[], &format!("{named}{path}"), bound).await,
                told,
                "{path}"
            );
            let asked = std::mem::take(&mut *heads.lock().unwrap());
            assert_eq!(asked.len(), requests, "{path}");
        }
    }

    #[tokio::test]
    async fn only_the_deployments_own_origin_may_be_private() {
        let (port, heads) = server().await;
        let bound = Bound {
            bytes: 10,
            time: Duration::from_secs(2),
        };
        let origin = format!("http://127.0.0.1:{port}");
        let own = [origin.clone(), format!("http://localhost:{port}")]
            .map(|origin| Url::parse(&origin).unwrap());
        for (guard, origins, address, told) in [
            (GUARD, &own[..], format!("{origin}/picture?a=1"), "bytes"),
            // One of its own may send it on to another, and nowhere else inside.
            (GUARD, &own[..], format!("{origin}/own"), "bytes"),
            (GUARD, &own[..], format!("{origin}/inside"), "private_url"),
            (
                GUARD,
                &own[..0],
                format!("{origin}/picture?a=1"),
                "private_url",
            ),
            // A public address may not send it to one of them.
            (
                NEAR,
                &own[..],
                format!("http://media.example:{port}/own"),
                "private_url",
            ),
        ] {
            assert_eq!(
                read(guard, origins, &address, bound).await,
                told,
                "{address}"
            );
        }
        assert_eq!(heads.lock().unwrap().len(), 5);
    }
}
