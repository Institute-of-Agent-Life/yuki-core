//! Decode a Dream selector's replies inside the writer that owns the offered
//! facts. Numeric IDs are accepted only by the separate reviewed-input path.
use super::{Content, Entry, Topic, refused, validate};
use crate::Result;
use serde::Deserialize;
use serde_json::Value;
use std::collections::HashSet;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Row {
    section: Option<String>,
    text: String,
    facts: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Label {
    text: String,
    facts: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Selection {
    entries: Option<Vec<Row>>,
    topics: Option<Vec<Label>>,
    reason: Option<String>,
}

pub(super) struct Checked {
    pub content: Content,
    pub complete: bool,
    pub reason: String,
}

fn decode(value: &Value) -> Option<Selection> {
    let selection: Selection = serde_json::from_value(value.clone()).ok()?;
    if selection
        .entries
        .iter()
        .flatten()
        .any(|e| e.facts.is_empty())
        || selection
            .topics
            .iter()
            .flatten()
            .any(|t| t.facts.is_empty())
    {
        return None;
    }
    Some(selection)
}

fn resolve(aliases: &[String], facts: &[i64]) -> std::result::Result<Vec<i64>, &'static str> {
    if aliases.iter().any(|a| a.starts_with("ref_")) {
        return Err("reference_alias");
    }
    let mut ids = Vec::new();
    let mut seen = HashSet::new();
    for name in aliases {
        let id = name
            .strip_prefix("f_")
            .filter(|s| !s.starts_with('0') && s.bytes().all(|b| b.is_ascii_digit()))
            .and_then(|s| s.parse::<usize>().ok())
            .and_then(|n| n.checked_sub(1))
            .and_then(|index| facts.get(index))
            .ok_or("unknown_alias")?;
        if !seen.insert(id) {
            return Err("duplicate_alias");
        }
        ids.push(*id);
    }
    Ok(ids)
}

/// A structurally broken response can have one repair. Semantic citation
/// errors never trigger a retry or cause a neighbouring valid row to vanish.
pub(super) fn check(responses: &[Value], facts: &[i64], mut current: Content) -> Result<Checked> {
    let output = match responses {
        [one] => decode(one),
        [first, second] if decode(first).is_none() => decode(second),
        _ => return Err(refused("unexpected_repair", "")),
    }
    .ok_or_else(|| refused("schema_validation", "entries and topics require facts"))?;
    let both = output.entries.is_some() && output.topics.is_some();
    let mut problem = None;
    let mut entries = Vec::new();
    let mut topics = Vec::new();
    for row in output.entries.unwrap_or_default() {
        match resolve(&row.facts, facts) {
            Err(code) => problem = Some(code),
            Ok(fact_ids) => entries.push(Entry {
                section: row.section,
                text: row.text,
                fact_ids,
                predecessors: vec![],
            }),
        }
    }
    for row in output.topics.unwrap_or_default() {
        match resolve(&row.facts, facts) {
            Err(code) => problem = Some(code),
            Ok(fact_ids) => topics.push(Topic {
                text: row.text,
                fact_ids,
                predecessors: vec![],
            }),
        }
    }
    let reason = output
        .reason
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "dream".into());
    let entries = match validate(&entries, &[], &reason) {
        Ok(c) => c.entries,
        Err(e) => {
            problem = Some(super::code(e.as_ref()).ok_or(e)?);
            vec![]
        }
    };
    let topics = match validate(&[], &topics, &reason) {
        Ok(c) => c.topics,
        Err(e) => {
            problem = Some(super::code(e.as_ref()).ok_or(e)?);
            vec![]
        }
    };
    if let Some(code) = problem
        && entries.is_empty()
        && topics.is_empty()
    {
        return Err(refused(code, ""));
    }
    let complete = both && problem.is_none();
    if complete {
        current = Content { entries, topics };
    } else {
        for item in entries {
            if !current.entries.contains(&item) {
                current.entries.push(item);
            }
        }
        for item in topics {
            if !current.topics.iter().any(|t| t.text == item.text) {
                current.topics.push(item);
            }
        }
    }
    Ok(Checked {
        content: current,
        complete,
        reason,
    })
}
