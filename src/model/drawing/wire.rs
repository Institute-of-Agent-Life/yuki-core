//! The two documented request shapes for pictures, and what each vendor's refusal means.
//!
//! A request is sent once. Whatever cannot be told apart from an accepted request stays unknown:
//! several vendors bill a finished picture even when nobody received it.
use super::vendors::{Defaults, References, defaults};
use crate::{
    Result,
    model::{
        attempt::{plain_refusal, truthy},
        profile_store::runtime::Credentials,
    },
};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::time::Duration;

pub(super) const UNKNOWN: &str = "draw_outcome_unknown";
/// One answer's pictures in base64. Past this the answer is cut, and a cut answer is unknown.
const MAX_ANSWER: usize = 64 * 1024 * 1024;

/// One profile that draws, frozen with the run that chose it. Its key stays in the credential
/// store under `credential`.
#[derive(Clone, Serialize, Deserialize)]
pub(crate) struct Connection {
    pub id: String,
    pub provider: String,
    pub base_url: String,
    pub model: String,
    pub edit_model: Option<String>,
    pub vendor: Option<String>,
    pub gemini: bool,
    pub aspect: Option<String>,
    pub format: Option<String>,
    pub timeout_seconds: f64,
    pub connect_timeout_seconds: f64,
    pub credential: String,
}

/// What the caller asked for, with its references already prepared as JPEG.
#[derive(Clone)]
pub(super) struct Ask {
    pub prompt: String,
    pub aspect: Option<String>,
    pub format: Option<String>,
    pub references: Vec<Vec<u8>>,
}

impl Connection {
    pub(super) fn defaults(&self) -> &'static Defaults {
        defaults(self.vendor.as_deref(), self.gemini)
    }
    pub(super) fn requested_model(&self, editing: bool) -> &str {
        let known = self.defaults();
        if editing {
            if let Some(model) = &self.edit_model {
                return model;
            }
            if !known.edit_model.is_empty() && self.model == known.model {
                return known.edit_model;
            }
        }
        &self.model
    }
    /// Names the wire contract an attempt was sent under.
    pub(super) fn revision(&self) -> Result<String> {
        Ok(format!(
            "image-v1:{:x}",
            Sha256::digest(serde_json::to_vec(self)?)
        ))
    }
    fn url(&self, editing: bool) -> String {
        let known = self.defaults();
        let path = if self.gemini {
            format!("models/{}:generateContent", self.requested_model(editing))
        } else if editing {
            known.edit_path.to_owned()
        } else {
            "images/generations".to_owned()
        };
        format!("{}/{path}", self.base_url)
    }
    /// The request body with each reference written by `show`: its bytes on the wire, its digest
    /// in the stored request.
    fn body(&self, ask: &Ask, show: impl Fn(&[u8]) -> String) -> Value {
        let known = self.defaults();
        let editing = !ask.references.is_empty();
        let model = self.requested_model(editing);
        let ratio = match ask.aspect.as_ref().or(self.aspect.as_ref()) {
            _ if editing && !known.edit_aspect => "",
            Some(aspect) => ["square", "portrait", "landscape"]
                .iter()
                .position(|name| name == aspect)
                .map_or("", |n| known.aspects[n]),
            None => known.default_aspect,
        };
        let mut fields = Map::new();
        if !ratio.is_empty() {
            fields.insert(known.aspect_field.into(), json!(ratio));
        }
        let own = if model == known.model {
            known.model_fields
        } else {
            &[]
        };
        for (name, value) in known.fields.iter().chain(own) {
            fields.insert((*name).into(), json!(value));
        }
        let format = ask
            .format
            .as_deref()
            .or(self.format.as_deref())
            .filter(|format| known.formats.contains(format));
        if self.gemini {
            let mut parts = vec![json!({"text":ask.prompt})];
            parts.extend(
                ask.references
                    .iter()
                    .map(|data| json!({"inlineData":{"mimeType":"image/jpeg","data":show(data)}})),
            );
            let mut config = json!({"responseModalities":["TEXT","IMAGE"]});
            if !fields.is_empty() {
                config["imageConfig"] = Value::Object(fields);
            }
            if let Some(format) = format {
                config["responseFormat"] =
                    json!({"image":{"mimeType":format!("IMAGE_{}", format.to_uppercase())}});
            }
            return json!({"contents":[{"role":"user","parts":parts}],"generationConfig":config});
        }
        let mut body = json!({"model":model,"prompt":ask.prompt});
        body.as_object_mut().expect("object").extend(fields);
        if let Some(format) = format {
            body["output_format"] = json!(format);
        }
        if editing && known.references != References::Multipart {
            let items = ask
                .references
                .iter()
                .map(|data| format!("data:image/jpeg;base64,{}", show(data)));
            let (name, items): (_, Vec<Value>) = match known.references {
                References::ImageUrls => (
                    "images",
                    items.map(|url| json!({"image_url":url})).collect(),
                ),
                References::Urls => ("images", items.map(|url| json!({"url":url})).collect()),
                References::Image => ("image", items.map(Value::from).collect()),
                References::Input | References::Multipart => (
                    "input_references",
                    items
                        .map(|url| json!({"type":"image_url","image_url":{"url":url}}))
                        .collect(),
                ),
            };
            body[name] = Value::Array(items);
        }
        body
    }
    /// The request as it is stored: where it goes, and digests in place of the references. It
    /// is never sent again, so its bytes need not be kept twice.
    pub(super) fn record(&self, ask: &Ask) -> Value {
        let digest = |data: &[u8]| format!("sha256:{:x}", Sha256::digest(data));
        let editing = !ask.references.is_empty();
        let mut body = self.body(ask, digest);
        if editing && !self.gemini && self.defaults().references == References::Multipart {
            body["image[]"] = json!(ask.references.iter().map(|d| digest(d)).collect::<Vec<_>>());
        }
        json!({"model":self.requested_model(editing),"url":self.url(editing),"body":body})
    }
    fn request(
        &self,
        client: &reqwest::Client,
        credentials: &Credentials,
        ask: &Ask,
    ) -> Result<reqwest::Request> {
        let editing = !ask.references.is_empty();
        let mut request = client
            .post(self.url(editing))
            .timeout(Duration::try_from_secs_f64(self.timeout_seconds)?);
        for (name, value) in &credentials.headers {
            request = request.header(name, value);
        }
        if let Some(key) = &credentials.key {
            request = if self.gemini {
                request.header("x-goog-api-key", key)
            } else {
                request.bearer_auth(key)
            };
        }
        let body = self.body(ask, |data| STANDARD.encode(data));
        request = if editing && !self.gemini && self.defaults().references == References::Multipart
        {
            let (boundary, form) = form(&body, &ask.references);
            request
                .header(
                    "Content-Type",
                    format!("multipart/form-data; boundary={boundary}"),
                )
                .body(form)
        } else {
            request
                .header("Content-Type", "application/json")
                .body(body.to_string())
        };
        Ok(request.build()?)
    }
}

