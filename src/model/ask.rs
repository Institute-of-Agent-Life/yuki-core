//! The logical request every hop of a route builds its own body from.
//!
//! A hop never reshapes a body built for another profile. It encodes the request again with its
//! own protocol, wire options and limits, so what the head's options dropped (a forced tool
//! choice, say) comes back from the request itself. A body that holds what only its own
//! protocol can read back (reasoning, signatures, typed output items) has no request to rebuild
//! from: it stays with the hop that holds that state (oracle executor).

use super::{
    chat::{Mode, Task},
    messages,
    wire::Protocol,
};
use crate::{Result, context::protocol_objects as objects, runtime::main::Config};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

/// An attachment sent after the request's turns, in each hop's own encoding.
#[derive(Clone, Serialize, Deserialize)]
pub(crate) struct Media {
    pub mime: String,
    /// Base64.
    pub data: String,
}

#[derive(Clone, Serialize, Deserialize)]
pub(crate) struct Ask {
    /// A Chat layout without any profile's own fields: its turns, and the tools, tool choice or
    /// response format its Task or declarations add.
    pub layout: Value,
    pub task: Option<Task>,
    /// Whether the request uses provider-native web search.
    pub native: bool,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub media: Vec<Media>,
}

impl Ask {
    /// Whether a hop declares what this request needs: its Task's structured mode, function
    /// tools, native search, image input, and an encoding for each audio MIME type.
    pub(crate) fn admits(&self, cfg: &Config) -> bool {
        let declared = |capability: &str| {
            cfg.profile_binding
                .as_ref()
                .is_some_and(|binding| binding.declares(capability))
        };
        let mode = match self.task.as_ref().map(|task| &task.mode) {
            Some(Mode::FunctionTool) => declared("tools"),
            Some(Mode::JsonSchema) => declared("structured_output"),
            // A hop that declares nothing is asked in the prompt alone (Protocol::request).
            Some(Mode::TextJson) | None => true,
        };
        let tools = self.layout["tools"].as_array().is_none_or(Vec::is_empty) || declared("tools");
        mode && tools && (!self.native || cfg.native_web_search) && self.carries_media(cfg)
    }

    /// Whether a hop takes every image and audio part this request carries.
    fn carries_media(&self, cfg: &Config) -> bool {
        let mimes = self.mimes();
        let images = !mimes.iter().any(|mime| mime.starts_with("image/")) || cfg.vision_input;
        images
            && mimes
                .iter()
                .filter(|mime| !mime.starts_with("image/"))
                .all(|mime| carries_audio(cfg.protocol, mime))
    }

    /// The head's own body for a conversation a fallback answered, or None when the head cannot
    /// take what it carries, such as an image only the fallback could see. The head is the
    /// route's own profile, so its declared mode and tools are the ones the request was built for.
    pub(crate) fn rebuild(&self, head: &Config) -> Option<Value> {
        self.carries_media(head)
            .then(|| self.encode(&self.hop(head)).ok())
            .flatten()
    }

    /// The MIME type of every attachment and media part the request carries.
    fn mimes(&self) -> Vec<String> {
        let parts = self.layout["messages"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|turn| turn["content"].as_array())
            .flatten()
            .filter_map(|part| match part["type"].as_str() {
                Some("image_url") => Some("image/*".to_owned()),
                Some("input_audio") => Some(match part["input_audio"]["format"].as_str() {
                    Some("mp3") => "audio/mpeg".to_owned(),
                    Some("wav") => "audio/wav".to_owned(),
                    _ => "audio/*".to_owned(),
                }),
                _ => None,
            });
        self.media
            .iter()
            .map(|media| media.mime.clone())
            .chain(parts)
            .collect()
    }

    /// The configuration a hop sends this request with: native tools only when the request
    /// uses them, since a profile with them adds none the request did not have.
    pub(crate) fn hop(&self, cfg: &Config) -> Config {
        let mut cfg = cfg.clone();
        cfg.native_web_search = self.native;
        if !self.native {
            cfg.gemini_mixed_tools = false;
        }
        cfg
    }

