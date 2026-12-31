//! The deployment's .env: read as upstream's python-dotenv 1.2.2 reads it, by the one parser that also edits it,
//! so that comments, unknown keys and their order stay. yuki-setup in yuki-extensions has the same rules in
//! src/deploy/environment.rs, and dotenv-cases.json is the same file in both.
use crate::Result;
use std::collections::BTreeMap;

const UNWRITABLE: &str = "a gateway setting cannot be written to .env";
const OPEN: &str = ".env has a quote that is not closed";

/// Settings by their own names, as Compose tells them apart, in the order they were first set.
#[derive(Default)]
pub(super) struct Values(Vec<(String, String)>);

impl Values {
    pub(super) fn given(&self, name: &str) -> Option<&str> {
        self.iter()
            .find(|(key, _)| *key == name)
            .map(|(_, value)| value)
    }

    /// An absent setting reads as an empty one.
    pub(super) fn get(&self, name: &str) -> &str {
        self.given(name).unwrap_or_default()
    }

    fn iter(&self) -> impl Iterator<Item = (&str, &str)> {
        self.0
            .iter()
            .map(|(name, value)| (name.as_str(), value.as_str()))
    }

    fn set(&mut self, name: &str, value: &str) {
        match self.0.iter_mut().find(|(key, _)| key == name) {
            Some((_, old)) => *old = value.to_owned(),
            None => self.0.push((name.to_owned(), value.to_owned())),
        }
    }
}

/// One binding of the file as python-dotenv reads it: `text` is its whole part of the file, with the
/// blank lines before it and its line end. A comment or a line that is no setting has no key.
struct Binding {
    text: String,
    /// The blanks and any `export` before the key.
    prefix: String,
    /// The key as written, with its quotes.
    written: String,
    key: Option<String>,
    /// `None` for a key without `=`, which sets nothing.
    value: Option<String>,
    /// The blanks and the comment after the value, then the line end.
    tail: String,
    /// Its value begins with a quote that its line does not close, and it could not be read.
    open: bool,
}

pub(super) struct Document {
    entries: Vec<Binding>,
}

/// What Python's `\s` matches.
fn space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

fn blank(c: char) -> bool {
    space(c) && c != '\r' && c != '\n'
}

/// The rest of the file, read as python-dotenv 1.2.2's parser reads it.
struct Reader<'a>(&'a str);