/// `body`'s fields, then each reference as an `image[]` file. The boundary is derived from the
/// content, so no part can contain it by chance alone.
fn form(body: &Value, references: &[Vec<u8>]) -> (String, Vec<u8>) {
    let mut hash = Sha256::new();
    hash.update(body.to_string());
    for data in references {
        hash.update(data);
    }
    let boundary = format!("yuki-{:x}", hash.finalize());
    let mut out = Vec::new();
    for (name, value) in body.as_object().into_iter().flatten() {
        let value = value.as_str().unwrap_or_default();
        out.extend(
            format!(
                "--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n"
            )
            .into_bytes(),
        );
    }
    for (n, data) in references.iter().enumerate() {
        out.extend(
            format!("--{boundary}\r\nContent-Disposition: form-data; name=\"image[]\"; filename=\"{}.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n", n + 1)
                .into_bytes(),
        );
        out.extend_from_slice(data);
        out.extend_from_slice(b"\r\n");
    }
    out.extend(format!("--{boundary}--\r\n").into_bytes());
    (boundary, out)
}

pub(super) enum Exchange {
    /// No request byte reached the vendor.
    NotSent,
    /// The request may have arrived, and no whole answer came back.
    Unknown,
    Answer(u16, Vec<u8>),
}

/// Sends one physical request on its own connection: a kept-alive one the vendor closed would
/// make a request that never arrived look like one that may have been billed.
pub(super) async fn send(
    connection: &Connection,
    credentials: &Credentials,
    ask: &Ask,
) -> Exchange {
    let prepared: Result<_> = (|| {
        let connect = connection
            .connect_timeout_seconds
            .min(connection.timeout_seconds);
        let client = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .pool_max_idle_per_host(0)
            .connect_timeout(Duration::try_from_secs_f64(connect)?)
            .build()?;
        let request = connection.request(&client, credentials, ask)?;
        Ok((client, request))
    })();
    let Ok((client, request)) = prepared else {
        return Exchange::NotSent;
    };
    let mut response = match client.execute(request).await {
        Ok(response) => response,
        Err(error) if error.is_connect() || error.is_builder() => return Exchange::NotSent,
        Err(_) => return Exchange::Unknown,
    };
    let status = response.status().as_u16();
    let mut bytes = Vec::new();
    loop {
        match response.chunk().await {
            Ok(Some(part)) if bytes.len() + part.len() <= MAX_ANSWER => bytes.extend(part),
            Ok(None) => return Exchange::Answer(status, bytes),
            _ => return Exchange::Unknown,
        }
    }
}

