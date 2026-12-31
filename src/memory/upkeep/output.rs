//! The shapes a model's reply may have. A reply of another shape gets one repair; a well-formed one is never repaired.
use crate::memory::metadata::normalize;
use serde::Deserialize;
use serde_json::Value;
use std::collections::BTreeSet;

/// The reply does not have the shape asked for, or names something the input does not have where nothing can be kept.
#[derive(Debug)]
pub(super) struct Invalid(pub &'static str);
impl std::fmt::Display for Invalid {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}
impl std::error::Error for Invalid {}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Operation {
    Keep,
    Merge,
    Synthesize,
    Recompose,
    Contest,
    Resolve,
}
impl Operation {
    pub(super) fn name(self) -> &'static str {
        match self {
            Self::Keep => "keep",
            Self::Merge => "merge",
            Self::Synthesize => "synthesize",
            Self::Recompose => "recompose",
            Self::Contest => "contest",
            Self::Resolve => "resolve",
        }
    }
}
#[derive(Clone, Deserialize)]
pub(super) struct Part {
    pub focus: Option<String>,
    pub source_refs: Vec<String>,
    pub content: String,
    pub importance: i64,
}
#[derive(Clone, Deserialize)]
pub(super) struct Action {
    pub operation: Operation,
    pub source_refs: Vec<String>,
    pub anchor_ref: Option<String>,
    pub content: Option<String>,
    pub importance: Option<i64>,
    #[serde(default)]
    pub outputs: Vec<Part>,
}
impl Action {
    /// The sources an action takes up. What a recomposition names in no output stays as it is.
    pub(super) fn consumed(&self) -> Vec<String> {
        if self.operation != Operation::Recompose {
            return self.source_refs.clone();
        }
        self.source_refs
            .iter()
            .filter(|name| self.outputs.iter().any(|o| o.source_refs.contains(name)))
            .cloned()
            .collect()
    }
}
#[derive(Deserialize)]
struct Actions {
    #[serde(default)]
    actions: Vec<Action>,
}
#[derive(Clone, Deserialize)]
pub(super) struct Distilled {
    pub subject: String,
    pub kind: String,
    pub content: String,
    #[serde(default)]
    pub evidence: Vec<String>,
    pub updates: Option<String>,
    #[serde(default)]
    pub this_group_only: bool,
    #[serde(default = "middling")]
    pub importance: i64,
}
#[derive(Deserialize)]
struct Memories {
    #[serde(default)]
    memories: Vec<Distilled>,
}
fn middling() -> i64 {
    3
}
#[derive(Clone, Deserialize)]
pub(super) struct Passage {
    pub evidence_refs: Vec<String>,
    pub content: String,
}
#[derive(Clone, Deserialize)]
pub(super) struct Episode {
    pub title: Option<String>,
    pub passages: Vec<Passage>,
    pub importance: i64,
}
#[derive(Deserialize)]
struct Episodes {
    #[serde(default)]
    episodes: Vec<Episode>,
}
#[derive(Deserialize)]
struct Selected {
    selected: Vec<String>,
}

fn read<T: serde::de::DeserializeOwned>(reply: &Value) -> Result<T, Invalid> {
    if !reply.is_object() {
        return Err(Invalid("schema_validation"));
    }
    serde_json::from_value(reply.clone()).map_err(|_| Invalid("schema_validation"))
}
fn unique(names: &mut Vec<String>) {
    let mut seen = BTreeSet::new();
    names.retain(|name| seen.insert(name.clone()));
}
/// Longer than any memory a model is asked for.
const LONGEST: usize = 4096;
/// Whether a text says anything once it is written as a memory is.
fn says(text: &str) -> bool {
    let text = normalize(text);
    !text.is_empty() && text.chars().count() <= LONGEST
}
fn grade(value: i64) -> bool {
    (1..=5).contains(&value)
}

