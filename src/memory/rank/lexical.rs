//! Yuki 704dd0bb memory/lexical.py. Term limits size FTS batches;
//! no terms are discarded and no document frequency persists between queries.
use super::normalize;
use std::collections::{BTreeMap, BTreeSet};

fn cjk(ch: char) -> bool {
    matches!(ch,'\u{3040}'..='\u{30ff}'|'\u{3400}'..='\u{4dbf}'|'\u{4e00}'..='\u{9fff}'|'\u{ac00}'..='\u{d7af}'|'\u{f900}'..='\u{faff}')
}
fn pieces(token: &str) -> Vec<(Vec<char>, bool)> {
    let mut runs: Vec<(Vec<char>, bool)> = vec![];
    for ch in token.chars() {
        if let Some((chars, kind)) = runs.last_mut()
            && *kind == cjk(ch)
        {
            chars.push(ch)
        } else {
            runs.push((vec![ch], cjk(ch)))
        }
    }
    let mut joined: Vec<(Vec<char>, bool)> = vec![];
    for (run, kind) in runs {
        if let Some((prev, asian)) = joined.last_mut()
            && (kind || run.len() == 1)
            && (*asian || prev.len() == 1)
        {
            prev.extend(run);
            *asian = true;
        } else {
            joined.push((run, kind))
        }
    }
    joined
}
pub struct Terms {
    weights: BTreeMap<String, f64>,
    pub index: Vec<String>,
    pub scan: Vec<String>,
    has_word: bool,
}
impl Terms {
    pub fn new(text: &str) -> Self {
        let mut weights = BTreeMap::new();
        let mut order = vec![];
        let mut add = |term: String, weight| {
            if weights.insert(term.clone(), weight).is_none() {
                order.push(term)
            }
        };
        for token in normalize(text)
            .split(|c: char| !c.is_alphanumeric())
            .filter(|s| !s.is_empty())
        {
            for (piece, asian) in pieces(token) {
                if !asian && piece.len() >= 2 {
                    add(piece.iter().collect::<String>(), 1.1);
                    continue;
                }
                for (size, weight) in [(1, 0.18), (2, 1.0), (3, 1.25)] {
                    for gram in piece.windows(size) {
                        add(gram.iter().collect::<String>(), weight);
                    }
                }
            }
        }
        let has_word = weights.keys().any(|term| term.chars().count() > 1);
        let (index, scan) = order
            .into_iter()
            .filter(|s| !has_word || s.chars().count() > 1)
            .partition(|s| s.chars().count() >= 3);
        Self {
            weights,
            index,
            scan,
            has_word,
        }
    }
    pub fn scan_score(&self, doc: &Document) -> usize {
        let names = if self
            .weights
            .keys()
            .any(|term| term.chars().count() >= 2 && doc.entity.contains(term))
        {
            2
        } else {
            0
        };
        let title = self
            .index
            .iter()
            .filter(|term| doc.title.contains(*term))
            .map(|t| t.chars().count())
            .sum::<usize>();
        names
            + title
            + self
                .scan
                .iter()
                .filter(|term| {
                    doc.key.contains(*term) || doc.body.contains(*term) || doc.title.contains(*term)
                })
                .map(|t| t.chars().count())
                .sum::<usize>()
    }
    pub fn scores(&self, docs: &BTreeMap<i64, Document>) -> BTreeMap<i64, f64> {
        let mut freq = BTreeMap::<&str, usize>::new();
        let mut matches = BTreeMap::new();
        for (&id, doc) in docs {
            let mut best = vec![];
            for (term, weight) in &self.weights {
                let Some((_, field)) = doc
                    .fields()
                    .into_iter()
                    .find(|(value, _)| value.contains(term))
                else {
                    continue;
                };
                *freq.entry(term).or_default() += 1;
                best.push((term.as_str(), weight * field));
            }
            matches.insert(id, best);
        }
        matches
            .into_iter()
            .filter_map(|(id, best)| {
                if best.is_empty()
                    || self.has_word && !best.iter().any(|(t, _)| t.chars().count() > 1)
                {
                    return None;
                }
                let score = best
                    .into_iter()
                    .map(|(term, w)| w * idf(docs.len(), freq[term]))
                    .sum();
                Some((id, score))
            })
            .collect()
    }
}
fn idf(total: usize, count: usize) -> f64 {
    (1.0 + (total + 1) as f64 / (count + 1) as f64).ln()
}
pub struct Document {
    pub entity: String,
    pub title: String,
    pub key: String,
    pub body: String,
}
impl Document {
    fn fields(&self) -> [(&str, f64); 4] {
        [
            (&self.entity, 1.55),
            (&self.title, 1.45),
            (&self.key, 1.3),
            (&self.body, 1.),
        ]
    }
}

