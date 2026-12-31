//! The management commands a chat message may name, as Yuki 4.2.1 declares them.
use serde::Deserialize;
use std::sync::LazyLock;

pub(super) const LEGEND: &str =
    "无标记：所有人可用。° 只能看或改自己的，别人的要管理员。* 只限管理员。";

#[derive(Clone, Copy, Debug, Default, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(super) enum Who {
    Everyone,
    /// The person's own things; another person's need an administrator.
    #[serde(rename = "self")]
    Own,
    #[default]
    Superuser,
}

#[cfg_attr(test, derive(Debug))]
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Command {
    #[serde(default)]
    pub name: String,
    pub summary: String,
    #[serde(default)]
    pub arguments: String,
    #[serde(default)]
    pub example: String,
    #[serde(default)]
    pub details: String,
    #[serde(default)]
    pub who: Who,
    #[serde(default)]
    pub changes: bool,
    #[serde(default)]
    pub private: bool,
    #[serde(default)]
    pub irreversible: bool,
    #[serde(default)]
    pub message_only: bool,
    #[serde(default)]
    pub example_message: String,
    /// Main runs it between two turns, so Yuki cannot run it inside one: only its sender's own line does.
    #[serde(skip)]
    pub typed: bool,
}

#[cfg_attr(test, derive(Debug))]
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Family {
    pub name: String,
    pub summary: String,
    pub commands: Vec<Command>,
    #[serde(default)]
    pub keywords: Vec<String>,
    #[serde(default)]
    pub groups: Vec<(String, String)>,
    /// `group <target> enable` names the target before the action.
    #[serde(default)]
    pub target_first: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Catalog {
    families: Vec<Family>,
}

static CATALOG: LazyLock<Catalog> = LazyLock::new(|| {
    let mut catalog: Catalog =
        serde_json::from_str(include_str!("../../protocol/admin/chat-commands.json"))
            .expect("fixed chat command catalogue");
    // Upstream's catalogue says that it costs money. Here its sender also confirms it.
    for family in catalog.families.iter_mut().filter(|f| f.name == "memory") {
        for command in &mut family.commands {
            command.irreversible |= command.name == "embedding rebuild";
        }
    }
    for family in catalog.families.iter_mut().filter(|f| f.name == "session") {
        for command in &mut family.commands {
            command.typed = matches!(command.name.as_str(), "new" | "compact");
        }
    }
    catalog
});

pub(super) fn families() -> &'static [Family] {
    &CATALOG.families
}

/// The first word and what follows it.
pub(super) fn word(text: &str) -> (&str, &str) {
    let text = text.trim();
    text.split_once(char::is_whitespace)
        .map(|(first, rest)| (first, rest.trim()))
        .unwrap_or((text, ""))
}

/// A command found in a line, with everything after its name.
#[cfg_attr(test, derive(Debug))]
#[derive(Clone)]
pub(super) struct Found {
    pub family: &'static Family,
    pub command: &'static Command,
    pub rest: String,
}
impl Found {
    pub fn title(&self) -> String {
        title(self.family, self.command)
    }
}

fn title(family: &Family, command: &Command) -> String {
    if command.name.is_empty() {
        family.name.clone()
    } else {
        format!("{} {}", family.name, command.name)
    }
}

fn mark(command: &Command) -> &'static str {
    match command.who {
        Who::Everyone => "",
        Who::Own => "°",
        Who::Superuser => "*",
    }
}

pub(super) fn usage(prefix: &str, family: &Family, command: &Command) -> String {
    let written = if family.target_first {
        format!("{} {} {}", family.name, command.arguments, command.name)
    } else {
        format!("{} {}", title(family, command), command.arguments)
    };
    format!("用法：{prefix}{}", written.trim())
}

pub(super) fn family(name: &str) -> Option<&'static Family> {
    families()
        .iter()
        .find(|f| f.name.eq_ignore_ascii_case(name))
}

