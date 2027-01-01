use crate::{Result, runtime::main::Config};
use serde_json::{Value, json};

/// Marks a picture a tool gave as the profile asks (upstream vendor_policy.py `tool_image_detail` and
/// `tool_image_media_resolution`). A picture of the conversation is not marked.
pub(crate) fn tool_image(cfg: &Config, image: &mut Value) {
    if let Some(binding) = &cfg.profile_binding {
        hint(cfg.protocol, &binding.profile["wire_options"], image);
    }
}

fn hint(p: crate::model::wire::Protocol, options: &Value, image: &mut Value) {
    if p.is_gemini() {
        if let Some(level) = options["tool_image_media_resolution"].as_str() {
            image["mediaResolution"] =
                json!({"level":format!("MEDIA_RESOLUTION_{}", level.to_ascii_uppercase())});
        }
    } else if !p.is_messages() && !options["tool_image_detail"].is_null() {
        let part = if p.is_chat() {
            &mut image["image_url"]
        } else {
            image
        };
        part["detail"] = options["tool_image_detail"].clone();
    }
}

pub(crate) fn configure(cfg: &Config, body: &mut Value) -> Result<()> {
    let Some(binding) = &cfg.profile_binding else {
        return Ok(());
    };
    let profile = &binding.profile;
    let options = &profile["wire_options"];
    if cfg.protocol.is_gemini() {
        let generation = &mut body["generationConfig"];
        if profile["thinking_enabled"] == true && options["reasoning"] == "budget" {
            generation["thinkingConfig"] =
                json!({"thinkingBudget":options["thinking_budget_tokens"]});
        }
        if options["send_temperature"] == true {
            generation["temperature"] = profile["default_temperature"].clone();
        }
        return Ok(());
    }
    if !cfg.protocol.is_chat() {
        return Ok(());
    }
    let object = body.as_object_mut().ok_or("validation_error")?;
    if options["token_field"] == "max_completion_tokens"
        && let Some(limit) = object.remove("max_tokens")
    {
        object.insert("max_completion_tokens".into(), limit);
    }
    // A Chat model that searches takes no functions beside it (oracle openai_compatible.py).
    if cfg.native_web_search
        && options["native_web_search"] == true
        && !object.contains_key("tools")
    {
        object.insert("web_search_options".into(), json!({}));
    }
    if options["send_temperature"] == true {
        object.insert("temperature".into(), profile["default_temperature"].clone());
    }
    if options["send_tool_choice"] == false {
        object.remove("tool_choice");
    }
    let effort = profile["reasoning_effort"].as_str();
    if profile["thinking_enabled"] == true {
        match options["reasoning"].as_str() {
            Some("effort") => {
                if let Some(effort) = effort {
                    body["reasoning_effort"] = json!(effort);
                }
            }
            Some("thinking") => {
                body["thinking"] = json!({"type":"enabled"});
                if options["send_reasoning_effort"] == true {
                    if let Some(effort) = effort {
                        body["reasoning_effort"] = json!(effort);
                    }
                } else if !matches!(effort, None | Some("none" | "minimal" | "low")) {
                    return Err("unsupported_profile_feature".into());
                }
            }
            Some("enable_thinking") => {
                body["enable_thinking"] = json!(true);
                body["thinking_budget"] = options["thinking_budget_tokens"].clone();
            }
            Some("openrouter") => {
                body["reasoning"] = json!({"enabled":true,"exclude":false});
                if let Some(effort) = effort {
                    body["reasoning"]["effort"] = json!(effort);
                }
            }
            Some("builtin") if matches!(effort, None | Some("none" | "minimal" | "low")) => {}
            _ => return Err("unsupported_profile_feature".into()),
        }
    }
    if options["reasoning_split"] == true {
        body["reasoning_split"] = json!(true);
    }
    if !options["reasoning_format"].is_null() {
        body["reasoning_format"] = options["reasoning_format"].clone();
    } else if !options["include_reasoning"].is_null() {
        body["include_reasoning"] = options["include_reasoning"].clone();
    }
    Ok(())
}

pub(crate) fn replay(cfg: &Config, response: &Value) -> Value {
    let mut response = response.clone();
    if cfg.protocol.is_chat()
        && cfg
            .profile_binding
            .as_ref()
            .is_some_and(|binding| binding.profile["wire_options"]["replay_reasoning"] == false)
        && let Some(message) = response["choices"][0]["message"].as_object_mut()
    {
        message.remove("reasoning_content");
        message.remove("reasoning_details");
    }
    response
}

#[cfg(test)]
mod tests {
    use serde_json::{Value, json};

    #[test]
    fn tool_pictures_are_marked_as_the_profile_asks() {
        use crate::model::wire::Protocol;
        let marked = |p: Protocol, profile: Value| {
            let options = crate::model::profile_store::options(&profile).unwrap();
            let mut image = if p.is_chat() {
                json!({"type":"image_url","image_url":{"url":"data:image/png;base64,AAAA"}})
            } else if p.is_messages() {
                json!({"type":"image","source":{"type":"base64","media_type":"image/png","data":"AAAA"}})
            } else if p.is_gemini() {
                json!({"inlineData":{"mimeType":"image/png","data":"AAAA"}})
            } else {
                json!({"type":"input_image","image_url":"data:image/png;base64,AAAA"})
            };
            super::hint(p, &options, &mut image);
            image
        };
        let vendor = |name: &str| json!({"provider":name});
        for name in ["openai", "azure_openai"] {
            assert_eq!(
                marked(Protocol::Chat, vendor(name))["image_url"]["detail"],
                "original"
            );
        }
        for name in ["openai_compatible", "qwen", "zhipu", "openrouter"] {
            assert!(marked(Protocol::Chat, vendor(name))["image_url"]["detail"].is_null());
        }
        let asked = json!({"provider":"qwen","wire_options":{"tool_image_detail":"high"}});
        assert_eq!(marked(Protocol::Chat, asked)["image_url"]["detail"], "high");
        let quiet = json!({"provider":"openai","wire_options":{"tool_image_detail":null}});
        let part = marked(Protocol::OpenaiResponses, quiet);
        assert!(part.get("detail").is_none());
        assert_eq!(
            marked(Protocol::OpenaiResponses, vendor("openai"))["detail"],
            "original"
        );
        assert!(
            marked(Protocol::Gemini, vendor("gemini"))
                .get("mediaResolution")
                .is_none()
        );
        let sharp = json!({"provider":"gemini","wire_options":{"tool_image_media_resolution":"ultra_high"}});
        assert_eq!(
            marked(Protocol::Gemini, sharp)["mediaResolution"],
            json!({"level":"MEDIA_RESOLUTION_ULTRA_HIGH"})
        );
        let plain = marked(Protocol::AnthropicMessages, vendor("anthropic"));
        assert_eq!(plain.as_object().unwrap().len(), 2);
    }
}