impl<'a> Reader<'a> {
    fn cut(&mut self, length: usize) -> &'a str {
        let (taken, rest) = self.0.split_at(length);
        self.0 = rest;
        taken
    }

    fn take(&mut self, wanted: impl Fn(char) -> bool) -> &'a str {
        self.cut(self.0.find(|c: char| !wanted(c)).unwrap_or(self.0.len()))
    }

    /// The text up to the closing quote, where a quote after a backslash closes nothing unless no
    /// other one does.
    fn quoted(&mut self) -> Option<&'a str> {
        let quote = self.0.chars().next()?;
        let body = &self.0[1..];
        let end = body
            .match_indices(quote)
            .map(|(at, _)| at)
            .find(|at| !body[..*at].ends_with('\\'))
            .or_else(|| body.rfind(quote))?;
        self.cut(end + 2);
        Some(&body[..end])
    }

    fn key(&mut self) -> Option<(&'a str, Option<String>)> {
        if self.0.starts_with('#') {
            return Some(("", None));
        }
        if self.0.starts_with('\'') {
            let end = self.0[1..].find('\'').filter(|end| *end > 0)?;
            let written = self.cut(end + 2);
            return Some((written, Some(written[1..=end].to_owned())));
        }
        let written = self.take(|c| c != '=' && c != '#' && !space(c));
        (!written.is_empty()).then(|| (written, Some(written.to_owned())))
    }

    fn value(&mut self) -> Option<String> {
        let value = match self.0.chars().next() {
            Some('\'') => unescape(self.quoted()?, "\\'"),
            Some('"') => unescape(self.quoted()?, "\\'\"abfnrtv"),
            _ => {
                let line = self.0.find(['\r', '\n']).unwrap_or(self.0.len());
                let line = &self.0[..line];
                let end = line
                    .match_indices('#')
                    .map(|(at, _)| at)
                    .find(|at| line[..*at].ends_with(space))
                    .unwrap_or(line.len());
                self.cut(line[..end].trim_end_matches(space).len())
                    .to_owned()
            }
        };
        // Python reads the file with every line end as one character.
        Some(value.replace("\r\n", "\n").replace('\r', "\n"))
    }

    fn line_end(&mut self) -> bool {
        self.take(blank);
        let length = match self.0.as_bytes() {
            [b'\r', b'\n', ..] => 2,
            [b'\r' | b'\n', ..] => 1,
            [] => 0,
            _ => return false,
        };
        self.cut(length);
        true
    }

    /// `None` for a line that is no setting; then the reader stands where that showed.
    fn setting(&mut self) -> Option<Binding> {
        let start = self.0;
        self.take(space);
        if let Some(rest) = self.0.strip_prefix("export")
            && rest.starts_with(blank)
        {
            self.0 = rest;
            self.take(blank);
        }
        let prefix = &start[..start.len() - self.0.len()];
        let (written, key) = if self.0.is_empty() {
            ("", None)
        } else {
            self.key()?
        };
        let before = self.0;
        self.take(blank);
        let mut tail = before;
        let mut value = None;
        if self.0.starts_with('=') {
            self.cut(1);
            self.take(blank);
            value = Some(self.value()?);
            tail = self.0;
        }
        let rest = self.0;
        self.take(blank);
        if self.0.starts_with('#') {
            self.take(|c| c != '\r' && c != '\n');
        } else {
            self.0 = rest;
        }
        self.line_end().then(|| Binding {
            text: start[..start.len() - self.0.len()].to_owned(),
            prefix: prefix.to_owned(),
            written: written.to_owned(),
            key,
            value,
            tail: tail[..tail.len() - self.0.len()].to_owned(),
            open: false,
        })
    }

    fn binding(&mut self) -> Binding {
        let start = self.0;
        self.setting().unwrap_or_else(|| {
            self.take(|c| c != '\r' && c != '\n');
            self.line_end();
            let text = &start[..start.len() - self.0.len()];
            Binding {
                open: unclosed(text),
                text: text.to_owned(),
                prefix: String::new(),
                written: String::new(),
                key: None,
                value: None,
                tail: String::new(),
            }
        })
    }
}

/// Whether the first line sets a value that begins with a quote and does not end it.
fn unclosed(text: &str) -> bool {
    let line = text.trim_start_matches(space).split(['\r', '\n']).next();
    line.and_then(|line| line.split_once('='))
        .is_some_and(|(_, value)| {
            let value = value.trim_start_matches(blank);
            value.starts_with(['"', '\'']) && Reader(value).quoted().is_none()
        })
}

/// `known` are the characters a backslash changes; before any other it is itself.
fn unescape(text: &str, known: &str) -> String {
    let mut output = String::new();
    let mut rest = text.chars();
    while let Some(c) = rest.next() {
        let next = rest.clone().next().filter(|next| known.contains(*next));
        let (true, Some(next)) = (c == '\\', next) else {
            output.push(c);
            continue;
        };
        rest.next();
        output.push(match next {
            'a' => '\u{7}',
            'b' => '\u{8}',
            'f' => '\u{c}',
            'n' => '\n',
            'r' => '\r',
            't' => '\t',
            'v' => '\u{b}',
            other => other,
        });
    }
    output
}

