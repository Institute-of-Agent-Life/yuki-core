use crate::model::wire::Protocol;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::BTreeSet;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};
fn public_v4(ip: Ipv4Addr) -> bool {
    let [a, b, c, _] = ip.octets();
    !(ip.is_private()
        || ip.is_loopback()
        || ip.is_link_local()
        || ip.is_broadcast()
        || ip.is_documentation()
        || ip.is_multicast()
        || a == 0
        || a >= 240
        || (a == 100 && (64..=127).contains(&b))
        || (a == 198 && matches!(b, 18 | 19))
        || (a == 192 && b == 0 && c == 0))
}
fn public_v6(ip: Ipv6Addr) -> bool {
    if let Some(v4) = ip.to_ipv4_mapped() {
        return public_v4(v4);
    }
    let s = ip.segments();
    // 6to4 carries the IPv4 address its packets go to.
    if s[0] == 0x2002 {
        return public_v4(Ipv4Addr::from((u32::from(s[1]) << 16) | u32::from(s[2])));
    }
    (s[0] & 0xe000) == 0x2000 && !(s[0] == 0x2001 && (s[1] == 0xdb8 || s[1] <= 0x01ff))
}
pub(crate) fn public_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(ip) => public_v4(ip),
        IpAddr::V6(ip) => public_v6(ip),
    }
}
/// A public http(s) URL without credentials, private or loopback hosts, and its host.
pub(crate) fn public(raw: &str) -> Option<(String, String)> {
    let mut url = reqwest::Url::parse(raw).ok()?;
    if !matches!(url.scheme(), "http" | "https")
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return None;
    }
    let host = url
        .host_str()?
        .trim_matches(['[', ']'])
        .trim_end_matches('.')
        .to_lowercase();
    if let Ok(ip) = host.parse::<IpAddr>() {
        if !public_ip(ip) {
            return None;
        }
    } else if !host.contains('.')
        || host.ends_with(".localhost")
        || host.ends_with(".local")
        || host.ends_with(".internal")
    {
        return None;
    }
    url.set_fragment(None);
    Some((url.to_string(), host))
}
struct Proof {
    sources: Vec<Value>,
    /// Pages the provider proved it opened; a search hit or a citation is not a read.
    opened: BTreeSet<String>,
    seen: BTreeSet<String>,
    partial: bool,
    /// An answer the oracle takes for no search at all: a call of a tool nobody offered, or a result of a
    /// search nobody made. Nothing in it is a source.
    invalid: bool,
    events: u64,
    /// Whether any search came to its end.
    searched: bool,
}
impl Proof {
    fn add(&mut self, node: &Value, href: &str, excerpt: &str) {
        let Some((url, domain)) = node[href].as_str().and_then(public) else {
            return;
        };
        let title = node["title"].as_str().unwrap_or("");
        let snippet = node[excerpt].as_str().unwrap_or("");
        if self.seen.insert(url.clone()) {
            let id = format!("{:x}", Sha256::digest(url.as_bytes()));
            self.sources.push(json!({"source_id":format!("native-{}",&id[..16]),"url":url,"domain":domain,"title":title}));
        }
        // What one mention of a page leaves out another may say. An empty snippet is left out, as upstream
        // drops empty fields.
        if let Some(source) = self.sources.iter_mut().find(|s| s["url"] == url.as_str()) {
            if source["title"] == "" {
                source["title"] = json!(title);
            }
            if source["snippet"].is_null() && !snippet.is_empty() {
                source["snippet"] = json!(snippet);
            }
        }
    }
    fn responses(&mut self, v: &Value) {
        // A page it opened is named after what it found and cited.
        let mut opened = Vec::new();
        self.partial |= v["status"] != "completed";
        for i in v["output"].as_array().into_iter().flatten() {
            if i["type"] == "web_search_call" {
                self.events += 1;
                if i["status"] != "completed" {
                    self.partial = true;
                    continue;
                }
                self.searched = true;
                for source in i["action"]["sources"].as_array().into_iter().flatten() {
                    self.add(source, "url", "")
                }
                if matches!(i["action"]["type"].as_str(), Some("open_page" | "find")) {
                    if let Some((url, _)) = i["action"]["url"].as_str().and_then(public) {
                        self.opened.insert(url);
                        opened.push(&i["action"]);
                    }
                }
            } else if i["type"] == "message" {
                for part in i["content"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter(|p| p["type"] == "output_text")
                {
                    for a in part["annotations"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter(|p| p["type"] == "url_citation")
                    {
                        self.add(a, "url", "")
                    }
                }
            } else if i["type"] == "function_call" {
                self.invalid = true
            }
        }
        for action in opened {
            self.add(action, "url", "")
        }
    }
    fn chat(&mut self, v: &Value) {
        let choice = &v["choices"][0];
        let cut = choice["finish_reason"] == "length";
        self.partial |= cut;
        for cited in choice["message"]["annotations"]
            .as_array()
            .into_iter()
            .flatten()
        {
            let nested = &cited["url_citation"];
            if nested.is_object() {
                self.add(
                    nested,
                    if nested["url"].is_string() {
                        "url"
                    } else {
                        "source_url"
                    },
                    "",
                )
            } else if cited["type"] == "url_citation" {
                self.add(
                    cited,
                    if cited["url"].is_string() {
                        "url"
                    } else {
                        "source_url"
                    },
                    "",
                )
            }
        }
        // Chat tells of its search only by what it cites.
        if !self.sources.is_empty() && !cut {
            self.events += 1;
            self.searched = true;
        }
        self.invalid |= choice["message"]["tool_calls"]
            .as_array()
            .is_some_and(|calls| !calls.is_empty());
    }
    fn messages(&mut self, v: &Value) {
        self.partial |= v["stop_reason"] != "end_turn";
        let mut active = BTreeSet::new();
        for block in v["content"].as_array().into_iter().flatten() {
            match block["type"].as_str() {
                Some("server_tool_use") if block["name"] == "web_search" => {
                    if let Some(id) = block["id"].as_str() {
                        if !active.insert(id) {
                            self.partial = true
                        }
                        self.events += 1;
                    }
                }
                Some("web_search_tool_result") => {
                    if block["tool_use_id"]
                        .as_str()
                        .is_none_or(|id| !active.remove(id))
                    {
                        self.invalid = true;
                        continue;
                    }
                    if !block["content"].is_array() {
                        self.partial = true;
                        continue;
                    }
                    self.searched = true;
                    for s in block["content"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter(|s| s["type"] == "web_search_result")
                    {
                        self.add(s, "url", "content")
                    }
                }
                Some("text") => {
                    for cited in block["citations"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter(|c| c["type"] == "web_search_result_location")
                    {
                        self.add(cited, "url", "cited_text")
                    }
                }
                Some("tool_use") => self.invalid = true,
                _ => {}
            }
        }
        self.partial |= !active.is_empty();
    }
    fn gemini(&mut self, v: &Value) {
        let candidate = &v["candidates"][0];
        self.partial |= candidate["finishReason"] != "STOP";
        let metadata = &candidate["groundingMetadata"];
        let any = |name: &str| {
            metadata[name]
                .as_array()
                .is_some_and(|list| !list.is_empty())
        };
        if any("groundingChunks") || any("webSearchQueries") {
            self.events += 1;
            self.searched = true;
        }
        for part in metadata["groundingChunks"].as_array().into_iter().flatten() {
            self.add(&part["web"], "uri", "")
        }
        for part in candidate["content"]["parts"]
            .as_array()
            .into_iter()
            .flatten()
        {
            self.invalid |= part["functionCall"].is_object();
        }
    }
}
/// The text a provider answered with: for read_webpage, what it read from the page.
fn answer_text(p: Protocol, raw: &Value) -> String {
    let mut out: Vec<&str> = Vec::new();
    if p.is_messages() {
        for block in raw["content"].as_array().into_iter().flatten() {
            if block["type"] == "text" {
                out.extend(block["text"].as_str());
            }
        }
    } else if p.is_gemini() {
        for part in raw["candidates"][0]["content"]["parts"]
            .as_array()
            .into_iter()
            .flatten()
        {
            out.extend(part["text"].as_str());
        }
    } else if p.is_chat() {
        out.extend(raw["choices"][0]["message"]["content"].as_str());
    } else {
        for item in raw["output"].as_array().into_iter().flatten() {
            for part in item["content"].as_array().into_iter().flatten() {
                if item["type"] == "message" && part["type"] == "output_text" {
                    out.extend(part["text"].as_str());
                }
            }
        }
    }
    out.concat()
}
pub fn collect(p: Protocol, raw: &Value, request: &super::Query) -> Value {
    let mut proof = Proof {
        sources: vec![],
        opened: BTreeSet::new(),
        seen: BTreeSet::new(),
        partial: false,
        invalid: false,
        events: 0,
        searched: false,
    };
    if p.is_messages() {
        proof.messages(raw)
    } else if p.is_gemini() {
        proof.gemini(raw)
    } else if p.is_chat() {
        proof.chat(raw)
    } else {
        proof.responses(raw)
    }
    if proof.invalid {
        proof.sources.clear();
        proof.opened.clear();
        proof.partial = true;
    }
    if let Some(asked) = &request.url {
        // read_webpage extracts the page it was asked for (upstream provider.extract): only
        // that URL, proven read, with the text read from it, is complete.
        let asked = public(asked).map(|(url, _)| url);
        let page: Vec<Value> = proof
            .sources
            .into_iter()
            .filter(|s| asked.is_some() && s["url"].as_str() == asked.as_deref())
            .collect();
        let text = answer_text(p, raw);
        let read =
            asked.as_ref().is_some_and(|u| proof.opened.contains(u)) && !text.trim().is_empty();
        let status = if page.is_empty() {
            "no_page_evidence"
        } else if proof.partial || !read {
            "partial"
        } else {
            "complete"
        };
        return json!({"provider":"native_search_bridge","url":asked,"question":request.query,"status":status,
            "partial_failure":status != "complete","content":read.then_some(text),"sources":page,"native_events":proof.events});
    }
    let no_sources = proof.sources.is_empty();
    let mut found = json!({"provider":"native_search_bridge","query":request.query,"status":if no_sources{"no_search_evidence"}else if proof.partial{"partial"}else{"complete"},"partial_failure":proof.partial||no_sources,"sources":proof.sources,"native_events":proof.events,"searched":proof.searched});
    if !no_sources {
        // The days reached the provider only as words, so no source was held to them. That is said, and
        // makes the search no less whole.
        if request.start_date.is_some()
            || request.end_date.is_some()
            || request.time_range.is_some()
        {
            found["date_filter_unverified"] = json!(true);
        }
        let mut summary = answer_text(p, raw);
        if p == Protocol::OpenaiResponses {
            summary = unmarked(&summary);
        }
        if !summary.trim().is_empty() {
            found["provider_summary"] = json!(summary.trim());
        }
    }
    found
}
/// The text without the marks OpenAI puts where it cites (oracle `openai_responses._CITATION`).
fn unmarked(text: &str) -> String {
    let mut out = String::new();
    let mut rest = text;
    while let Some((at, open)) = first(rest, ["\u{e200}", "\\ue200"]) {
        let inside = &rest[at + open..];
        let Some((end, close)) = first(inside, ["\u{e201}", "\\ue201"]) else {
            break;
        };
        if inside[..end].contains('\n') {
            out.push_str(&rest[..at + open]);
            rest = inside;
        } else {
            out.push_str(&rest[..at]);
            rest = &inside[end + close..];
        }
    }
    out + rest
}
/// Where the first of two marks is, and how long it is.
fn first(text: &str, marks: [&str; 2]) -> Option<(usize, usize)> {
    marks
        .iter()
        .filter_map(|mark| text.find(mark).map(|at| (at, mark.len())))
        .min()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_address_that_leads_inside_is_not_public() {
        for link in [
            "http://127.0.0.1/",
            "http://2130706433/",
            "http://0x7f.1/",
            "http://[::1]/",
            "http://[::ffff:10.0.0.1]/",
            "http://[64:ff9b::a00:1]/",
            "http://[2002:a00:1::1]/",
            "http://[2001:0:a00:1::1]/",
            "http://[fd00::1]/",
            "http://169.254.169.254/",
            "http://localhost./",
            "http://a.localhost/",
            "http://user@example.org/",
            "http://user:word@example.org/",
            "ftp://example.org/",
        ] {
            assert!(public(link).is_none(), "{link}");
        }
        for link in [
            "https://example.org:8443/a",
            "http://[2606:4700::1111]/",
            "http://[2002:808:808::1]/",
        ] {
            assert!(public(link).is_some(), "{link}");
        }
    }

    fn asked(topics: Value) -> super::super::Query {
        serde_json::from_value(topics).unwrap()
    }

    #[test]
    fn a_chat_model_searched_where_it_cites() {
        let answer = |finish: &str, annotations: Value| json!({"choices":[{"finish_reason":finish,"message":{"role":"assistant","content":"found","annotations":annotations}}]});
        let cited = json!([
            {"type":"url_citation","url_citation":{"url":"https://example.com/a","title":"A"}},
            {"type":"url_citation","source_url":"https://example.com/b"},
            {"type":"file_citation","url":"https://example.com/c"}]);
        let query = asked(json!({"query":"q"}));
        for (raw, status, sources) in [
            (answer("stop", cited.clone()), "complete", 2),
            (answer("length", cited), "partial", 2),
            (answer("stop", json!([])), "no_search_evidence", 0),
        ] {
            let found = collect(Protocol::Chat, &raw, &query);
            assert_eq!(found["status"], status);
            assert_eq!(found["sources"].as_array().unwrap().len(), sources);
        }
    }

    #[test]
    fn only_what_its_own_search_proved_is_a_source() {
        let whole = "original source body ".repeat(1000);
        let answer = json!({"stop_reason":"end_turn","content":[
            {"type":"text","text":"see https://invented.example/body","citations":[
                {"type":"web_search_result_location","url":"https://example.com/cited","title":"Cited","cited_text":whole},
                {"type":"char_location","url":"https://example.com/other"},
                {"type":"web_search_result_location","url":"http://127.0.0.1/private"}]},
            {"type":"server_tool_use","name":"web_search","id":"a"},
            {"type":"web_search_tool_result","tool_use_id":"a","content":[
                {"type":"web_search_result","url":"https://example.com/native","title":"N","content":whole},
                {"type":"web_search_result","url":"https://example.com/cited","title":"later"}]},
            {"type":"server_tool_use","name":"web_search","id":"b"},
            {"type":"web_search_tool_result","tool_use_id":"b","content":{"error_code":"unavailable"}}]});
        let query = asked(json!({"query":"q","max_results":1}));
        let found = collect(Protocol::AnthropicMessages, &answer, &query);
        let urls: Vec<_> = found["sources"]
            .as_array()
            .unwrap()
            .iter()
            .map(|s| (s["url"].as_str().unwrap(), s["title"].as_str().unwrap()))
            .collect();
        assert_eq!(
            urls,
            [
                ("https://example.com/cited", "Cited"),
                ("https://example.com/native", "N")
            ]
        );
        assert_eq!(found["sources"][0]["snippet"], whole.as_str());
        assert_eq!(found["sources"][1]["snippet"], whole.as_str());
        assert_eq!(found["status"], "partial");
        let mut foreign = answer;
        foreign["content"][2]["tool_use_id"] = json!("nobody's");
        let found = collect(Protocol::AnthropicMessages, &foreign, &query);
        assert_eq!(
            (found["status"].as_str(), &found["sources"]),
            (Some("no_search_evidence"), &json!([]))
        );
        assert!(found.get("provider_summary").is_none());
    }

    /// T3881, but for the excerpt of the citation, which no Responses answer carries.
    #[test]
    fn a_page_the_provider_opened_is_a_source_and_one_it_could_not_is_none() {
        let answer = json!({"status":"completed","output":[
            {"type":"web_search_call","id":"opened","status":"completed",
                "action":{"type":"open_page","url":"https://example.com/opened"}},
            {"type":"web_search_call","id":"failed","status":"failed",
                "action":{"type":"open_page","url":"https://example.com/failed"}},
            {"type":"message","content":[{"type":"output_text","text":"Original upstream synthesis",
                "annotations":[{"type":"url_citation","url":"https://example.com/cited"}]}]}]});
        let found = collect(
            Protocol::OpenaiResponses,
            &answer,
            &asked(json!({"query":"query"})),
        );
        let urls: Vec<&Value> = found["sources"]
            .as_array()
            .unwrap()
            .iter()
            .map(|source| &source["url"])
            .collect();
        assert_eq!(
            urls,
            ["https://example.com/cited", "https://example.com/opened"]
        );
        assert_eq!(found["provider_summary"], "Original upstream synthesis");
        assert_eq!(found["partial_failure"], true);
        assert!(found["sources"][0].get("relevant_content").is_none());
    }

    #[test]
    fn a_search_within_days_is_whole_and_says_the_days_were_not_checked() {
        let answer = json!({"status":"completed","output":[
            {"type":"web_search_call","status":"completed","action":{"type":"open_page","url":"https://example.com/opened"}},
            {"type":"message","content":[{"type":"output_text",
                "text":" It is so\u{e200}cite\u{e202}turn0\u{e201}. ",
                "annotations":[{"type":"url_citation","url":"https://example.com/cited"}]}]}]});
        let found = collect(
            Protocol::OpenaiResponses,
            &answer,
            &asked(json!({"query":"q","time_range":"week"})),
        );
        assert_eq!(found["status"], "complete");
        assert_eq!(found["date_filter_unverified"], true);
        assert_eq!(found["provider_summary"], "It is so.");
        assert_eq!(found["sources"][0]["url"], "https://example.com/cited");
        assert_eq!(found["sources"][1]["url"], "https://example.com/opened");
        let found = collect(
            Protocol::OpenaiResponses,
            &answer,
            &asked(json!({"query":"q"})),
        );
        assert!(found.get("date_filter_unverified").is_none());
        assert_eq!(
            unmarked("a\\ue200b\\ue201c \u{e200}open"),
            "ac \u{e200}open"
        );
    }
}
