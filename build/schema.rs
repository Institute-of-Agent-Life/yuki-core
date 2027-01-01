//! The names of the tables and triggers the bundled migrations leave behind, so a start can tell a
//! damaged store from a complete one without building a second schema.
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    path::Path,
};

/// The bare words of one script: comments and quoted text name nothing.
fn words(sql: &str) -> Vec<String> {
    let mut found = vec![String::new()];
    let mut rest = sql;
    while let Some(next) = rest.chars().next() {
        if rest.starts_with("--") {
            rest = rest.find('\n').map_or("", |end| &rest[end..]);
        } else if rest.starts_with("/*") {
            rest = &rest[rest.find("*/").expect("closed SQL comment") + 2..];
            found.push(String::new());
        } else if next == '\'' {
            rest = &rest[rest[1..].find('\'').expect("closed SQL text") + 2..];
            found.push(String::new());
        } else {
            if next.is_ascii_alphanumeric() || next == '_' {
                found.last_mut().unwrap().push(next);
            } else {
                found.push(String::new());
            }
            rest = &rest[next.len_utf8()..];
        }
    }
    found.retain(|word| !word.is_empty());
    found
}

pub fn compile<'a>(output: &Path, migrations: impl Iterator<Item = &'a Path>) {
    let mut tables = BTreeSet::new();
    let mut triggers = BTreeMap::new();
    for path in migrations {
        let words = words(&fs::read_to_string(path).expect("UTF-8 migration"));
        let is = |at: usize, expected: &[&str]| {
            expected.iter().enumerate().all(|(n, word)| {
                words
                    .get(at + n)
                    .is_some_and(|found| found.eq_ignore_ascii_case(word))
            })
        };
        for start in 0..words.len() {
            if is(start, &["CREATE"]) {
                let mut at = start + 1;
                if is(at, &["VIRTUAL"]) {
                    at += 1;
                }
                let table = is(at, &["TABLE"]);
                if !table && !is(at, &["TRIGGER"]) {
                    continue;
                }
                at += 1;
                if is(at, &["IF", "NOT", "EXISTS"]) {
                    at += 3;
                }
                let name = words[at].clone();
                if table {
                    tables.insert(name);
                } else {
                    let on = (at..words.len())
                        .find(|n| is(*n, &["ON"]))
                        .expect("trigger table");
                    triggers.insert(name, words[on + 1].clone());
                }
            } else if is(start, &["DROP", "TABLE"]) || is(start, &["DROP", "TRIGGER"]) {
                let mut at = start + 2;
                if is(at, &["IF", "EXISTS"]) {
                    at += 2;
                }
                if is(start + 1, &["TABLE"]) {
                    tables.remove(&words[at]);
                    triggers.retain(|_, owner| *owner != words[at]);
                } else {
                    triggers.remove(&words[at]);
                }
            } else if is(start, &["ALTER", "TABLE"]) && is(start + 3, &["RENAME", "TO"]) {
                let (from, to) = (&words[start + 2], &words[start + 5]);
                tables.remove(from);
                tables.insert(to.clone());
                for owner in triggers.values_mut().filter(|owner| *owner == from) {
                    owner.clone_from(to);
                }
            }
        }
    }
    let tables: Vec<_> = tables.into_iter().collect();
    let triggers: Vec<_> = triggers.into_keys().collect();
    fs::write(
        output.join("schema.rs"),
        format!("const TABLES: &[&str] = &{tables:?};\nconst TRIGGERS: &[&str] = &{triggers:?};\n"),
    )
    .expect("generated schema names");
}
