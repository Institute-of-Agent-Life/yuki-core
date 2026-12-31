//! A public SKILL.md: read without executing, expanding or granting anything in it, and written again.
use super::{MAX_NAME, one_line};
use crate::{Result, store::Store, tools::contract::Refusal};
use regex::Regex;
use std::sync::LazyLock;

/// A skill is text to read; a link to anything larger is no SKILL.md.
const MAX_BYTES: usize = 1024 * 1024;

pub(crate) struct Package {
    pub source: String,
    pub text: String,
    pub name: String,
    pub purpose: String,
    pub body: String,
}

fn refused(message: impl Into<String>) -> Refusal {
    Refusal::new("usage", message)
}

/// Whether a query field of this name carries a credential.
fn credential(key: &str) -> bool {
    let key: String = key
        .to_lowercase()
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() { c } else { '_' })
        .collect();
    let key = key.trim_matches('_');
    [
        "key",
        "apikey",
        "token",
        "accesstoken",
        "secret",
        "password",
        "passwd",
        "pwd",
        "sig",
        "signature",
        "credential",
        "credentials",
        "auth",
        "authorization",
        "cookie",
        "session",
    ]
    .iter()
    .any(|word| key == *word || key.ends_with(&format!("_{word}")))
}

/// The link as it is shown, and the address its text is read from.
fn address(link: &str) -> std::result::Result<(String, String), Refusal> {
    let mut url =
        reqwest::Url::parse(link).map_err(|_| refused("请给 http 或 https 的公开链接。"))?;
    if !matches!(url.scheme(), "http" | "https") || url.host_str().is_none() {
        return Err(refused("请给 http 或 https 的公开链接。"));
    }
    if !url.username().is_empty()
        || url.password().is_some()
        || url
            .query_pairs()
            .any(|(key, value)| !value.is_empty() && credential(&key))
    {
        return Err(refused("请使用不带凭据的公开链接。"));
    }
    url.set_fragment(None);
    let source = url.to_string();
    if url.host_str() != Some("github.com") {
        return Ok((source.clone(), source));
    }
    // A GitHub folder or file as the site shows it. A raw address needs no rewriting.
    let parts: Vec<&str> = url
        .path()
        .trim_matches('/')
        .split('/')
        .filter(|part| !part.is_empty())
        .collect();
    let raw = match parts[..] {
        [owner, repository] => format!("{owner}/{repository}/HEAD/SKILL.md"),
        [owner, repository, "tree", ref path @ ..] if !path.is_empty() => {
            format!("{owner}/{repository}/{}/SKILL.md", path.join("/"))
        }
        [owner, repository, "blob", ref path @ ..] if !path.is_empty() => {
            format!("{owner}/{repository}/{}", path.join("/"))
        }
        _ => return Err(refused("请给 GitHub 的目录链接或 SKILL.md 文件链接。")),
    };
    Ok((source, format!("https://raw.githubusercontent.com/{raw}")))
}

/// Read one public SKILL.md. The address, redirect, time and size rules are those of every address the
/// core did not choose itself.
pub(crate) async fn download(store: &Store, link: &str) -> Result<Package> {
    let (source, raw) = address(link)?;
    let missing = || refused("没有取得公开的 UTF-8 文本，请核对 SKILL.md 链接。");
    let bytes = crate::media::drawings::fetch(store, &raw, |_| true)
        .await
        .map_err(|_| missing())?;
    if bytes.len() > MAX_BYTES {
        return Err(missing().into());
    }
    let text = String::from_utf8(bytes).map_err(|_| missing())?;
    let text = text.strip_prefix('\u{feff}').unwrap_or(&text);
    Ok(read(source, text.replace("\r\n", "\n"))?)
}

fn read(source: String, text: String) -> std::result::Result<Package, Refusal> {
    let shape = || refused("SKILL.md 应包含由 --- 分隔的 YAML 和 Markdown 正文。");
    let fence = |line: &str| {
        line.strip_prefix("---")
            .is_some_and(|rest| rest.chars().all(|c| matches!(c, ' ' | '\t')))
    };
    let (first, rest) = text.split_once('\n').ok_or_else(shape)?;
    if !fence(first) {
        return Err(shape());
    }
    let mut at = 0;
    let (header, body) = loop {
        let end = rest[at..].find('\n').ok_or_else(shape)?;
        if at > 0 && fence(&rest[at..at + end]) {
            break (&rest[..at], &rest[at + end + 1..]);
        }
        at += end + 1;
    };
    if body.trim().is_empty() {
        return Err(shape());
    }
    let (name, purpose) = fields(header)?;
    // Export supplies one final newline. Markdown indentation and blank lines are content.
    let body = body.strip_suffix('\n').unwrap_or(body).to_owned();
    Ok(Package {
        source,
        name,
        purpose,
        body,
        text,
    })
}

