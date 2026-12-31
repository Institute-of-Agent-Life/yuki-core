//! Trusted decoder outcomes, distinct from untrusted tool arguments. A refused call is recorded
//! with its error code and one Chinese sentence, and never dispatched.
use crate::{Result, tools::contract::Refusal};
use jsonschema::error::{TypeKind, ValidationErrorKind};
use serde_json::{Value, json};

const VALIDATION: &str = "tool_input_validation_failed";

pub(crate) type Rejection = Refusal;

const NOT_DECLARED: &str = "tool_not_declared";
const CHOICE: &str = "tool_choice_mismatch";

pub(crate) fn undeclared(name: &str) -> Rejection {
    Refusal::new(
        NOT_DECLARED,
        format!("没有名为 {name} 的工具；只调用当前声明的工具。"),
    )
}
/// The stored result of a refused call. Arguments that break a declared tool's schema are answered with
/// executed:false, as upstream's coordinator does; an unknown name only with that there is no such tool.
pub(crate) fn stored(error: &str, message: String) -> Value {
    let mut out = Refusal::new(error, message).result();
    if [VALIDATION, CHOICE].contains(&error) {
        out["invalid_call"] = json!(true);
    }
    out
}
pub(crate) fn choice_mismatch() -> Rejection {
    Refusal::new(CHOICE, "本轮只允许调用指定的工具，未执行。")
}
pub(crate) fn malformed() -> Rejection {
    Refusal::new(VALIDATION, "参数必须是 JSON 对象。")
}
pub(crate) fn arguments(raw: &str) -> Value {
    // The immutable provider response retains the exact malformed argument string.
    serde_json::from_str(raw).unwrap_or_else(|_| json!(raw))
}
pub(crate) fn validate(
    name: &str,
    schema: Option<&Value>,
    args: &Value,
    allowed: bool,
) -> Result<Option<Rejection>> {
    let Some(schema) = schema else {
        return Ok(Some(undeclared(name)));
    };
    if !allowed {
        return Ok(Some(choice_mismatch()));
    }
    if !args.is_object() {
        return Ok(Some(malformed()));
    }
    let validator = jsonschema::validator_for(schema)?;
    if let Some(error) = validator.iter_errors(args).next() {
        return Ok(Some(Refusal::new(VALIDATION, detail(&error))));
    }
    Ok(crate::tools::contract::precheck(name, args))
}

/// One readable sentence: which parameter and what is expected; never the value (upstream
/// capabilities/validation.py _validation_detail).
fn detail(error: &jsonschema::ValidationError) -> String {
    let location: String = error
        .instance_path()
        .as_str()
        .split('/')
        .filter(|s| !s.is_empty())
        .map(|s| {
            if s.bytes().all(|b| b.is_ascii_digit()) {
                format!("[{s}]")
            } else {
                format!(".{}", s.chars().take(64).collect::<String>())
            }
        })
        .collect::<String>()
        .trim_start_matches('.')
        .chars()
        .take(256)
        .collect();
    let names = |values: Vec<String>| {
        values
            .into_iter()
            .take(8)
            .map(|v| v.chars().take(64).collect::<String>())
            .collect::<Vec<_>>()
            .join("、")
    };
    let requirement = match error.kind() {
        ValidationErrorKind::Required { property } => {
            format!("缺少必填参数 {}", property.as_str().unwrap_or_default())
        }
        ValidationErrorKind::Type { kind } => format!(
            "类型应为 {}",
            match kind {
                TypeKind::Single(t) => t.to_string(),
                TypeKind::Multiple(set) => names(set.iter().map(|t| t.to_string()).collect()),
            }
        ),
        ValidationErrorKind::Enum { options } => format!(
            "只能取 {}",
            names(
                options
                    .as_array()
                    .into_iter()
                    .flatten()
                    .map(Value::to_string)
                    .collect()
            )
        ),
        ValidationErrorKind::Constant { expected_value } => format!(
            "只能取 {}",
            expected_value
                .to_string()
                .chars()
                .take(80)
                .collect::<String>()
        ),
        ValidationErrorKind::Minimum { limit } => format!("不能小于 {limit}"),
        ValidationErrorKind::Maximum { limit } => format!("不能大于 {limit}"),
        ValidationErrorKind::MinLength { limit } => format!("长度不能少于 {limit}"),
        ValidationErrorKind::MaxLength { limit } => format!("长度不能超过 {limit}"),
        ValidationErrorKind::MinItems { limit } => format!("至少需要项数 {limit}"),
        ValidationErrorKind::MaxItems { limit } => format!("最多允许项数 {limit}"),
        ValidationErrorKind::AdditionalProperties { unexpected }
        | ValidationErrorKind::UnevaluatedProperties { unexpected } => {
            format!("不接受参数 {}", names(unexpected.clone()))
        }
        ValidationErrorKind::OneOfNotValid { .. }
        | ValidationErrorKind::OneOfMultipleValid { .. }
        | ValidationErrorKind::AnyOf { .. } => "须符合声明的其中一种形式".into(),
        _ => "不符合声明的约束".into(),
    };
    let sentence = if location.is_empty() {
        requirement
    } else {
        format!("参数 {location}：{requirement}")
    };
    sentence.chars().take(1024).collect()
}
pub(crate) fn mark(intent: &mut Value, error: &Rejection) {
    intent["action"] = json!("external");
    intent["rejected"] = json!(error.error);
    intent["message"] = json!(error.message);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn refusals_name_the_parameter_without_its_value() {
        let schema = json!({"type":"object","properties":{"target":{"type":"object","properties":{"space_id":{"type":"string"},"person_id":{"type":"string"}},"maxProperties":1,"additionalProperties":false},"query":{"type":"string"}},"additionalProperties":false});
        let mixed = validate(
            "send",
            Some(&schema),
            &json!({"target":{"space_id":"s","person_id":"p"}}),
            true,
        )
        .unwrap()
        .unwrap();
        assert_eq!(mixed.error, VALIDATION);
        assert!(mixed.message.starts_with("参数 target："));
        let old = validate(
            "web_search",
            Some(&schema),
            &json!({"query":"q","topic":"secret"}),
            true,
        )
        .unwrap()
        .unwrap();
        assert_eq!(old.message, "不接受参数 topic");
        assert_eq!(
            validate("x", None, &json!({}), true).unwrap().unwrap(),
            undeclared("x")
        );
    }
}