    /// The body `cfg` sends this request as. Chat carries the layout as it is; another
    /// protocol encodes the plain opening turns together, then each later turn in its own form.
    pub(crate) fn encode(&self, cfg: &Config) -> Result<Value> {
        let p = cfg.protocol;
        let turns = self.layout["messages"]
            .as_array()
            .ok_or("missing logical turns")?;
        let opening = if p.is_chat() {
            turns.len()
        } else {
            turns.iter().take_while(|turn| plain(turn)).count()
        };
        let mut layout = self.layout.clone();
        layout["messages"] = json!(turns[..opening]);
        if p.is_chat() {
            for turn in layout["messages"].as_array_mut().into_iter().flatten() {
                rehint(cfg, turn);
            }
        }
        layout["model"] = json!(cfg.model);
        layout["max_tokens"] = json!(cfg.max_output);
        let mut body = p.request(layout, cfg, self.task.as_ref())?;
        for turn in &turns[opening..] {
            append(cfg, &mut body, turn)?;
        }
        for media in &self.media {
            attach(p, &mut body, media)?;
        }
        if p.is_messages() {
            messages::cache_last(&mut body)?;
        }
        Ok(body)
    }
}

fn plain(turn: &Value) -> bool {
    // An empty answer has no text part for an opening encoder to write (assistant()).
    matches!(turn["role"].as_str(), Some("system" | "user" | "assistant"))
        && turn["content"]
            .as_str()
            .is_some_and(|text| !text.is_empty() || turn["role"] != "assistant")
        && turn["tool_calls"].is_null()
}

/// Whether a protocol has an encoding for an audio MIME type (aux route rules).
pub(crate) fn carries_audio(p: Protocol, mime: &str) -> bool {
    p.is_gemini() || audio_format(p, mime).is_some()
}

fn audio_format(p: Protocol, mime: &str) -> Option<&'static str> {
    if !p.is_chat() {
        return None;
    }
    match mime {
        "audio/wav" | "audio/x-wav" => Some("wav"),
        "audio/mpeg" => Some("mp3"),
        _ => None,
    }
}

/// Appends one attachment in `p`'s own encoding.
pub(crate) fn attach(p: Protocol, body: &mut Value, media: &Media) -> Result<()> {
    if media.mime.starts_with("image/") {
        return crate::media::append_native_image(p, body, &media.mime, &media.data);
    }
    if p.is_gemini() {
        body["contents"]
            .as_array_mut()
            .ok_or("missing Gemini contents")?
            .push(json!({"role":"user","parts":[{"inlineData":{"mimeType":media.mime,"data":media.data}}]}));
        return Ok(());
    }
    let format = audio_format(p, &media.mime).ok_or("audio MIME unavailable on Chat route")?;
    body["messages"].as_array_mut().ok_or("missing Chat messages")?.push(
        json!({"role":"user","content":[{"type":"input_audio","input_audio":{"data":media.data,"format":format}}]}),
    );
    Ok(())
}

fn items(p: Protocol, body: &mut Value) -> Result<&mut Vec<Value>> {
    body[objects::key(p)]
        .as_array_mut()
        .ok_or_else(|| "missing provider turns".into())
}

/// Appends one turn of the logical request to a body of another protocol than Chat.
fn append(cfg: &Config, body: &mut Value, turn: &Value) -> Result<()> {
    let p = cfg.protocol;
    let text = turn["content"].as_str();
    match turn["role"].as_str() {
        Some("system") => {
            let text = text.ok_or("invalid system turn")?;
            if p.is_gemini() {
                let instruction = &mut body["systemInstruction"];
                if instruction["parts"].is_null() {
                    *instruction = json!({"parts":[]});
                }
                instruction["parts"]
                    .as_array_mut()
                    .ok_or("invalid Gemini system instruction")?
                    .push(json!({"text":text}));
            } else if p.is_messages() {
                if body["system"].is_null() {
                    body["system"] = json!([]);
                }
                body["system"]
                    .as_array_mut()
                    .ok_or("invalid Messages system")?
                    .push(json!({"type":"text","text":text}));
            } else {
                items(p, body)?.push(json!({"role":"system","content":text}));
            }
            Ok(())
        }
        Some("user") => match &turn["content"] {
            Value::String(text) => p.user(body, text),
            Value::Array(parts) => {
                let made = crate::context::request_media::made(turn);
                for part in parts {
                    user_part(cfg, body, part, made)?;
                }
                Ok(())
            }
            _ => Err("invalid user turn".into()),
        },
        Some("assistant") => assistant(
            p,
            body,
            text,
            turn["tool_calls"]
                .as_array()
                .map(Vec::as_slice)
                .unwrap_or_default(),
        ),
        Some("tool") => p.output(
            body,
            turn["tool_call_id"]
                .as_str()
                .ok_or("missing original call ID")?,
            text.ok_or("invalid tool result")?,
        ),
        _ => Err("unsupported logical turn".into()),
    }
}

