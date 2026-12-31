//! Finding a skill by plain words. English is compared by word and Chinese by overlapping character
//! pairs, so a whole unsplit sentence finds the right one.
use std::collections::BTreeSet;

pub(crate) type Pieces = BTreeSet<String>;

fn latin(c: char) -> bool {
    c.is_ascii_lowercase() || c.is_ascii_digit()
}
fn han(c: char) -> bool {
    ('\u{3400}'..='\u{9fff}').contains(&c)
}

pub(crate) fn pieces(text: &str) -> Pieces {
    let mut found = Pieces::new();
    let text: Vec<char> = text.to_lowercase().chars().collect();
    for run in text.chunk_by(|a, b| latin(*a) && latin(*b) || han(*a) && han(*b)) {
        if latin(run[0]) || han(run[0]) && run.len() == 1 {
            found.insert(run.iter().collect());
        } else if han(run[0]) {
            found.extend(run.windows(2).map(|pair| pair.iter().collect::<String>()));
        }
    }
    found
}

pub(crate) struct Entry {
    pub name: String,
    pub summary: String,
    names: Pieces,
    summary_pieces: Pieces,
    all: Pieces,
}

pub(crate) fn entry(name: &str, purpose: &str, summary: String, body: &str) -> Entry {
    let names = pieces(&format!("{name} {purpose}"));
    let summary_pieces = pieces(&summary);
    let mut all = pieces(body);
    all.extend(names.iter().chain(&summary_pieces).cloned());
    Entry {
        name: name.into(),
        summary,
        names,
        summary_pieces,
        all,
    }
}

/// Rare shared pieces weigh most, and once more in a name or its purpose. Best first.
pub(crate) fn rank(wanted: &Pieces, entries: Vec<Entry>) -> Vec<Entry> {
    let count = entries.len() as f64;
    let weights: Vec<(&String, f64)> = wanted
        .iter()
        .filter_map(|piece| {
            let holding = entries.iter().filter(|e| e.all.contains(piece)).count();
            (holding > 0).then(|| (piece, (count / holding as f64).ln()))
        })
        .collect();
    let total = |held: &Pieces| -> f64 {
        weights
            .iter()
            .filter(|(piece, _)| held.contains(*piece))
            .map(|(_, weight)| weight)
            .sum()
    };
    let mut hits: Vec<(f64, f64, Entry)> = entries
        .into_iter()
        .filter(|e| wanted.iter().any(|piece| e.all.contains(piece)))
        .map(|e| {
            (
                total(&e.all) + total(&e.names),
                total(&e.summary_pieces),
                e,
            )
        })
        .collect();
    hits.sort_by(|a, b| {
        b.0.total_cmp(&a.0)
            .then(b.1.total_cmp(&a.1))
            .then_with(|| a.2.name.cmp(&b.2.name))
    });
    hits.into_iter().map(|(_, _, entry)| entry).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_whole_sentence_finds_the_skill_it_is_about() {
        let made = |name: &str, purpose: &str, body: &str| entry(name, purpose, purpose.into(), body);
        let all = vec![
            made("写周报", "要每周总结时", "先看任务记录"),
            made("deploy-site", "release the site", "run the release checklist"),
            made("订机票", "要出差时", "先问日期"),
        ];
        let names = |found: Vec<Entry>| found.into_iter().map(|e| e.name).collect::<Vec<_>>();
        assert_eq!(names(rank(&pieces("帮我写周报吧"), all)), ["写周报"]);
        assert_eq!(
            pieces("Site 周报x"),
            ["site", "x", "周报"].map(String::from).into()
        );
        assert!(pieces("，。 !").is_empty());
    }
}
