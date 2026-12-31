//! What each vendor's documented picture API takes, beside its chat address (upstream
//! provider_presets.ImageDefaults). Only documented fields are sent.

/// How reference pictures are written: the name of the field and the shape of one item.
#[derive(Clone, Copy, PartialEq)]
pub(crate) enum References {
    /// `images: [{image_url: data}]`
    ImageUrls,
    /// `images: [{url: data}]`
    Urls,
    /// `image: [data]`
    Image,
    /// `input_references: [{type: image_url, image_url: {url: data}}]`
    Input,
    /// Form files named `image[]`.
    Multipart,
}

pub(crate) struct Defaults {
    /// Drawn with when no route names one; empty: the operator names it.
    pub model: &'static str,
    /// Replaces `model` when reference pictures are given.
    pub edit_model: &'static str,
    pub gemini: bool,
    pub edit_path: &'static str,
    pub references: References,
    /// 0: this vendor only draws from text.
    pub max_references: usize,
    pub aspect_field: &'static str,
    /// Square, portrait and landscape.
    pub aspects: [&'static str; 3],
    /// Sent when no aspect was asked for; the vendor requires one.
    pub default_aspect: &'static str,
    /// Whether the editing model takes the aspect field.
    pub edit_aspect: bool,
    /// Empty: the vendor has no field for the picture format.
    pub formats: &'static [&'static str],
    pub fields: &'static [(&'static str, &'static str)],
    /// Sent only with `model` itself.
    pub model_fields: &'static [(&'static str, &'static str)],
}

const RATIOS: [&str; 3] = ["1:1", "2:3", "3:2"];
const BASE64: (&str, &str) = ("response_format", "b64_json");
const GENERATIONS: &str = "images/generations";

/// What every host of the images protocol takes.
const PLAIN: Defaults = Defaults {
    model: "",
    edit_model: "",
    gemini: false,
    edit_path: "images/edits",
    references: References::ImageUrls,
    max_references: 16,
    aspect_field: "size",
    aspects: ["1024x1024", "1024x1536", "1536x1024"],
    default_aspect: "",
    edit_aspect: true,
    formats: &[],
    fields: &[],
    model_fields: &[],
};
const CUSTOM_GEMINI: Defaults = Defaults {
    gemini: true,
    max_references: 14,
    aspect_field: "aspectRatio",
    aspects: RATIOS,
    ..PLAIN
};

pub(crate) struct Vendor {
    pub name: &'static str,
    pub address: &'static str,
    /// Another address of the same host where its embedding key is configured.
    pub embedding: &'static str,
    pub drawing: Defaults,
}

static VENDORS: [Vendor; 10] = [
    Vendor {
        name: "openai",
        address: "https://api.openai.com/v1",
        embedding: "https://api.openai.com/v1",
        drawing: Defaults {
            model: "gpt-image-2.6-flare",
            formats: &["png", "jpeg", "webp"],
            fields: &[("background", "opaque")],
            ..PLAIN
        },
    },
    Vendor {
        name: "qwen",
        address: "https://dashscope.aliyuncs.com/compatible-mode/v1",
        embedding: "https://dashscope.aliyuncs.com/api/v1",
        drawing: Defaults {
            model: "qwen-image-3.0-pro",
            edit_path: GENERATIONS,
            references: References::Image,
            max_references: 3,
            fields: &[BASE64],
            ..PLAIN
        },
    },
    Vendor {
        name: "zhipu",
        address: "https://open.bigmodel.cn/api/paas/v4",
        embedding: "https://open.bigmodel.cn/api/paas/v4",
        drawing: Defaults {
            model: "glm-image",
            max_references: 0,
            aspects: ["1280x1280", "1056x1568", "1568x1056"],
            ..PLAIN
        },
    },
    Vendor {
        name: "doubao",
        address: "https://ark.cn-beijing.volces.com/api/v3",
        embedding: "",
        drawing: Defaults {
            model: "doubao-seedream-5-5-261028",
            edit_path: GENERATIONS,
            references: References::Image,
            max_references: 10,
            aspects: ["2048x2048", "1664x2496", "2496x1664"],
            formats: &["png", "jpeg"],
            fields: &[BASE64],
            model_fields: &[("background", "opaque")],
            ..PLAIN
        },
    },
    Vendor {
        name: "minimax",
        address: "https://api.minimax.io/v1",
        embedding: "",
        drawing: Defaults {
            model: "MiniMax-H3-Image",
            aspect_field: "aspect_ratio",
            aspects: RATIOS,
            formats: &["png", "jpeg", "webp"],
            // The vendor draws in 4K unless told otherwise, at twice the price.
            fields: &[BASE64, ("area", "2K")],
            ..PLAIN
        },
    },
    Vendor {
        name: "openrouter",
        address: "https://openrouter.ai/api/v1",
        embedding: "https://openrouter.ai/api/v1",
        drawing: Defaults {
            model: "openai/gpt-image-2.6-flare",
            edit_path: GENERATIONS,
            references: References::Input,
            aspect_field: "aspect_ratio",
            aspects: RATIOS,
            formats: &["png", "jpeg", "webp"],
            fields: &[("background", "opaque")],
            ..PLAIN
        },
    },
    Vendor {
        name: "siliconflow",
        address: "https://api.siliconflow.cn/v1",
        embedding: "https://api.siliconflow.cn/v1",
        drawing: Defaults {
            model: "Qwen/Qwen-Image",
            edit_model: "Qwen/Qwen-Image-Edit-2509",
            edit_path: GENERATIONS,
            references: References::Urls,
            max_references: 3,
            aspect_field: "image_size",
            aspects: ["1328x1328", "1056x1584", "1584x1056"],
            default_aspect: "1328x1328",
            edit_aspect: false,
            ..PLAIN
        },
    },
    Vendor {
        name: "xai",
        address: "https://api.x.ai/v1",
        embedding: "",
        drawing: Defaults {
            model: "grok-imagine-image-2.0",
            references: References::Urls,
            max_references: 5,
            aspect_field: "aspect_ratio",
            aspects: RATIOS,
            fields: &[BASE64],
            ..PLAIN
        },
    },
    Vendor {
        name: "azure_openai",
        address: "",
        embedding: "",
        drawing: Defaults {
            references: References::Multipart,
            formats: &["png", "jpeg"],
            ..PLAIN
        },
    },
    Vendor {
        name: "gemini",
        address: "https://generativelanguage.googleapis.com/v1beta",
        embedding: "https://generativelanguage.googleapis.com/v1beta/openai",
        drawing: Defaults {
            model: "gemini-nano-banana-3",
            formats: &["png", "jpeg"],
            model_fields: &[("background", "OPAQUE")],
            ..CUSTOM_GEMINI
        },
    },
];
static ANY_IMAGES: Defaults = PLAIN;
static ANY_GEMINI: Defaults = CUSTOM_GEMINI;