/// Has the pictures a tool made in a Chat turn read at the resolution `cfg` asks for, not the one another hop did.
fn rehint(cfg: &Config, turn: &mut Value) {
    let made = crate::context::request_media::made(turn);
    crate::context::request_media::unmark(turn);
    if !made {
        return;
    }
    for part in turn["content"].as_array_mut().into_iter().flatten() {
        if part["type"] == "image_url" {
            if let Some(image) = part["image_url"].as_object_mut() {
                image.remove("detail");
            }
            super::profile_store::wire::tool_image(cfg, part);
        }
    }
}

fn user_part(cfg: &Config, body: &mut Value, part: &Value, made: bool) -> Result<()> {
    let p = cfg.protocol;
    match part["type"].as_str() {
        Some("text") => p.user(body, part["text"].as_str().ok_or("invalid text part")?),
        Some("image_url") => {
            let url = part["image_url"]["url"]
                .as_str()
                .or(part["image_url"].as_str())
                .ok_or("invalid image part")?;
            let (mime, data) = url
                .strip_prefix("data:")
                .and_then(|rest| rest.split_once(";base64,"))
                .ok_or("only an inline image is carried to another protocol")?;
            let mut image = crate::media::image_block(p, mime, data);
            if made {
                super::profile_store::wire::tool_image(cfg, &mut image);
            }
            crate::media::push_image(p, body, image)
        }
        Some("input_audio") => {
            let audio = &part["input_audio"];
            let mime = match audio["format"].as_str() {
                Some("wav") => "audio/wav",
                Some("mp3") => "audio/mpeg",
                _ => return Err("invalid audio part".into()),
            };
            let data = audio["data"].as_str().ok_or("invalid audio part")?;
            attach(
                p,
                body,
                &Media {
                    mime: mime.into(),
                    data: data.into(),
                },
            )
        }
        _ => Err("unsupported user part".into()),
    }
}

fn assistant(p: Protocol, body: &mut Value, text: Option<&str>, calls: &[Value]) -> Result<()> {
    // An empty answer is no text: no protocol takes an empty text part.
    let text = text.filter(|text| !text.is_empty());
    let call = |c: &Value| -> Result<(String, String, Value)> {
        let function = &c["function"];
        let arguments = function["arguments"]
            .as_str()
            .ok_or("missing original arguments")?;
        Ok((
            c["id"].as_str().ok_or("missing original call ID")?.into(),
            function["name"]
                .as_str()
                .ok_or("missing function name")?
                .into(),
            serde_json::from_str(arguments)?,
        ))
    };
    if p.is_gemini() {
        let mut parts: Vec<Value> = text.map(|t| json!({"text":t})).into_iter().collect();
        for c in calls {
            let (id, name, args) = call(c)?;
            parts.push(json!({"functionCall":{"name":name,"args":args,"id":id}}));
        }
        items(p, body)?.push(json!({"role":"model","parts":parts}));
    } else if p.is_messages() {
        let mut blocks: Vec<Value> = text
            .map(|t| json!({"type":"text","text":t}))
            .into_iter()
            .collect();
        for c in calls {
            let (id, name, input) = call(c)?;
            blocks.push(json!({"type":"tool_use","id":id,"name":name,"input":input}));
        }
        // Messages takes no message without content.
        if !blocks.is_empty() {
            messages::append(body, "assistant", &blocks)?;
        }
    } else {
        let items = items(p, body)?;
        if let Some(text) = text {
            items.push(json!({"role":"assistant","content":text}));
        }
        for c in calls {
            let (id, name, _) = call(c)?;
            items.push(json!({"type":"function_call","call_id":id,"name":name,
                "arguments":c["function"]["arguments"]}));
        }
    }
    Ok(())
}

/// The neutral turns a body holds, or None when it holds anything only its own protocol can
/// read back. Such a body carries its hop's provider state and stays on that hop.
pub(crate) fn turns(p: Protocol, body: &Value) -> Option<Vec<Value>> {
    let mut turns = system(p, body)?;
    turns.extend(neutral(p, &objects::parts(p, body).ok()?)?);
    Some(turns)
}