/// `${NAME}` and `${NAME:-default}`, in quotes or not.
fn expand(value: &str, known: &dyn Fn(&str) -> Option<String>) -> String {
    let mut output = String::new();
    let mut rest = value;
    while let Some(at) = rest.find("${") {
        output.push_str(&rest[..at]);
        let body = &rest[at + 2..];
        let found = body.find('}').and_then(|end| {
            let inside = &body[..end];
            match inside.split_once(':') {
                None => Some((end, inside, "")),
                Some((name, default)) => Some((end, name, default.strip_prefix('-')?)),
            }
        });
        if let Some((end, name, default)) = found {
            output.push_str(&known(name).unwrap_or_else(|| default.to_owned()));
            rest = &body[end + 1..];
        } else {
            output.push('$');
            rest = &rest[at + 1..];
        }
    }
    output + rest
}

/// The value as a dotenv file holds it. Compose reads the file too, and takes a `$` as it stands
/// only in single quotes.
fn encode(value: &str) -> Option<String> {
    let plain = value
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || b"_./:@+,-".contains(&b));
    let double = serde_json::Value::from(value).to_string();
    let single = format!("'{}'", value.replace('\\', "\\\\").replace('\'', "\\'"));
    let forms = if plain {
        [value.to_owned(), double, single]
    } else if value.contains('$') {
        [single, double, value.to_owned()]
    } else {
        [double, single, value.to_owned()]
    };
    forms.into_iter().find(|form| {
        // A quote further on must not become the end of this value.
        let entries = parse(&format!("A={form}\nB=\"'\"\nC='\"'\n"));
        entries.len() == 3 && entries[0].value.as_deref() == Some(value)
    })
}

fn parse(text: &str) -> Vec<Binding> {
    let mut reader = Reader(text);
    let mut entries = Vec::new();
    while !reader.0.is_empty() {
        entries.push(reader.binding());
    }
    entries
}

impl Binding {
    /// The blank lines before it.
    fn gap(&self) -> &str {
        let blanks = self.text.len() - self.text.trim_start_matches(space).len();
        &self.text[..self.text[..blanks].rfind('\n').map_or(0, |at| at + 1)]
    }
}

impl Document {
    pub(super) fn new(text: &str) -> Self {
        Self {
            entries: parse(text),
        }
    }

    pub(super) fn values(&self) -> Values {
        self.values_in(&|name| std::env::var(name).ok())
    }

    /// The last assignment of a key wins. `${NAME}` is an earlier setting of the file, or else a
    /// variable of `process`.
    fn values_in(&self, process: &dyn Fn(&str) -> Option<String>) -> Values {
        let mut values = Values::default();
        let mut earlier: BTreeMap<&str, Option<String>> = BTreeMap::new();
        for entry in &self.entries {
            let Some(key) = &entry.key else { continue };
            let value = entry.value.as_deref().map(|value| {
                expand(value, &|name| match earlier.get(name) {
                    Some(value) => Some(value.clone().unwrap_or_default()),
                    None => process(name),
                })
            });
            match &value {
                Some(value) => values.set(key, value),
                None => values.0.retain(|(known, _)| known != key),
            }
            earlier.insert(key, value);
        }
        values
    }