fn portable(name: &str) -> bool {
    name.split('-')
        .all(|part| !part.is_empty() && part.chars().all(char::is_alphanumeric))
}

/// What one top-level YAML value says: text, or something that is no text.
enum Scalar {
    Text(String),
    Other,
}

fn malformed() -> Refusal {
    refused("SKILL.md 开头的 YAML 格式不对。")
}

/// The name and the description of the header. Only these two are read; every other field is passed over.
fn fields(header: &str) -> std::result::Result<(String, String), Refusal> {
    let lines: Vec<&str> = header.lines().collect();
    let (mut name, mut purpose) = (None, None);
    let mut at = 0;
    while at < lines.len() {
        let line = lines[at];
        at += 1;
        if line.trim().is_empty() || line.trim_start().starts_with('#') {
            continue;
        }
        if line.starts_with([' ', '\t']) {
            return Err(malformed());
        }
        let (key, value) = match line.split_once(": ") {
            Some((key, value)) => (key, value),
            None => (line.trim_end().strip_suffix(':').ok_or_else(malformed)?, ""),
        };
        let from = at;
        // What belongs to a field is indented under it, or is a list at its own level.
        while at < lines.len()
            && (lines[at].trim().is_empty()
                || lines[at].starts_with([' ', '\t'])
                || lines[at].starts_with("- "))
        {
            at += 1;
        }
        let key = key.trim().trim_matches(['"', '\'']);
        if key == "name" {
            name = Some(scalar(value, &lines[from..at])?);
        } else if key == "description" {
            purpose = Some(scalar(value, &lines[from..at])?);
        }
    }
    if name.is_none() && purpose.is_none() {
        return Err(refused("SKILL.md 缺少名称和用途。"));
    }
    let name = match name {
        Some(Scalar::Text(name))
            if super::name(&name).as_deref() == Some(&name) && portable(&name) =>
        {
            name
        }
        _ => {
            return Err(refused(format!(
                "SKILL.md 的 name 要用小写文字、数字和单个连字符，最多 {MAX_NAME} 字。"
            )));
        }
    };
    match purpose {
        Some(Scalar::Text(purpose)) if !purpose.trim().is_empty() => Ok((name, one_line(&purpose))),
        _ => Err(refused("SKILL.md 缺少 description。")),
    }
}

fn scalar(first: &str, more: &[&str]) -> std::result::Result<Scalar, Refusal> {
    let first = first.trim();
    if let Some(style) = first.strip_prefix(['|', '>']) {
        let style = style.split(" #").next().unwrap_or("").trim();
        // One digit says how far the text is indented, one sign what becomes of its end.
        let (mut told, mut end) = (None, None);
        for c in style.chars() {
            let twice = match c {
                '1'..='9' => told.replace(c as usize - '0' as usize).is_some(),
                '+' | '-' => end.replace(c).is_some(),
                _ => true,
            };
            if twice {
                return Err(malformed());
            }
        }
        let folded = first.starts_with('>');
        let depth = |line: &str| line.len() - line.trim_start_matches(' ').len();
        let indent = told.unwrap_or_else(|| {
            more.iter()
                .find(|line| !line.trim().is_empty())
                .map_or(0, |line| depth(line))
        });
        let mut lines = Vec::new();
        // A comment further out than the text ends it; after one there are only comments.
        let mut ended = false;
        for line in more {
            let own = depth(line);
            let comment = line.trim_start().starts_with('#');
            if ended || own < indent && !line.trim().is_empty() {
                if !comment && !line.trim().is_empty() {
                    return Err(malformed());
                }
                ended = true;
                continue;
            }
            lines.push(&line[own.min(indent)..]);
        }
        // A purpose becomes one line and a name has none to fold, so blank runs need no more care.
        let mut text = lines.join(if folded { " " } else { "\n" });
        text.truncate(text.trim_end().len());
        if !style.contains('-') {
            text.push('\n');
        }
        return Ok(Scalar::Text(text));
    }
    let mut parts: Vec<&str> = vec![first];
    parts.extend(more.iter().map(|line| line.trim()));
    if first.starts_with(['"', '\'']) {
        return quoted(&parts.join(" ")).map(Scalar::Text);
    }
    if first.is_empty() && more.iter().any(|line| line.trim_start().starts_with("- "))
        || first.starts_with(['[', '{'])
    {
        return Ok(Scalar::Other);
    }
    let mut words = Vec::new();
    for part in parts.iter().filter(|part| !part.is_empty()) {
        if part.starts_with('#') {
            break;
        }
        let kept = part.split(" #").next().unwrap_or("").trim_end();
        words.push(kept);
        if kept.len() < part.len() {
            break;
        }
    }
    let text = words.join(" ");
    if text.starts_with(['&', '*', '!', '%', '@', '`', ',', ']', '}', '#'])
        || ["- ", "? ", ": "].iter().any(|mark| text.starts_with(mark))
        || text.contains(": ")
        || text.ends_with(':')
    {
        return Err(malformed());
    }
    Ok(if typed(&text) {
        Scalar::Other
    } else {
        Scalar::Text(text)
    })
}