pub(super) fn actions(reply: &Value) -> Result<Vec<Action>, Invalid> {
    let mut actions = read::<Actions>(reply)?.actions;
    let mut used = BTreeSet::new();
    for action in &mut actions {
        unique(&mut action.source_refs);
        for part in &mut action.outputs {
            unique(&mut part.source_refs);
            part.focus = part
                .focus
                .take()
                .map(|focus| focus.trim().to_owned())
                .filter(|focus| !focus.is_empty());
        }
        if action.source_refs.is_empty() || action.importance.is_some_and(|v| !grade(v)) {
            return Err(Invalid("action_sources"));
        }
        let anchored = action
            .anchor_ref
            .as_ref()
            .is_some_and(|anchor| action.source_refs.contains(anchor));
        let shaped = match action.operation {
            Operation::Merge | Operation::Resolve => anchored && action.outputs.is_empty(),
            Operation::Recompose => {
                !action.outputs.is_empty()
                    && action.outputs.iter().all(|part| {
                        !part.source_refs.is_empty()
                            && grade(part.importance)
                            && says(&part.content)
                            && part
                                .source_refs
                                .iter()
                                .all(|name| action.source_refs.contains(name))
                    })
            }
            Operation::Synthesize => {
                action.outputs.is_empty() && action.content.as_ref().is_some_and(|text| says(text))
            }
            Operation::Keep | Operation::Contest => action.outputs.is_empty(),
        };
        if !shaped {
            return Err(Invalid("action_shape"));
        }
        if action.consumed().into_iter().any(|name| !used.insert(name)) {
            return Err(Invalid("actions_overlap"));
        }
    }
    Ok(actions)
}
pub(super) fn distilled(reply: &Value) -> Result<Vec<Distilled>, Invalid> {
    let memories = read::<Memories>(reply)?.memories;
    if memories.iter().any(|item| {
        !matches!(item.kind.as_str(), "fact" | "preference")
            || !says(&item.content)
            || !grade(item.importance)
    }) {
        return Err(Invalid("memory_shape"));
    }
    Ok(memories)
}
pub(super) fn episodes(reply: &Value) -> Result<Vec<Episode>, Invalid> {
    let episodes = read::<Episodes>(reply)?.episodes;
    if episodes.iter().any(|item| {
        !grade(item.importance)
            || item.passages.is_empty()
            || item
                .passages
                .iter()
                .any(|p| p.evidence_refs.is_empty() || !says(&p.content))
    }) {
        return Err(Invalid("episode_shape"));
    }
    Ok(episodes)
}
pub(super) fn selected(reply: &Value) -> Result<Vec<String>, Invalid> {
    Ok(read::<Selected>(reply)?.selected)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn an_action_takes_up_each_source_once() {
        let merge = json!({"operation":"merge","source_refs":["memory_1","memory_2"],"anchor_ref":"memory_1","extra":1});
        assert_eq!(actions(&json!({"actions":[merge]})).unwrap().len(), 1);
        assert!(actions(&json!({"actions":[merge,merge]})).is_err());
        assert!(actions(&json!({"actions":[{"operation":"merge","source_refs":["memory_1"],"anchor_ref":"memory_2"}]})).is_err());
        assert!(actions(&json!({"actions":[{"operation":"synthesize","source_refs":["memory_1"],"content":" "}]})).is_err());
        assert!(actions(&json!({"actions":[{"operation":"synthesize","source_refs":["memory_1"],"content":"\u{1}\u{7f}"}]})).is_err());
        assert!(actions(&json!([])).is_err());
        assert!(actions(&json!({})).unwrap().is_empty());
    }

    #[test]
    fn a_source_no_output_names_stays_free() {
        let split = json!({"operation":"recompose","source_refs":["memory_1","memory_2"],
            "outputs":[{"source_refs":["memory_1","memory_1"],"content":"a","importance":3}]});
        let keep = json!({"operation":"keep","source_refs":["memory_2"]});
        let found = actions(&json!({"actions":[split,keep]})).unwrap();
        assert_eq!(found[0].consumed(), ["memory_1"]);
    }
}