    /// The same file with these settings given these values. Every other entry stays, also one whose name differs
    /// in case only. A file with an open quote is not edited: nobody knows what its writer meant to be the value.
    pub(super) fn with(&self, wanted: &[(&str, String)]) -> Result<String> {
        if self.entries.iter().any(|entry| entry.open) {
            return Err(OPEN.into());
        }
        let current = self.values();
        // A line that already says it stays as it is written.
        let updates: Vec<(&str, &str)> = wanted
            .iter()
            .map(|(name, value)| (*name, value.as_str()))
            .filter(|update| !current.iter().any(|known| known == *update))
            .collect();
        let mut written: Vec<&str> = Vec::new();
        let mut output = String::new();
        for entry in &self.entries {
            let name = entry.key.as_deref().unwrap_or_default();
            let Some((name, value)) = updates.iter().find(|(updated, _)| *updated == name) else {
                output.push_str(&entry.text);
                continue;
            };
            if written.contains(name) {
                output.push_str(entry.gap());
                continue;
            }
            let (prefix, key, tail) = (&entry.prefix, &entry.written, &entry.tail);
            output.push_str(&format!(
                "{prefix}{key}={}{tail}",
                encode(value).ok_or(UNWRITABLE)?
            ));
            written.push(name);
        }
        let mut output = output.trim_end().to_owned();
        let missing: Vec<_> = updates
            .iter()
            .filter(|(name, _)| !written.contains(name))
            .collect();
        if !missing.is_empty() && !output.is_empty() {
            output.push('\n');
        }
        for (name, value) in missing {
            if !output.is_empty() {
                output.push('\n');
            }
            output.push_str(&format!("{name}={}", encode(value).ok_or(UNWRITABLE)?));
        }
        output.push('\n');
        self.kept(&output, &updates)?;
        Ok(output)
    }

    /// Whether the new text reads as intended: an open quote somewhere above may take the lines
    /// written below it, and `${...}` cannot be written as itself.
    fn kept(&self, output: &str, updates: &[(&str, &str)]) -> Result<()> {
        let raw = |entries: &[Binding]| {
            let mut found = BTreeMap::new();
            for entry in entries {
                if let Some(name) = &entry.key
                    && !updates.iter().any(|(updated, _)| updated == name)
                {
                    found.insert(name.clone(), entry.value.clone());
                }
            }
            found
        };
        let new = Self::new(output);
        let values = new.values();
        if updates
            .iter()
            .any(|update| !values.iter().any(|known| known == *update))
        {
            return Err(UNWRITABLE.into());
        }
        if raw(&new.entries) != raw(&self.entries) {
            return Err(OPEN.into());
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const CASES: &str = include_str!("dotenv-cases.json");

    /// The same table as in yuki-extensions, whose yuki-setup has its own copy of this parser.
    fn cases(kind: &str) -> Vec<serde_json::Value> {
        let table: serde_json::Value = serde_json::from_str(CASES).unwrap();
        table[kind].as_array().unwrap().clone()
    }

    /// What python-dotenv 1.2.2's `dotenv_values` gives for the same text, name by name.
    #[test]
    fn a_file_reads_as_python_dotenv_reads_it() {
        let process = |name: &str| (name == "OUTSIDE").then(|| "process".to_owned());
        for case in cases("reads") {
            let values = Document::new(case[0].as_str().unwrap()).values_in(&process);
            let found: Vec<_> = values.iter().collect();
            assert_eq!(serde_json::json!(found), case[1], "{}", case[0]);
        }
    }

    #[test]
    fn an_edit_finds_the_setting_that_reading_finds() {
        for case in cases("edits") {
            let new = Document::new(case[0].as_str().unwrap()).with(&[("A", "9".to_owned())]);
            let new = new.unwrap();
            assert_eq!(new, case[1].as_str().unwrap(), "{}", case[0]);
            assert_eq!(Document::new(&new).values().get("A"), "9");
        }
    }

    #[test]
    fn a_written_value_reads_back_or_is_refused() {
        for value in cases("writes") {
            let value = value.as_str().unwrap();
            let new = Document::new("Z='z'\n")
                .with(&[("A", value.to_owned())])
                .unwrap();
            let values = Document::new(&new).values();
            assert_eq!((values.get("A"), values.get("Z")), (value, "z"), "{new}");
        }
        assert_eq!(encode("a$b").unwrap(), "'a$b'");
        let refused = |text: &str, value: &str| {
            let error = Document::new(text).with(&[("A", value.to_owned())]);
            error.err().unwrap().to_string()
        };
        assert_eq!(refused("", "private${X}word"), UNWRITABLE);
        for text in cases("open") {
            assert_eq!(refused(text.as_str().unwrap(), "two words"), OPEN, "{text}");
        }
    }
}