/// Whether YAML reads this plain word as null, a truth value, a number or a date.
fn typed(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    if matches!(
        lower.as_str(),
        "" | "~"
            | "null"
            | "true"
            | "false"
            | "yes"
            | "no"
            | "on"
            | "off"
            | ".inf"
            | "-.inf"
            | "+.inf"
            | ".nan"
    ) {
        return true;
    }
    static NUMBER: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(concat!(
            r"^(?:[-+]?(?:0b[01_]+|0x[0-9a-f_]+|[0-9][0-9_]*(?:\.[0-9_]*)?(?:e[-+]?[0-9]+)?",
            r"|\.[0-9_]+(?:e[-+]?[0-9]+)?|[0-9][0-9_]*(?::[0-5]?[0-9])+(?:\.[0-9_]*)?)",
            r"|[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}(?:[t \t].*)?)$"
        ))
        .expect("fixed YAML number")
    });
    NUMBER.is_match(&lower)
}

fn quoted(text: &str) -> std::result::Result<String, Refusal> {
    let mut chars = text.chars();
    let mark = chars.next().ok_or_else(malformed)?;
    let mut out = String::new();
    loop {
        let c = chars.next().ok_or_else(malformed)?;
        if c == mark {
            if mark == '\'' && chars.as_str().starts_with('\'') {
                chars.next();
                out.push('\'');
                continue;
            }
            break;
        }
        if c != '\\' || mark == '\'' {
            out.push(c);
            continue;
        }
        let decoded = match chars.next() {
            Some('n') => Some('\n'),
            Some('t') => Some('\t'),
            Some('r') => Some('\r'),
            Some('0') => Some('\0'),
            Some(c @ ('"' | '\\' | '/' | ' ')) => Some(c),
            Some('x') => hex(&mut chars, 2),
            Some('u') => hex(&mut chars, 4),
            Some('U') => hex(&mut chars, 8),
            _ => None,
        };
        out.push(decoded.ok_or_else(malformed)?);
    }
    let rest = chars.as_str().trim_start();
    if rest.is_empty() || rest.starts_with('#') {
        Ok(out)
    } else {
        Err(malformed())
    }
}

fn hex(chars: &mut std::str::Chars<'_>, digits: usize) -> Option<char> {
    let code: String = chars.by_ref().take(digits).collect();
    if code.len() != digits {
        return None;
    }
    char::from_u32(u32::from_str_radix(&code, 16).ok()?)
}

/// A value YAML reads back as exactly this one line of text.
fn written(text: &str) -> String {
    let plain = !text.is_empty()
        && text.trim() == text
        && !text.starts_with([
            '-', '?', ':', ',', '[', ']', '{', '}', '#', '&', '*', '!', '|', '>', '\'', '"', '%',
            '@', '`', '=', '<',
        ])
        && !text.contains(": ")
        && !text.contains(" #")
        && !text.ends_with(':')
        && !text.chars().any(char::is_control)
        && !typed(text);
    if plain {
        text.into()
    } else {
        serde_json::Value::from(text).to_string()
    }
}