fn system(p: Protocol, body: &Value) -> Option<Vec<Value>> {
    let parts = if p.is_chat() {
        return Some(vec![]);
    } else if p.is_gemini() {
        &body["systemInstruction"]["parts"]
    } else if p.is_messages() {
        &body["system"]
    } else {
        let rules = body["instructions"].as_str().unwrap_or_default();
        return Some(if rules.is_empty() {
            vec![]
        } else {
            vec![json!({"role":"system","content":rules})]
        });
    };
    parts
        .as_array()
        .map(Vec::as_slice)
        .unwrap_or_default()
        .iter()
        .map(|part| {
            part["text"]
                .as_str()
                .map(|t| json!({"role":"system","content":t}))
        })
        .collect()
}

/// Neutral turns for parts of a `p` body, or None when any part is the provider's own.
pub(crate) fn neutral(p: Protocol, parts: &[Value]) -> Option<Vec<Value>> {
    parts.iter().map(|part| portable(p, part)).collect()
}

/// A Chat assistant turn that keeps reasoning or structured content is its provider's.
pub(crate) fn own_chat(turn: &Value) -> bool {
    turn["role"] == "assistant"
        && (turn["content"].is_array()
            || [
                "reasoning_details",
                "reasoning",
                "reasoning_content",
                "encrypted_content",
            ]
            .iter()
            .any(|field| !turn[*field].is_null()))
}

fn portable(p: Protocol, part: &Value) -> Option<Value> {
    let text = |role: &str, value: &Value| value.as_str().map(|t| json!({"role":role,"content":t}));
    let only = |object: &Value, keys: &[&str]| {
        object
            .as_object()
            .is_some_and(|fields| fields.keys().all(|key| keys.contains(&key.as_str())))
    };
    if p.is_chat() {
        return (!own_chat(part)).then(|| part.clone());
    }
    if p.is_messages() {
        let block = &part["block"];
        if block["type"] != "text" || !only(block, &["type", "text", "cache_control"]) {
            return None;
        }
        return text(part["role"].as_str()?, &block["text"]);
    }
    if p.is_gemini() {
        let role = match part["role"].as_str()? {
            "user" => "user",
            "model" => "assistant",
            _ => return None,
        };
        // A STOP answer may carry any number of plain text parts, or none (gemini::replay); the
        // answer read from it is their text joined (gemini::decode).
        let parts = part["parts"].as_array()?;
        let mut joined = String::new();
        for single in parts {
            if !only(single, &["text"]) {
                return None;
            }
            joined.push_str(single["text"].as_str()?);
        }
        return Some(json!({"role":role,"content":joined}));
    }
    // Responses: only an untyped role and text item is portable.
    if !only(part, &["role", "content"])
        || !matches!(part["role"].as_str()?, "user" | "assistant" | "system")
    {
        return None;
    }
    text(part["role"].as_str()?, &part["content"])
}