/// How a drawing ended without a picture, in words Yuki can pass on.
#[derive(Clone, Debug, PartialEq)]
pub(super) struct Failure {
    pub code: &'static str,
    pub message: String,
}
impl Failure {
    pub(super) fn new(code: &'static str) -> Self {
        let message = match code {
            "content_refused" => {
                "画图服务按它的内容规则拒绝了，没有出图；换个说法或换个内容，不要原样再试"
            }
            "quota_exhausted" => "画图供应商的额度或余额用完了，没有出图；需要部署者充值或换 key",
            "rate_limited" => {
                "画图供应商限流，没有出图；过一会儿再画。一直这样可能是这个 key 的免费额度不含画图，请部署者检查"
            }
            "provider_overloaded" => "画图供应商暂时过载，没有出图；过一会儿再画",
            "provider_unreachable" => "连不上画图供应商，请求没有发出去，没有出图",
            "model_unavailable" => {
                "这个供应商没有所配的画图模型，或这个 key 用不了它，没有出图；需要部署者检查 image_generation 的模型和地址"
            }
            "model_not_activated" => "画图模型还没有开通，没有出图；需要部署者到供应商控制台开通",
            "organization_unverified" => {
                "供应商要求先完成组织验证才能用这个画图模型，没有出图；需要部署者到供应商后台验证"
            }
            "key_rejected" => {
                "画图供应商不接受这个 key，或它没有画图权限，没有出图；需要部署者检查"
            }
            "request_refused" => "画图供应商不接受这次请求，没有出图",
            "provider_failed" => "画图供应商报错，没有拿到图",
            "no_image" => "画图供应商回复了，但里面没有图片",
            "invalid_image" => "画图供应商返回的内容不是能打开的图片，没有存下",
            _ => {
                "请求已经发出，但没有收到结果：可能没画，也可能已经画好并计费。程序不会重画；要不要再画一次，先告诉对方再决定"
            }
        };
        Self {
            code,
            message: message.into(),
        }
    }
    /// Certain that nothing was drawn, and another connection could still draw it.
    pub(super) fn not_drawn(&self) -> bool {
        matches!(
            self.code,
            "quota_exhausted"
                | "rate_limited"
                | "provider_overloaded"
                | "provider_unreachable"
                | "model_unavailable"
                | "model_not_activated"
                | "organization_unverified"
                | "key_rejected"
        )
    }
}

/// Numeric codes are local to the provider that defined them.
fn numeric(provider: &str, code: &str) -> Option<&'static str> {
    Some(match (provider, code) {
        ("zhipu", "1113") | ("minimax", "1008" | "2053" | "2067") => "quota_exhausted",
        ("zhipu", "1211") | ("minimax", "2022") | ("siliconflow", "20012") => "model_unavailable",
        ("zhipu", "1220") | ("minimax", "2068") => "model_not_activated",
        ("zhipu", "1301") | ("minimax", "1026" | "1027") => "content_refused",
        _ => return None,
    })
}
const CODES: [(&str, &[&str]); 4] = [
    (
        "content_refused",
        &[
            "moderation_blocked",
            "content_policy_violation",
            "contentFilter",
            "refusal",
            "DataInspectionFailed",
            "data_inspection_failed",
            "InputTextSensitiveContentDetected",
            "InputImageSensitiveContentDetected",
            "OutputImageSensitiveContentDetected",
        ],
    ),
    (
        "quota_exhausted",
        &[
            "insufficient_quota",
            "credit_balance_exhausted",
            "organization_spend_limit_exceeded",
            "project_spend_limit_exceeded",
            "api_key_spend_limit_exceeded",
            "openrouter_key_limit",
            "Arrearage",
            "AllocationQuota",
            "Throttling.AllocationQuota",
            "AccountOverdueError",
            "QuotaExceeded",
        ],
    ),
    (
        "model_not_activated",
        &["AccessDenied.Unpurchased", "ModelNotOpen"],
    ),
    (
        "model_unavailable",
        &[
            "model_not_found",
            "ModelNotFound",
            "DeploymentNotFound",
            "InvalidEndpointOrModel",
        ],
    ),
];