/// A self-contained text skill, including only the two supported fields.
pub(crate) fn export(name: &str, purpose: &str, body: &str) -> String {
    let mut name = name.to_owned();
    if !portable(&name) {
        name = name
            .split(['-', '_'])
            .filter(|part| !part.is_empty())
            .collect::<Vec<_>>()
            .join("-");
        if name.is_empty() {
            name = "skill".into();
        }
    }
    format!(
        "---\nname: {}\ndescription: {}\n---\n{body}\n",
        written(&name),
        written(purpose)
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn file(header: &str) -> std::result::Result<Package, String> {
        read(
            "https://example.org/SKILL.md".into(),
            format!("---\n{header}\n---\n# Do\n\n    keep\n"),
        )
        .map_err(|e| e.message)
    }

    #[test]
    fn a_header_is_read_as_yaml_and_the_body_stays_as_it_is() {
        for (written, meant) in [
            ("description: once a week", "once a week"),
            ("description: once a\n  week # note", "once a week"),
            (
                "description: \"once: a \\\"week\\\" \\u5468\"",
                "once: a \"week\" 周",
            ),
            ("description: 'it''s weekly'", "it's weekly"),
            ("description: >-\n  once a\n  week", "once a week"),
            (
                "description: |\n  once a\n  week\nmetadata:\n  a: 1",
                "once a week",
            ),
            ("description: |2-\n    once a\n  week", "once a week"),
            ("description: >-2\n    每周\n\n  总结", "每周 总结"),
            (
                "description: |2-\n  # once\n  a week # kept\n # note\n    # more\n\nmetadata: x",
                "# once a week # kept",
            ),
            ("description: >1 # note\n   每周\n 总结时", "每周 总结时"),
        ] {
            let found = file(&format!("name: weekly-report\n{written}")).unwrap();
            assert_eq!(
                (found.name.as_str(), found.purpose.as_str()),
                ("weekly-report", meant)
            );
            assert_eq!(found.body, "# Do\n\n    keep");
        }
    }

    #[test]
    fn a_file_without_a_usable_header_is_refused() {
        for header in [
            "name: weekly",
            "description: only",
            "name: Weekly\ndescription: x",
            "name: a--b\ndescription: x",
            "name: a_b\ndescription: x",
            "name: 123\ndescription: x",
            "name: weekly\ndescription: 2026-01-01",
            "name: weekly\ndescription: [a, b]",
            "name: weekly\ndescription: a: b",
            "name: weekly\ndescription: \"open",
            "name: weekly\ndescription: |0\n  text",
            "name: weekly\ndescription: |\n  text\n # note\n  text",
            "name: weekly\ndescription: |22\n  text",
            "name: weekly\ndescription: |3\n  text",
            "name: weekly\ndescription: |\n    text\n  less",
            "just words",
        ] {
            assert!(file(header).is_err(), "{header}");
        }
        for text in [
            "",
            "# no header\n",
            "---\nname: a\n",
            "---\nname: a\ndescription: b\n---\n \n",
        ] {
            assert!(read(String::new(), text.into()).is_err(), "{text}");
        }
    }

    #[test]
    fn an_exported_skill_reads_back_the_same() {
        for purpose in [
            "每周总结时",
            "a: b # c",
            "- list",
            "yes",
            "2026-01-01",
            "says \"hi\"",
            "it's",
        ] {
            let text = export("写周报", purpose, "1. one\n\n  two");
            let found = read(String::new(), text).unwrap();
            assert_eq!(
                (
                    found.name.as_str(),
                    found.purpose.as_str(),
                    found.body.as_str()
                ),
                ("写周报", purpose, "1. one\n\n  two")
            );
        }
        assert!(export("a_b", "x", "y").starts_with("---\nname: a-b\n"));
        assert!(export("__", "x", "y").starts_with("---\nname: skill\n"));
    }

    #[test]
    fn a_link_names_a_public_text_and_no_credential() {
        let raw = |link: &str| address(link).map(|(_, raw)| raw).map_err(|e| e.message);
        let base = "https://raw.githubusercontent.com/o/r/";
        for (link, path) in [
            ("https://github.com/o/r", "HEAD/SKILL.md"),
            (
                "https://github.com/o/r/tree/main/skills/a/",
                "main/skills/a/SKILL.md",
            ),
            (
                "https://github.com/o/r/blob/main/a/SKILL.md",
                "main/a/SKILL.md",
            ),
        ] {
            assert_eq!(raw(link).unwrap(), format!("{base}{path}"));
        }
        assert_eq!(
            raw("https://example.org/a#b").unwrap(),
            "https://example.org/a"
        );
        for link in [
            "file:///etc/passwd",
            "https://user:pass@example.org/a",
            "https://example.org/a?access_token=x",
            "https://example.org/a?X-Amz-Signature=x",
            "https://github.com/o",
            "https://github.com/o/r/issues/1",
        ] {
            assert!(raw(link).is_err(), "{link}");
        }
    }
}