fn qwen_workspace(address: &str) -> bool {
    reqwest::Url::parse(address).is_ok_and(|url| {
        url.host_str()
            .is_some_and(|host| host.ends_with(".maas.aliyuncs.com"))
            && url.path().trim_end_matches('/') == "/compatible-mode/v1"
    })
}
fn named(name: &str) -> Option<&'static Vendor> {
    VENDORS.iter().find(|vendor| vendor.name == name)
}

/// The address decides before the name: setup stores every vendor as a custom one.
fn vendor(address: &str, provider: &str) -> Option<&'static Vendor> {
    if qwen_workspace(address) {
        return named("qwen");
    }
    VENDORS
        .iter()
        .find(|vendor| !address.is_empty() && vendor.address == address)
        .or_else(|| named(&provider.to_lowercase()))
}

/// The vendor's own fields for a profile, when its address and protocol are the ones they were
/// documented for.
pub(crate) fn documented(address: &str, provider: &str, gemini: bool) -> Option<&'static Vendor> {
    if gemini && !address.ends_with("/v1beta") {
        return None; // Vertex and v1 lack the fields and the model of Gemini's v1beta.
    }
    vendor(address, provider).filter(|vendor| vendor.drawing.gemini == gemini)
}

/// A non-chat key also draws, only at its own vendor's address: the vendor and that address.
pub(crate) fn auxiliary(kind: &str, address: &str) -> Option<(&'static Vendor, String)> {
    if address.is_empty() {
        return None;
    }
    if qwen_workspace(address) {
        return Some((named("qwen")?, address.to_owned()));
    }
    VENDORS
        .iter()
        .find(|vendor| {
            !vendor.drawing.model.is_empty()
                && (address == vendor.address
                    // Qwen's and Gemini's embedding paths share the host of their chat address.
                    || kind == "embedding" && address == vendor.embedding)
        })
        .map(|vendor| (vendor, vendor.address.to_owned()))
}

/// The fields a stored connection is sent with: its vendor's, or what every host takes.
pub(crate) fn defaults(vendor: Option<&str>, gemini: bool) -> &'static Defaults {
    match vendor.and_then(named) {
        Some(vendor) => &vendor.drawing,
        None if gemini => &ANY_GEMINI,
        None => &ANY_IMAGES,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_address_names_its_vendor_before_the_provider_does() {
        let found = |address, provider, gemini| {
            documented(address, provider, gemini).map(|vendor| vendor.name)
        };
        assert_eq!(
            found("https://api.x.ai/v1", "openai_compatible", false),
            Some("xai")
        );
        assert_eq!(
            found(
                "https://ws1.maas.aliyuncs.com/compatible-mode/v1",
                "x",
                false
            ),
            Some("qwen")
        );
        assert_eq!(
            found("https://proxy.example/v1", "OpenAI", false),
            Some("openai")
        );
        assert_eq!(found("https://proxy.example/v1", "fixture", false), None);
        assert_eq!(
            found("https://proxy.example/v1beta", "gemini", true),
            Some("gemini")
        );
        assert_eq!(found("https://proxy.example/v1", "gemini", true), None);
        assert_eq!(found("https://api.openai.com/v1", "openai", true), None);
    }

    #[test]
    fn an_embedding_key_draws_only_at_its_own_vendor() {
        let found = |kind, address| auxiliary(kind, address).map(|(vendor, at)| (vendor.name, at));
        assert_eq!(
            found("embedding", "https://dashscope.aliyuncs.com/api/v1"),
            Some((
                "qwen",
                "https://dashscope.aliyuncs.com/compatible-mode/v1".into()
            ))
        );
        assert_eq!(
            found("vision", "https://dashscope.aliyuncs.com/api/v1"),
            None
        );
        assert_eq!(found("embedding", "https://proxy.example/v1"), None);
    }
}