/// A gateway gave up waiting: the vendor behind it may have finished and billed.
pub(super) fn gave_up(status: u16) -> bool {
    matches!(status, 408 | 504 | 524)
}
fn refused(status: u16, error: &Value, provider: &str) -> Failure {
    if gave_up(status) {
        return Failure::new(UNKNOWN);
    }
    let text = |value: &Value| match value {
        Value::String(text) => Some(text.clone()),
        Value::Number(n) if n.is_i64() || n.is_u64() => Some(n.to_string()),
        _ => None,
    };
    let metadata = &error["metadata"];
    let mut codes: Vec<String> = [
        &error["code"],
        &error["type"],
        &error["status"],
        &metadata["error_type"],
        &metadata["limit_source"],
    ]
    .into_iter()
    .filter_map(text)
    .collect();
    if matches!(provider, "doubao" | "qwen") {
        let families: Vec<String> = codes
            .iter()
            .filter_map(|code| code.split_once('.').map(|(family, _)| family.to_owned()))
            .collect();
        codes.extend(families);
    }
    if let Some(code) = text(&error["code"]).and_then(|code| numeric(provider, &code)) {
        return Failure::new(code);
    }
    for (name, known) in CODES {
        if codes.iter().any(|code| known.contains(&code.as_str())) {
            return Failure::new(name);
        }
    }
    // The vendor's own words stay out: they are its text, and a result is kept and shown.
    Failure::new(match status {
        401 | 403 => "key_rejected",
        402 => "quota_exhausted",
        404 => "model_unavailable",
        429 => "rate_limited",
        503 | 529 => "provider_overloaded",
        500.. => "provider_failed",
        _ => "request_refused",
    })
}

/// One drawn picture: its bytes, or the short-lived address to fetch them from.
#[derive(Clone, Debug, PartialEq)]
pub(super) enum Picture {
    Bytes(Vec<u8>),
    Url(String),
}

/// What one whole answer means.
pub(super) struct Reply {
    pub outcome: std::result::Result<(Vec<Picture>, usize), Failure>,
    /// What is stored of the answer: its status, our name for a failure, how many pictures and the numbers of its
    /// usage. The vendor's words may repeat the request or a key, and are not kept.
    pub receipt: String,
    /// Counts and the vendor's own cost, in the shape every model request records. A count or
    /// cost the vendor did not give is null, never zero.
    pub usage: String,
}

fn decoded(encoded: &str) -> Picture {
    // Ark may write a data URL here instead of plain base64.
    let plain = encoded.rsplit(',').next().unwrap_or_default();
    Picture::Bytes(STANDARD.decode(plain).unwrap_or_default())
}
fn gemini_pictures(answer: &Value) -> std::result::Result<(Vec<Picture>, usize), Failure> {
    let candidates = answer["candidates"]
        .as_array()
        .map_or(&[][..], Vec::as_slice);
    let pictures: Vec<Picture> = candidates
        .iter()
        .flat_map(|c| c["content"]["parts"].as_array().into_iter().flatten())
        .filter(|part| !truthy(&part["thought"]))
        .filter_map(|part| part["inlineData"]["data"].as_str())
        .map(decoded)
        .collect();
    let stopped = candidates.iter().any(|candidate| {
        matches!(
            candidate["finishReason"].as_str(),
            Some(
                "SAFETY"
                    | "BLOCKLIST"
                    | "PROHIBITED_CONTENT"
                    | "RECITATION"
                    | "IMAGE_SAFETY"
                    | "IMAGE_PROHIBITED_CONTENT"
                    | "IMAGE_RECITATION"
            )
        )
    });
    if pictures.is_empty() && (stopped || truthy(&answer["promptFeedback"]["blockReason"])) {
        return Err(Failure::new("content_refused"));
    }
    if pictures.is_empty() && truthy(&answer["error"]) {
        return Err(refused(200, &answer["error"], "gemini"));
    }
    Ok((pictures, 0))
}
fn image_pictures(
    answer: &Value,
    provider: &str,
) -> std::result::Result<(Vec<Picture>, usize), Failure> {
    let items = [&answer["data"], &answer["images"]]
        .into_iter()
        .find(|items| truthy(items))
        .and_then(Value::as_array)
        .map_or(&[][..], Vec::as_slice);
    let pictures: Vec<Picture> = items
        .iter()
        .filter_map(|item| {
            let text = |key: &str| item[key].as_str().filter(|text| !text.is_empty());
            text("b64_json")
                .map(decoded)
                .or_else(|| text("url").map(|url| Picture::Url(url.into())))
        })
        .collect();
    // A vendor may answer 200 and put the refusal where the picture would be.
    let errors: Vec<&Value> = items
        .iter()
        .chain([answer])
        .map(|item| &item["error"])
        .filter(|error| truthy(error))
        .collect();
    match errors.first() {
        Some(error) if pictures.is_empty() => Err(refused(200, error, provider)),
        _ => Ok((pictures, errors.len())),
    }
}