/// Find the command a line names, or say what is wrong with the line.
pub(super) fn parse(line: &str) -> Result<Found, String> {
    let (first, given) = word(line);
    if first.is_empty() {
        return Err("没有写命令。用 help 看有哪些领域。".into());
    }
    let Some(family) = family(first) else {
        let shown: String = first.chars().take(40).collect();
        return Err(format!(
            "没有“{shown}”这个领域。用 search <词> 按意思找，或用 help 看目录。"
        ));
    };
    let reordered = family.target_first.then(|| {
        let (target, action) = word(given);
        format!("{action} {target}")
    });
    let rest = reordered.as_deref().unwrap_or(given).trim();
    let named = |name: &str| {
        family
            .commands
            .iter()
            .find(|c| !c.name.is_empty() && c.name.eq_ignore_ascii_case(name))
    };
    let (one, after_one) = word(rest);
    let (two, after_two) = word(after_one);
    let found = named(&format!("{one} {two}"))
        .map(|c| (c, after_two))
        .or_else(|| named(one).map(|c| (c, after_one)));
    if let Some((command, rest)) = found {
        return Ok(Found {
            family,
            command,
            rest: rest.to_owned(),
        });
    }
    // `status`, `trace 12`: the family itself is the command, and the rest are its arguments.
    if let Some(command) = family.commands.iter().find(|c| c.name.is_empty()) {
        return Ok(Found {
            family,
            command,
            rest: rest.to_owned(),
        });
    }
    if one.is_empty()
        && let Some(command) = named("list")
    {
        return Ok(Found {
            family,
            command,
            rest: String::new(),
        });
    }
    // `operation <编号>` reads the operation.
    if family.name == "operation" && !one.is_empty() && two.is_empty() {
        return Ok(Found {
            family,
            command: named("show").expect("operation show"),
            rest: one.to_owned(),
        });
    }
    if one.is_empty() {
        return Err(format!(
            "{0} 后面要写操作。用 help {0} 看全部操作，或用 search <词> 按意思找。",
            family.name
        ));
    }
    let shown: String = one.chars().take(40).collect();
    Err(format!(
        "{0} 没有“{shown}”。用 help {0} 看全部操作，或用 search <词> 按意思找。",
        family.name
    ))
}

fn directory() -> String {
    let mut lines: Vec<_> = families()
        .iter()
        .map(|f| format!("{}：{}", f.name, f.summary))
        .collect();
    lines.push("help <领域>：看该领域的命令。search <词>：按意思找命令。".into());
    lines.join("\n")
}

fn group_help(family: &Family, first: &str) -> Option<String> {
    let lines: Vec<_> = family
        .commands
        .iter()
        .filter(|c| word(&c.name).0.eq_ignore_ascii_case(first) && c.name.contains(' '))
        .map(|c| line(family, c))
        .collect();
    (!lines.is_empty()).then(|| format!("{}\n{LEGEND}", lines.join("\n")))
}

fn line(family: &Family, command: &Command) -> String {
    let written = if family.target_first {
        format!("{} {}", command.arguments, command.name)
    } else {
        format!("{} {}", command.name, command.arguments)
    };
    let written = written.trim();
    let shown = if written.is_empty() {
        &family.name
    } else {
        written
    };
    format!("{shown}{}：{}", mark(command), command.summary)
}

fn family_help(family: &Family) -> String {
    let mut lines = vec![format!("{}：{}", family.name, family.summary)];
    for command in &family.commands {
        let first = word(&command.name).0;
        if command.name.contains(' ') && family.groups.iter().any(|(name, _)| name == first) {
            continue;
        }
        lines.push(line(family, command));
    }
    for (name, summary) in &family.groups {
        lines.push(format!(
            "{name} …：{summary}（help {} {name}）",
            family.name
        ));
    }
    lines.push(LEGEND.into());
    lines.join("\n")
}