/// The parts neutral turns take in `cfg`'s protocol, as a body built from them holds them.
pub(crate) fn render(cfg: &Config, turns: &[Value]) -> Result<Vec<Value>> {
    let ask = Ask {
        layout: json!({"stream":false,"messages":turns}),
        task: None,
        native: false,
        media: vec![],
    };
    objects::parts(cfg.protocol, &ask.encode(&ask.hop(cfg))?)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn on(protocol: &str, vision: bool, capabilities: &[&str]) -> Config {
        serde_json::from_value(json!({"endpoint":"http://127.0.0.1:9/v1","model":"p-model","name":"Yuki",
            "merge_ms":0,"root_slots":4,"max_input_units":10000,"max_output":100,"protocol":protocol,
            "vision_input":vision,"profile_binding":{"id":"p","credential_hash":"p",
                "fallbacks":[],"profile":{"id":"p","provider":"fixture","capabilities":capabilities,
                    "default_max_output_tokens":100,"timeout_seconds":10.0}}}))
        .unwrap()
    }

    fn ask(turns: Value, media: Vec<Media>) -> Ask {
        Ask {
            layout: json!({"stream":false,"messages":turns}),
            task: None,
            native: false,
            media,
        }
    }

    #[test]
    fn a_fallback_encodes_an_image_in_its_own_protocol() {
        let image = Media {
            mime: "image/png".into(),
            data: "AAAA".into(),
        };
        let request = ask(json!([{"role":"user","content":"look"}]), vec![image]);
        let responses = on("openai_responses", true, &["tools"]);
        assert!(request.admits(&responses));
        let body = request.encode(&responses).unwrap();
        let image = body["input"]
            .as_array()
            .unwrap()
            .iter()
            .flat_map(|item| item["content"].as_array().into_iter().flatten())
            .find(|part| part["type"] == "input_image")
            .cloned();
        assert_eq!(
            image,
            Some(json!({"type":"input_image","image_url":"data:image/png;base64,AAAA"}))
        );
        assert!(!request.admits(&on("openai_responses", false, &["tools"])));
    }

    #[test]
    fn only_a_picture_a_tool_made_says_how_it_is_read_and_each_hop_says_it_its_own_way() {
        let with = |vendor: &str, protocol: &str, options: Value| {
            let mut cfg = on(protocol, true, &["tools"]);
            let mut profile = json!({"id":"p","provider":vendor,"wire_options":options});
            profile["wire_options"] = crate::model::profile_store::options(&profile).unwrap();
            cfg.profile_binding.as_mut().unwrap().profile = profile;
            cfg
        };
        let picture = json!({"type":"image_url","image_url":{"url":"data:image/png;base64,AAAA","detail":"original"}});
        let sent = json!({"type":"image_url","image_url":{"url":"data:image/png;base64,BBBB"}});
        let title = crate::context::request_media::header(
            "c",
            "o",
            &["media_artifact_handle=h".to_owned()],
        );
        let request = ask(
            json!([{"role":"user","content":[{"type":"text","text":title},picture]},
                {"role":"user","content":[{"type":"text","text":"look"},sent]}]),
            vec![],
        );
        let quiet = json!({"tool_image_detail":null});
        for (vendor, protocol, options, made) in [
            ("openai", "chat", json!({}), json!({"detail":"original"})),
            (
                "azure_openai",
                "chat",
                json!({}),
                json!({"detail":"original"}),
            ),
            ("qwen", "chat", json!({}), json!({})),
            ("openrouter", "chat", json!({}), json!({})),
            (
                "qwen",
                "chat",
                json!({"tool_image_detail":"high"}),
                json!({"detail":"high"}),
            ),
            (
                "openai",
                "openai_responses",
                json!({}),
                json!({"detail":"original"}),
            ),
            ("openai", "openai_responses", quiet, json!({})),
            ("fixture", "openai_responses", json!({}), json!({})),
            ("gemini", "gemini", json!({}), json!({})),
            (
                "gemini",
                "gemini",
                json!({"tool_image_media_resolution":"ultra_high"}),
                json!({"mediaResolution":{"level":"MEDIA_RESOLUTION_ULTRA_HIGH"}}),
            ),
            ("anthropic", "anthropic_messages", json!({}), json!({})),
        ] {
            let cfg = with(vendor, protocol, options);
            let body = request.encode(&cfg).unwrap();
            let mut seen = vec![];
            for turn in body[objects::key(cfg.protocol)].as_array().unwrap() {
                for part in turn["parts"]
                    .as_array()
                    .or(turn["content"].as_array())
                    .into_iter()
                    .flatten()
                {
                    let text = part.to_string();
                    if !text.contains("AAAA") && !text.contains("BBBB") {
                        continue;
                    }
                    let mut hints = json!({});
                    for hint in [&part["detail"], &part["image_url"]["detail"]] {
                        if !hint.is_null() {
                            hints["detail"] = hint.clone();
                        }
                    }
                    if !part["mediaResolution"].is_null() {
                        hints["mediaResolution"] = part["mediaResolution"].clone();
                    }
                    seen.push(hints);
                }
            }
            assert_eq!(seen, [made, json!({})], "{vendor} {protocol}");
        }
    }

    #[test]
    fn audio_needs_an_audio_protocol_rather_than_image_input() {
        let wav = |mime: &str| {
            ask(
                json!([{"role":"user","content":"listen"}]),
                vec![Media {
                    mime: mime.into(),
                    data: "AAAA".into(),
                }],
            )
        };
        let gemini = on("gemini", false, &[]);
        assert!(wav("audio/wav").admits(&gemini));
        let body = wav("audio/wav").encode(&gemini).unwrap();
        assert_eq!(
            body["contents"][1]["parts"][0]["inlineData"]["mimeType"],
            "audio/wav"
        );
        assert!(wav("audio/wav").admits(&on("chat", false, &[])));
        assert!(!wav("audio/ogg").admits(&on("chat", false, &[])));
        assert!(!wav("audio/wav").admits(&on("openai_responses", true, &[])));
        // Audio already in a Chat turn needs the same of a hop as an attachment does.
        let spoken = ask(
            json!([{"role":"user","content":[{"type":"input_audio","input_audio":{"data":"AAAA","format":"wav"}}]}]),
            vec![],
        );
        assert!(spoken.admits(&gemini));
        assert!(!spoken.admits(&on("openai_responses", true, &[])));
    }

    #[test]
    fn a_conversation_moves_back_to_a_head_only_when_the_head_takes_its_images() {
        let seen = ask(
            json!([{"role":"user","content":"look"},
                {"role":"user","content":[{"type":"image_url","image_url":{"url":"data:image/png;base64,AAAA"}}]}]),
            vec![],
        );
        assert!(seen.rebuild(&on("chat", false, &[])).is_none());
        let body = seen.rebuild(&on("openai_responses", true, &[])).unwrap();
        assert_eq!(body["model"], "p-model");
    }

    #[test]
    fn a_drawing_first_sent_without_a_hint_gets_one_from_a_later_hop() {
        use crate::context::request_media::{header, mark};
        let shown = |op: &str, data: &str| {
            json!({"role":"user","content":[
                {"type":"text","text":header("c", op, &["artifact_id=v".to_owned()])},
                {"type":"image_url","image_url":{"url":format!("data:image/png;base64,{data}")}}]})
        };
        let mut turns = vec![shown("drawn", "AAAA"), shown("own", "BBBB")];
        mark(&mut turns, &["drawn".to_owned()]);
        let mut cfg = on("chat", true, &["tools"]);
        let mut profile = json!({"id":"p","provider":"openai","wire_options":{}});
        profile["wire_options"] = crate::model::profile_store::options(&profile).unwrap();
        cfg.profile_binding.as_mut().unwrap().profile = profile;
        let body = ask(json!(turns), vec![]).encode(&cfg).unwrap();
        let sent = body["messages"].as_array().unwrap();
        assert_eq!(sent[0]["content"][1]["image_url"]["detail"], "original");
        assert!(sent[1]["content"][1]["image_url"]["detail"].is_null());
        // The mark itself stays here.
        assert!(!body.to_string().contains("tool_made"), "{body}");
    }

    #[test]
    fn a_hop_carries_the_task_mode_it_declares() {
        let task = |mode: Mode| Ask {
            task: Some(Task {
                mode,
                schema: json!({"type":"object"}),
                validation_retries: 0,
            }),
            ..ask(json!([{"role":"user","content":"x"}]), vec![])
        };
        assert!(!task(Mode::JsonSchema).admits(&on("chat", false, &["tools"])));
        assert!(task(Mode::JsonSchema).admits(&on("chat", false, &["structured_output"])));
        assert!(!task(Mode::FunctionTool).admits(&on("chat", false, &["structured_output"])));
        assert!(task(Mode::TextJson).admits(&on("anthropic_messages", false, &["tools"])));
    }

    #[test]
    fn a_profile_without_structured_output_is_asked_for_json_in_the_prompt_alone() {
        let task = Task {
            mode: Mode::TextJson,
            schema: json!({"type":"object"}),
            validation_retries: 0,
        };
        let mut layout = json!({"stream":false,"messages":[{"role":"system","content":"rules"},
            {"role":"user","content":"x"}]});
        crate::model::chat::configure(&mut layout, Some(&task), vec![]);
        let request = Ask {
            layout,
            task: Some(task),
            native: false,
            media: vec![],
        };
        let format = |body: &Value| {
            [
                &body["response_format"],
                &body["text"]["format"],
                &body["generationConfig"]["responseMimeType"],
            ]
            .into_iter()
            .any(|field| !field.is_null())
        };
        for protocol in ["chat", "openai_responses", "gemini"] {
            let plain = on(protocol, false, &["tools"]);
            assert!(request.admits(&plain), "{protocol}");
            let body = request.encode(&plain).unwrap();
            assert!(
                body.to_string().contains("Return one JSON object") && !format(&body),
                "{protocol} {body}"
            );
            let declared = on(protocol, false, &["structured_output"]);
            assert!(format(&request.encode(&declared).unwrap()), "{protocol}");
        }
        // Messages has no plain JSON format: it is asked in the prompt whatever it declares.
        for declared in [&["tools"][..], &["structured_output"]] {
            let cfg = on("anthropic_messages", false, declared);
            assert!(request.admits(&cfg));
            let body = request.encode(&cfg).unwrap();
            assert!(
                body["system"]
                    .to_string()
                    .contains("Return one JSON object"),
                "{body}"
            );
            assert!(
                body["output_config"]["format"].is_null() && body["tools"].is_null(),
                "{body}"
            );
        }
    }

    #[test]
    fn a_gemini_answer_of_plain_text_parts_or_none_moves_to_another_hop() {
        // A STOP answer may carry several plain text parts, or none (gemini::replay).
        let body = json!({"contents":[
            {"role":"user","parts":[{"text":"first"}]},
            {"role":"model","parts":[{"text":"two "},{"text":"parts"}]},
            {"role":"user","parts":[{"text":"again"}]},
            {"role":"model","parts":[]},
            {"role":"user","parts":[{"text":"third"}]}]});
        let turns = turns(Protocol::Gemini, &body).expect("plain text carries no provider state");
        assert_eq!(
            json!(turns),
            json!([{"role":"user","content":"first"},{"role":"assistant","content":"two parts"},
                {"role":"user","content":"again"},{"role":"assistant","content":""},
                {"role":"user","content":"third"}])
        );
        // Rebuilt for another protocol, the empty answer adds no empty message.
        let rebuilt = ask(json!(turns), vec![])
            .encode(&on("anthropic_messages", false, &["tools"]))
            .unwrap();
        let messages = rebuilt["messages"].as_array().unwrap();
        assert!(
            messages
                .iter()
                .all(|m| m["content"].as_array().is_some_and(|c| !c.is_empty())),
            "{rebuilt}"
        );
        assert_eq!(messages[1]["content"][0]["text"], "two parts");
        let gemini = ask(json!(turns), vec![])
            .encode(&on("gemini", false, &["tools"]))
            .unwrap();
        assert_eq!(gemini["contents"][3], json!({"role":"model","parts":[]}));
        // A signed part is the fallback's provider state, and stays on it.
        let mut signed = body.clone();
        signed["contents"][1]["parts"][1]["thoughtSignature"] = json!("sig");
        assert!(super::turns(Protocol::Gemini, &signed).is_none());
    }

    #[test]
    fn plain_tool_turns_move_to_another_protocol_and_provider_state_does_not() {
        let logical = json!([
            {"role":"system","content":"rules"},
            {"role":"user","content":"find it"},
            {"role":"assistant","content":null,"tool_calls":[{"id":"c1","type":"function",
                "function":{"name":"get","arguments":"{\"target\":\"k\"}"}}]},
            {"role":"tool","tool_call_id":"c1","content":"{\"ok\":true}"}]);
        let gemini = on("gemini", false, &["tools"]);
        let body = ask(logical.clone(), vec![]).encode(&gemini).unwrap();
        assert_eq!(body["contents"][1]["parts"][0]["functionCall"]["id"], "c1");
        assert_eq!(
            body["contents"][2]["parts"][0]["functionResponse"]["id"],
            "c1"
        );
        assert!(turns(Protocol::Gemini, &body).is_none());
        let chat: Value = json!({"messages":logical});
        assert!(turns(Protocol::Chat, &chat).is_some());
        let mut reasoning = chat.clone();
        reasoning["messages"][2]["reasoning_content"] = json!("thought");
        assert!(turns(Protocol::Chat, &reasoning).is_none());
        let text = json!({"systemInstruction":{"parts":[{"text":"rules"}]},
            "contents":[{"role":"user","parts":[{"text":"hi"}]},{"role":"model","parts":[{"text":"hello"}]}]});
        assert_eq!(
            turns(Protocol::Gemini, &text),
            Some(vec![
                json!({"role":"system","content":"rules"}),
                json!({"role":"user","content":"hi"}),
                json!({"role":"assistant","content":"hello"}),
            ])
        );
        let mut signed = text.clone();
        signed["contents"][1]["parts"][0]["thoughtSignature"] = json!("sig");
        assert!(turns(Protocol::Gemini, &signed).is_none());
    }
}