/// Whether Gemini answered in words alone.
fn spoke(answer: &Value) -> bool {
    answer["candidates"]
        .as_array()
        .into_iter()
        .flatten()
        .flat_map(|candidate| {
            candidate["content"]["parts"]
                .as_array()
                .into_iter()
                .flatten()
        })
        .all(|part| part["text"].is_string())
}
/// The numbers of a vendor's usage as it counts them, without a word beside them.
fn counted(usage: &Value) -> Value {
    match usage {
        Value::Object(fields) => fields
            .iter()
            .map(|(key, value)| (key.clone(), counted(value)))
            .filter(|(_, value)| !value.is_null())
            .collect::<serde_json::Map<_, _>>()
            .into(),
        Value::Array(items) => items.iter().map(counted).collect(),
        Value::Number(_) => usage.clone(),
        _ => Value::Null,
    }
}
fn usage(raw: &Value) -> Value {
    let count = |names: [&str; 3]| {
        names
            .iter()
            .find_map(|name| raw[*name].as_i64().filter(|n| *n >= 0))
    };
    let cost = raw["cost"]
        .as_f64()
        .map(|dollars| dollars * 1_000_000.0)
        .filter(|micros| (0.0..9e15).contains(micros))
        .map(|micros| micros.round() as i64);
    json!({
        "input":count(["input_tokens","prompt_tokens","promptTokenCount"]),
        "output":count(["output_tokens","completion_tokens","candidatesTokenCount"]),
        "total":count(["total_tokens","totalTokenCount","totalTokenCount"]),
        "billed_microusd":cost
    })
}

/// Reads one answer once, into one of four: pictures; a refusal, which only a plain one is; `no_image`, a whole
/// answer that certainly holds nothing; or unknown, for everything that cannot be read or contradicts itself. A
/// picture that is there is delivered whatever else the answer says, as upstream does: it is paid for.
fn judge(
    answer: Option<&Value>,
    status: u16,
    gemini: bool,
    provider: &str,
) -> std::result::Result<(Vec<Picture>, usize), Failure> {
    let unknown = || Failure::new(UNKNOWN);
    let answer = answer.ok_or_else(unknown)?;
    let plain = plain_refusal(answer);
    if status == 200 {
        let found = if gemini {
            gemini_pictures(answer)
        } else {
            image_pictures(answer, provider)
        };
        return match found {
            Ok((pictures, missing)) if !pictures.is_empty() => Ok((pictures, missing)),
            Ok(_) if plain || gemini && spoke(answer) => Err(Failure::new("no_image")),
            Err(failure) if plain || failure.code == "content_refused" => Err(failure),
            _ => Err(unknown()),
        };
    }
    if status < 300 || !plain {
        return Err(unknown());
    }
    if answer["error"].is_object() {
        return Err(refused(status, &answer["error"], provider));
    }
    // xAI and SiliconFlow answer without a nested object.
    Err(refused(status, answer, provider))
}