/// One already authorized, visibility-partitioned Dream cluster only.
pub fn neighbors(texts: &BTreeMap<i64, String>) -> BTreeMap<i64, BTreeMap<i64, f64>> {
    let mut vectors = BTreeMap::new();
    let mut holders = BTreeMap::<String, BTreeSet<i64>>::new();
    for (&id, text) in texts {
        let mut weights = Terms::new(text).weights;
        weights.retain(|k, _| k.chars().count() > 1);
        for word in weights.keys() {
            holders.entry(word.clone()).or_default().insert(id);
        }
        vectors.insert(id, weights);
    }
    for vector in vectors.values_mut() {
        for (word, weight) in vector.iter_mut() {
            *weight *= idf(texts.len(), holders[word].len())
        }
        let norm = vector.values().map(|v| v * v).sum::<f64>().sqrt();
        for value in vector.values_mut() {
            *value /= norm;
        }
    }
    let mut out = BTreeMap::<i64, BTreeMap<i64, f64>>::new();
    for (&id, vector) in &vectors {
        let mut scores = BTreeMap::<i64, f64>::new();
        for (term, weight) in vector {
            for &other in
                holders[term].range((std::ops::Bound::Excluded(id), std::ops::Bound::Unbounded))
            {
                *scores.entry(other).or_default() += weight * vectors[&other][term];
            }
        }
        out.entry(id).or_default();
        for (other, score) in scores {
            if score >= 0.05 {
                out.entry(id).or_default().insert(other, score);
                out.entry(other).or_default().insert(id, score);
            }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn cjk_runs_and_single_letters_do_not_drop_the_tail() {
        let t = Terms::new("B站 A股 U盘 张三的旅行 ASRock Tokyo ひらがな 한강");
        assert!(t.scan.contains(&"b站".into()));
        assert!(t.index.contains(&"三的旅".into()));
        assert!(t.index.contains(&"ひらが".into()));
        assert_eq!(t.weights["한강"], 1.);
        assert_eq!(t.weights["asrock"], 1.1);
        assert_eq!(t.weights["盘"], 0.18);
        let t = Terms::new("甲乙丙丁戊己庚辛壬癸天地玄黄宇宙洪荒");
        assert!(t.index.len() > 12);
        assert!(t.index.contains(&"宙洪荒".into()));
        assert_eq!(Terms::new("茶").scan, vec!["茶"]);
    }
    #[test]
    fn a_field_contributes_at_most_once_and_a_lone_unigram_is_not_a_phrase() {
        let doc = |entity: &str, title: &str, body: &str| Document {
            entity: entity.into(),
            title: title.into(),
            key: String::new(),
            body: body.into(),
        };
        let docs = BTreeMap::from([
            (1, doc("龙井", "", "龙井")),
            (2, doc("", "龙井", "")),
            (3, doc("", "", "龙")),
        ]);
        let scores = Terms::new("龙井").scores(&docs);
        let base = 0.18 * idf(3, 3) + 0.18 * idf(3, 2) + idf(3, 2);
        assert!((scores[&1] - 1.55 * base).abs() < 1e-12);
        assert!((scores[&2] - 1.45 * base).abs() < 1e-12);
        assert!(!scores.contains_key(&3));
        let pairs = neighbors(&BTreeMap::from([
            (1, "龙井".into()),
            (2, "龙井".into()),
            (3, "龙".into()),
        ]));
        assert!((pairs[&1][&2] - 1.).abs() < 1e-12);
        assert_eq!(pairs[&1][&2], pairs[&2][&1]);
        assert!(pairs[&3].is_empty());
    }
}
