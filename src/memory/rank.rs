use crate::Result;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use unicode_normalization::UnicodeNormalization;

pub fn normalize(s: &str) -> String {
    crate::history::normalize::casefold(s.nfkc())
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}
pub(super) mod lexical;
pub fn cosine(bytes: &[u8], query: &[f32]) -> Result<f64> {
    if query.is_empty() || bytes.len() != 4 * query.len() {
        return Err("vector dimension mismatch".into());
    }
    let (mut dot, mut a, mut b) = (0.0, 0.0, 0.0);
    for (word, y) in bytes.chunks_exact(4).zip(query) {
        let x = f64::from(f32::from_le_bytes(word.try_into()?));
        let y = f64::from(*y);
        dot += x * y;
        a += x * x;
        b += y * y;
    }
    let n = (a * b).sqrt();
    if !n.is_finite() || n == 0.0 || !dot.is_finite() {
        return Err("invalid stored vector".into());
    }
    Ok((dot / n).clamp(-1., 1.))
}
pub struct Hit {
    pub number: i64,
    pub revision: i64,
    pub id: String,
    pub text: String,
    pub conflict: String,
    pub importance: i64,
    pub updated: String,
    pub confidence: f64,
    pub key: String,
    pub category: String,
    pub lexical: Option<f64>,
    pub semantic: Option<f64>,
}
/// How a fact's places in the two lists make one score: each adds its weight over (k + place).
pub struct Fusion {
    pub lexical: f64,
    pub semantic: f64,
    pub k: f64,
}
pub fn global(hits: BTreeMap<i64, Hit>, query: &str, limit: usize, weights: &Fusion) -> Vec<Value> {
    let exact = |h: &Hit| normalize(&h.key) == query || normalize(&h.text) == query;
    let mut lexical: Vec<_> = hits.values().filter(|h| h.lexical.is_some()).collect();
    lexical.sort_by(|a, b| {
        exact(b)
            .cmp(&exact(a))
            .then_with(|| b.lexical.unwrap().total_cmp(&a.lexical.unwrap()))
            .then_with(|| (a.conflict == "contested").cmp(&(b.conflict == "contested")))
            .then(b.importance.cmp(&a.importance))
            .then_with(|| b.confidence.total_cmp(&a.confidence))
            .then(b.updated.cmp(&a.updated))
            .then(a.number.cmp(&b.number))
    });
    let lex: BTreeMap<_, _> = lexical
        .into_iter()
        .enumerate()
        .map(|(rank, h)| (h.number, rank + 1))
        .collect();
    let mut semantic: Vec<_> = hits
        .values()
        .filter_map(|h| h.semantic.map(|v| (h.number, v)))
        .collect();
    semantic.sort_by(|a, b| b.1.total_cmp(&a.1).then(a.0.cmp(&b.0)));
    let sem: BTreeMap<_, _> = semantic
        .into_iter()
        .enumerate()
        .map(|(rank, (id, _))| (id, rank + 1))
        .collect();
    let mut rows = Vec::new();
    for (id, h) in hits {
        let reason = if h.lexical.is_some() && normalize(&h.key) == query {
            "memory_key_exact"
        } else if h.lexical.is_some() && normalize(&h.text) == query {
            "content_exact"
        } else if h.lexical.is_some() && normalize(&h.category) == query {
            "category_exact"
        } else if h.lexical.is_some() && h.semantic.is_some() {
            "hybrid_match"
        } else if h.semantic.is_some() {
            "semantic_match"
        } else {
            "lexical_match"
        };
        let first = matches!(reason, "memory_key_exact" | "content_exact");
        let fusion = [
            (lex.get(&id), weights.lexical),
            (sem.get(&id), weights.semantic),
        ]
        .into_iter()
        .filter_map(|(rank, weight)| Some(weight / (weights.k + *rank? as f64)))
        .sum::<f64>();
        rows.push((first,fusion,h.importance,id,json!({"fact_id":id,"revision":h.revision,"fact":h.id,"text":h.text,"conflict_state":h.conflict,"key":h.key,"lexical_score":h.lexical,"semantic_score":h.semantic,"lexical_rank":lex.get(&id),"semantic_rank":sem.get(&id),"fusion_score":fusion,"selection_reason":reason})));
    }
    rows.sort_by(|a, b| {
        b.0.cmp(&a.0)
            .then_with(|| b.1.total_cmp(&a.1))
            .then(b.2.cmp(&a.2))
            .then(a.3.cmp(&b.3))
    });
    rows.into_iter()
        .take(limit)
        .enumerate()
        .map(|(n, (_, _, _, _, mut v))| {
            v["rank"] = json!(n + 1);
            v
        })
        .collect()
}