pub(super) fn read(connection: &Connection, status: u16, bytes: &[u8]) -> Reply {
    let provider = connection.provider.to_lowercase();
    let whole: Option<Value> = serde_json::from_slice(bytes).ok().filter(Value::is_object);
    let outcome = judge(whole.as_ref(), status, connection.gemini, &provider);
    let (reported, other) = if connection.gemini {
        ("usageMetadata", "usage")
    } else {
        ("usage", "usageMetadata")
    };
    let whole = whole.unwrap_or(Value::Null);
    // A gateway may count in the other protocol's words. That is work done too (`attempt::accepted`).
    let [mut given, beside] = [reported, other].map(|name| whole[name].clone());
    let (pictures, code) = match &outcome {
        Ok((pictures, _)) => (pictures.len(), None),
        Err(failure) => (0, Some(failure.code)),
    };
    let mut receipt = json!({"status":status,"code":code,"pictures":pictures});
    receipt[reported] = counted(&given);
    if truthy(&beside) {
        receipt[other] = counted(&beside);
        if !truthy(&given) {
            given = beside;
        }
    }
    Reply {
        outcome,
        receipt: receipt.to_string(),
        usage: usage(&given).to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn connection(vendor: Option<&str>, model: &str) -> Connection {
        Connection {
            id: "draw".into(),
            provider: vendor.unwrap_or("fixture").into(),
            base_url: "http://127.0.0.1:1/v1".into(),
            model: model.into(),
            edit_model: None,
            gemini: vendor == Some("gemini"),
            vendor: vendor.map(str::to_owned),
            aspect: None,
            format: None,
            timeout_seconds: 5.0,
            connect_timeout_seconds: 5.0,
            credential: String::new(),
        }
    }
    fn ask(aspect: Option<&str>, format: Option<&str>, references: usize) -> Ask {
        Ask {
            prompt: "a tree".into(),
            aspect: aspect.map(str::to_owned),
            format: format.map(str::to_owned),
            references: vec![b"jpeg".to_vec(); references],
        }
    }
    fn body(connection: &Connection, ask: &Ask) -> Value {
        connection.body(ask, |data| STANDARD.encode(data))
    }

    #[test]
    fn a_count_in_the_other_protocols_words_is_kept_with_a_refusal() {
        for usage in ["usage", "usageMetadata"] {
            let mut body = json!({"error":{"code":"rate_limit_exceeded","message":"slow down"}});
            body[usage] = json!({"totalTokenCount":9});
            let reply = read(&connection(None, "m"), 429, body.to_string().as_bytes());
            assert!(
                crate::model::attempt::accepted(&reply.receipt, "null"),
                "{usage}"
            );
            let counts: Value = serde_json::from_str(&reply.usage).unwrap();
            assert_eq!(counts["total"], 9, "{usage}");
        }
    }

    #[test]
    fn each_vendor_gets_only_its_documented_fields() {
        let url = "data:image/jpeg;base64,anBlZw==";
        assert_eq!(
            body(
                &connection(Some("openai"), "gpt-image-2.6-flare"),
                &ask(Some("portrait"), Some("webp"), 1)
            ),
            json!({"model":"gpt-image-2.6-flare","prompt":"a tree","size":"1024x1536","background":"opaque",
                "output_format":"webp","images":[{"image_url":url}]})
        );
        // Qwen has no format field, and its edits go where its drawings go.
        let qwen = connection(Some("qwen"), "qwen-image-3.0-pro");
        assert_eq!(
            body(&qwen, &ask(None, Some("png"), 1)),
            json!({"model":"qwen-image-3.0-pro","prompt":"a tree","response_format":"b64_json","image":[url]})
        );
        assert!(qwen.url(true).ends_with("/v1/images/generations"));
        // The editing model replaces the drawing one and takes no aspect.
        let silicon = connection(Some("siliconflow"), "Qwen/Qwen-Image");
        assert_eq!(
            body(&silicon, &ask(None, None, 0))["image_size"],
            "1328x1328"
        );
        assert_eq!(
            body(&silicon, &ask(Some("square"), None, 1)),
            json!({"model":"Qwen/Qwen-Image-Edit-2509","prompt":"a tree","images":[{"url":url}]})
        );
        assert_eq!(
            body(&connection(None, "own"), &ask(None, Some("png"), 0)),
            json!({"model":"own","prompt":"a tree"})
        );
        assert_eq!(
            body(
                &connection(Some("gemini"), "gemini-nano-banana-3"),
                &ask(Some("landscape"), Some("jpeg"), 1)
            ),
            json!({"contents":[{"role":"user","parts":[{"text":"a tree"},
                {"inlineData":{"mimeType":"image/jpeg","data":"anBlZw=="}}]}],
                "generationConfig":{"responseModalities":["TEXT","IMAGE"],
                    "imageConfig":{"aspectRatio":"3:2","background":"OPAQUE"},
                    "responseFormat":{"image":{"mimeType":"IMAGE_JPEG"}}}})
        );
    }

    #[test]
    fn a_stored_request_keeps_no_picture() {
        let stored = connection(Some("openai"), "m")
            .record(&ask(None, None, 1))
            .to_string();
        assert!(stored.contains("sha256:") && !stored.contains("anBlZw"));
        let azure = connection(Some("azure_openai"), "deployment");
        assert!(
            azure.record(&ask(None, None, 2))["body"]["image[]"][1]
                .as_str()
                .unwrap()
                .starts_with("sha256:")
        );
        let (boundary, form) = form(&body(&azure, &ask(None, None, 2)), &[b"a".to_vec()]);
        let form = String::from_utf8(form).unwrap();
        assert!(form.contains("name=\"image[]\"; filename=\"1.jpg\""));
        assert!(form.ends_with(&format!("--{boundary}--\r\n")));
    }

    #[test]
    fn refusals_follow_the_vendor_and_a_timeout_never_does() {
        let code = |vendor: &str, status, error: Value| {
            read(
                &connection(Some(vendor), "m"),
                status,
                json!({"error":error}).to_string().as_bytes(),
            )
            .outcome
            .unwrap_err()
            .code
        };
        assert_eq!(code("openai", 429, json!({})), "rate_limited");
        assert_eq!(
            code("openai", 429, json!({"code":"insufficient_quota"})),
            "quota_exhausted"
        );
        assert_eq!(
            code("openai", 504, json!({"code":"insufficient_quota"})),
            UNKNOWN
        );
        assert_eq!(
            code("zhipu", 400, json!({"code":"1113"})),
            "quota_exhausted"
        );
        assert_eq!(
            code("openai", 400, json!({"code":"1113"})),
            "request_refused"
        );
        assert_eq!(
            code("doubao", 400, json!({"code":"ModelNotOpen.X"})),
            "model_not_activated"
        );
        assert_eq!(code("openai", 502, json!({})), "provider_failed");
        assert_eq!(
            code("minimax", 200, json!({"code":1026})),
            "content_refused"
        );
        // SiliconFlow and xAI answer without a nested object.
        let flat = read(
            &connection(Some("siliconflow"), "m"),
            400,
            br#"{"code":20012,"message":"Model does not exist"}"#,
        );
        assert_eq!(flat.outcome.unwrap_err().code, "model_unavailable");
    }

    #[test]
    fn an_error_that_proves_nothing_is_unknown() {
        let openai = connection(Some("openai"), "m");
        let gemini = connection(Some("gemini"), "m");
        let part = |data: &str| json!({"candidates":[{"content":{"parts":[{"inlineData":{"data":data}}]}}]});
        for (connection, status, answer) in [
            (&openai, 503, r#"{"data":[{"b64_json":"YQ=="}]}"#.to_owned()),
            (
                &openai,
                429,
                r#"{"error":{"code":"slow"},"images":[{"url":"http://127.0.0.1/a.png"}]}"#.into(),
            ),
            (&gemini, 503, part(&"a".repeat(300)).to_string()),
            // However small it is, and wherever it stands.
            (&gemini, 503, part("YQ==").to_string()),
            (
                &gemini,
                429,
                json!({"error":{"status":"RESOURCE_EXHAUSTED","partial":part("YQ==")}}).to_string(),
            ),
            (
                &openai,
                429,
                r#"{"error":{"code":"insufficient_quota","data":[{"b64_json":"YQ=="}]}}"#.into(),
            ),
            (
                &openai,
                503,
                r#"{"error":{"images":[{"url":"http://127.0.0.1/a.png"}]}}"#.into(),
            ),
            // The same for an answer that calls itself a success.
            (
                &openai,
                200,
                r#"{"status":"succeeded","error":{"code":"insufficient_quota"}}"#.into(),
            ),
            (&openai, 200, r#"{"status":"succeeded","data":[]}"#.into()),
            (
                &openai,
                200,
                r#"{"error":{"code":"insufficient_quota","data":[{"b64_json":"YQ=="}]}}"#.into(),
            ),
            (&openai, 200, "<html>ok</html>".into()),
            (&openai, 200, "[]".into()),
            (&openai, 529, r#"{"status":"succeeded"}"#.into()),
            (&openai, 503, "<html>busy</html>".into()),
            (&openai, 429, String::new()),
            (&openai, 202, "{}".into()),
            // Whatever shape it shows its picture in, or the job it took on.
            (
                &openai,
                429,
                r#"{"success":true,"images":["https://example.com/a.png"],"error":{"code":"insufficient_quota"}}"#.into(),
            ),
            (
                &openai,
                429,
                r#"{"image_url":"https://example.com/a.png","error":{"code":"insufficient_quota"}}"#.into(),
            ),
            (&openai, 503, r#"{"id":"job-1","status":"processing"}"#.into()),
        ] {
            let failure = read(connection, status, answer.as_bytes())
                .outcome
                .unwrap_err();
            assert_eq!(failure.code, UNKNOWN, "{status} {answer}");
            assert!(!failure.not_drawn());
        }
        // An error may name a page about itself.
        let named = read(
            &openai,
            429,
            br#"{"error":{"code":"slow","url":"https://example.com/limits"},"data":[]}"#,
        );
        assert_eq!(named.outcome.unwrap_err().code, "rate_limited");
        // Google's quota errors link to their documentation from inside a list.
        let help = br#"{"error":{"code":429,"details":[{"links":[{"url":"https://ai.google.dev/quota"}]}]}}"#;
        let failure = read(&gemini, 429, help).outcome.unwrap_err();
        assert_eq!((failure.code, failure.not_drawn()), ("rate_limited", true));
        // A whole answer with neither a picture nor an error holds nothing, for certain.
        let empty = read(&openai, 200, br#"{"data":[]}"#).outcome.unwrap_err();
        assert_eq!((empty.code, empty.not_drawn()), ("no_image", false));
    }

    #[test]
    fn a_failure_repeats_neither_the_vendors_words_nor_a_signed_address() {
        let openai = connection(Some("openai"), "m");
        let answer = br#"{"error":{"code":"x","message":"private words"},"next":"https://a.test/b?sig=secret"}"#;
        let reply = read(&openai, 500, answer);
        assert!(!reply.outcome.unwrap_err().message.contains("private words"));
        assert!(!reply.receipt.contains("secret") && !reply.receipt.contains("private words"));
        let drawn = br#"{"data":[{"b64_json":"YQ==","revised_prompt":"private words"}],"usage":{"cost":0.5,"note":"private words"}}"#;
        let reply = read(&openai, 200, drawn);
        assert_eq!(
            serde_json::from_str::<Value>(&reply.receipt).unwrap(),
            json!({"status":200,"code":null,"pictures":1,"usage":{"cost":0.5}})
        );
    }

    #[test]
    fn a_missing_price_is_null_and_a_given_one_is_kept() {
        let read = |usage: Value| {
            let answer = json!({"data":[{"b64_json":"YQ=="}],"usage":usage});
            let reply = read(
                &connection(Some("openai"), "m"),
                200,
                answer.to_string().as_bytes(),
            );
            assert!(!reply.receipt.contains("YQ=="));
            assert_eq!(
                reply.outcome.unwrap(),
                (vec![Picture::Bytes(b"a".to_vec())], 0)
            );
            serde_json::from_str::<Value>(&reply.usage).unwrap()
        };
        assert_eq!(
            read(json!({"total_tokens":3})),
            json!({"input":null,"output":null,"total":3,"billed_microusd":null})
        );
        assert_eq!(read(json!({"cost":0.04}))["billed_microusd"], 40000);
        assert_eq!(read(json!({"cost":0}))["billed_microusd"], 0);
    }

    #[test]
    fn a_partial_answer_keeps_its_picture_and_counts_the_missing_one() {
        let reply = read(
            &connection(Some("doubao"), "m"),
            200,
            br#"{"data":[{"url":"http://127.0.0.1/a.png"},{"error":{"code":"x"}}]}"#,
        );
        assert_eq!(
            reply.outcome.unwrap(),
            (vec![Picture::Url("http://127.0.0.1/a.png".into())], 1)
        );
        assert!(!reply.receipt.contains("127.0.0.1"));
    }
}