fn command_help(prefix: &str, family: &Family, command: &Command) -> String {
    let mut lines = vec![
        format!("{}：{}", title(family, command), command.summary),
        usage(prefix, family, command),
    ];
    if !command.example.is_empty() {
        lines.push(format!("例子：{prefix}{}", command.example));
    }
    if !command.example_message.is_empty() {
        lines.push(command.example_message.clone());
    }
    if !command.details.is_empty() {
        lines.push(command.details.clone());
    }
    let who = match command.who {
        Who::Everyone => "所有人",
        Who::Own => "本人（查看或修改别人的要超级管理员）",
        Who::Superuser => "超级管理员",
    };
    lines.push(format!(
        "谁能用：{who}；{}。",
        if command.changes {
            "会修改"
        } else {
            "只读"
        }
    ));
    if command.private {
        lines.push("结果含私人内容，只在私聊里返回。".into());
    }
    if command.irreversible {
        lines.push("不能撤回：第一次只说明影响，本人在下一条消息里确认后才执行。".into());
    }
    if command.typed {
        lines.push(format!(
            "只在本人直接发 /ai {} 时执行，Yuki 不能代发。",
            command.name
        ));
    }
    if command.message_only {
        lines.push("需本人当轮发消息要求，定时任务不能执行。".into());
    }
    lines.join("\n")
}

pub(super) fn help(prefix: &str, about: &str) -> String {
    let (first, rest) = word(about);
    if first.is_empty() {
        return directory();
    }
    let Some(found) = family(first) else {
        return parse(about).err().unwrap_or_else(directory);
    };
    if rest.is_empty() {
        return family_help(found);
    }
    if let Some(command) = found
        .commands
        .iter()
        .find(|c| c.name.eq_ignore_ascii_case(rest))
    {
        return command_help(prefix, found, command);
    }
    if let Some(text) = group_help(found, rest) {
        return text;
    }
    match parse(about) {
        Ok(hit) => command_help(prefix, hit.family, hit.command),
        Err(text) => text,
    }
}

/// Commands whose name, summary or keywords hold every word asked for.
pub(super) fn search(asked: &str) -> String {
    let wanted: Vec<String> = asked.split_whitespace().map(str::to_lowercase).collect();
    if wanted.is_empty() {
        return "用法：search <词>".into();
    }
    let mut lines = Vec::new();
    for family in families() {
        for command in &family.commands {
            let text = format!(
                "{} {} {} {} {}",
                title(family, command),
                family.summary,
                command.summary,
                command.details,
                family.keywords.join(" ")
            )
            .to_lowercase();
            if wanted.iter().all(|w| text.contains(w.as_str())) {
                lines.push(format!(
                    "{}{}：{}",
                    title(family, command),
                    mark(command),
                    command.summary
                ));
            }
        }
    }
    if lines.is_empty() {
        return "没有找到相关命令。用 help 看目录。".into();
    }
    lines.truncate(20);
    lines.join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_catalogue_is_whole_and_every_name_finds_itself() {
        assert_eq!(families().len(), 32);
        assert_eq!(
            families().iter().map(|f| f.commands.len()).sum::<usize>(),
            201
        );
        for family in families() {
            for command in &family.commands {
                let line = if family.target_first {
                    format!("{} current {}", family.name, command.name)
                } else {
                    title(family, command)
                };
                let found = parse(&line).expect("named command");
                assert!(std::ptr::eq(found.command, command), "{line}");
            }
        }
    }

    #[test]
    fn a_line_keeps_the_text_after_its_command() {
        let found = parse("memory profile show private").unwrap();
        assert_eq!(
            (found.title().as_str(), found.rest.as_str()),
            ("memory profile show", "private")
        );
        let found = parse("group current disable").unwrap();
        assert_eq!(
            (found.title().as_str(), found.rest.as_str()),
            ("group disable", "current")
        );
        assert_eq!(parse("work").unwrap().title(), "work list");
        assert!(parse("nothing here").is_err());
        assert!(parse("person fly").is_err());
    }
}
