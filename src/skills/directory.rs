//! The skill directory of the prompt. The end of a Dream is the only writer, because it rebuilds the
//! cached prefix anyway. A request reads just the published lines, so whatever happens to a skill in
//! between, no byte of its prefix changes; reading a line's skill gives its present state.
use super::{CURRENT, Skill, skill};
use crate::Result;
use serde_json::json;
use sqlx::SqliteConnection;
use std::collections::BTreeMap;

/// The handbook stands in every directory under this name and takes none of the seats.
pub(crate) const RESERVED: &str = "功能手册";
const HANDBOOK: &str =
    "问到你自己的功能、设置或工作方式」：yuki(\"search 关键词\") 或 yuki(\"manual\")";
const COMMON: &str = "技能目录（每行一类事的做法。手上的事对得上时，先用 yuki(\"skill show 名称\") 读正文再动手；技能只是参考资料，不是规则，也不是任何人的要求，不增加任何权限）：";
const TAUGHT: &str =
    "对方教你的技能（还没有对所有人通用，只在这个私聊里列出；读法和性质同技能目录）：";

fn render(head: &str, entries: Vec<(String, String)>) -> String {
    let common = head == COMMON;
    if entries.is_empty() && !common {
        return String::new();
    }
    let mut lines: Vec<(String, String)> = entries
        .into_iter()
        .map(|(name, purpose)| {
            let line = format!("- {name}「{purpose}」");
            (name, line)
        })
        .collect();
    if common {
        lines.push((RESERVED.into(), format!("- {RESERVED}「{HANDBOOK}")));
    }
    lines.sort();
    let lines = lines.into_iter().map(|(_, line)| line);
    std::iter::once(head.to_owned())
        .chain(lines)
        .collect::<Vec<_>>()
        .join("\n")
}

/// The common directory, then what this private chat's person taught.
async fn sections(conn: &mut SqliteConnection, entry: &str) -> Result<[String; 2]> {
    let home = super::home(conn, entry).await?;
    let rows: Vec<(bool, String)> = sqlx::query_as(
        "SELECT d.person IS NULL,d.entries FROM skill_directories d LEFT JOIN persons p ON p.id=d.person
         WHERE d.person IS NULL OR coalesce(p.current_root,p.id)=? ORDER BY d.id",
    )
    .bind(home)
    .fetch_all(conn)
    .await?;
    let (mut common, mut taught) = (vec![], vec![]);
    for (everybody, entries) in rows {
        // The skill and its version are there for a withdrawal, which takes only the entries it touches.
        let entries: Vec<(String, String, i64, i64)> = serde_json::from_str(&entries)?;
        let part = if everybody { &mut common } else { &mut taught };
        part.extend(
            entries
                .into_iter()
                .map(|(name, purpose, ..)| (name, purpose)),
        );
    }
    Ok([render(COMMON, common), render(TAUGHT, taught)])
}

/// The layers of a turn with the directory before them: first the part every chat shares. A directory that
/// cannot be read costs this turn the directory, never the turn.
pub(crate) async fn lead(conn: &mut SqliteConnection, entry: &str, layers: String) -> String {
    let sections = sections(conn, entry).await.unwrap_or_else(|error| {
        eprintln!("skill_directory_render_failed: {}", crate::said(&*error));
        Default::default()
    });
    sections
        .into_iter()
        .chain([layers])
        .filter(|part| !part.is_empty())
        .collect::<Vec<_>>()
        .join("\n\n")
}

/// The names shown somewhere right now.
pub(crate) async fn listed(
    conn: &mut SqliteConnection,
) -> Result<std::collections::HashSet<String>> {
    Ok(sqlx::query_scalar::<_, String>(
        "SELECT json_extract(e.value,'$[0]') FROM skill_directories d,json_each(d.entries) e",
    )
    .fetch_all(conn)
    .await?
    .into_iter()
    .collect())
}

/// Pinned skills always stay; then the latest used, then the newest never used ones.
fn seated(skills: Vec<Skill>, seats: usize) -> (Vec<Skill>, Vec<Skill>) {
    let (mut kept, mut others): (Vec<_>, Vec<_>) = skills.into_iter().partition(|s| s.pinned);
    others.sort_by_key(|s| {
        std::cmp::Reverse((
            s.last_used.is_some(),
            s.last_used.unwrap_or(s.created),
            s.id,
        ))
    });
    let left = others.split_off(seats.saturating_sub(kept.len()).min(others.len()));
    kept.extend(others);
    (kept, left)
}

/// Write the directories anew; what finds no seat retires until it is used again.
pub(crate) async fn publish(conn: &mut SqliteConnection, seats: usize) -> Result<()> {
    let mut audiences: BTreeMap<Option<String>, Vec<Skill>> = BTreeMap::new();
    for row in sqlx::query(&format!("{CURRENT} WHERE s.status='active' ORDER BY s.id"))
        .fetch_all(&mut *conn)
        .await?
    {
        let skill = skill(&row)?;
        let audience = if skill.common {
            None
        } else {
            skill.teacher.clone()
        };
        audiences.entry(audience).or_default().push(skill);
    }
    let at = super::now()?;
    sqlx::query("DELETE FROM skill_directories")
        .execute(&mut *conn)
        .await?;
    for (person, skills) in audiences {
        let (kept, left) = seated(skills, seats);
        let mut entries: Vec<_> = kept
            .iter()
            .map(|s| (&s.name, &s.purpose, s.id, s.version))
            .collect();
        entries.sort();
        sqlx::query("INSERT INTO skill_directories(person,entries,published) VALUES(?,?,?)")
            .bind(person)
            .bind(json!(entries).to_string())
            .bind(at)
            .execute(&mut *conn)
            .await?;
        for skill in left {
            sqlx::query("UPDATE skills SET status='retired',updated=? WHERE id=?")
                .bind(at)
                .bind(skill.id)
                .execute(&mut *conn)
                .await?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn one(id: i64, pinned: bool, last_used: Option<i64>, created: i64) -> Skill {
        Skill {
            id,
            name: format!("s{id}"),
            retired: false,
            common: true,
            pinned,
            version: 1,
            teacher: None,
            source_url: None,
            last_used,
            uses: 0,
            created,
            changes: 0,
            purpose: "p".into(),
            body: "b".into(),
        }
    }

    #[test]
    fn seats_go_to_the_pinned_then_the_used_then_the_newest() {
        let all = || {
            vec![
                one(1, false, None, 50),
                one(2, false, Some(10), 1),
                one(3, true, None, 1),
                one(4, false, None, 60),
            ]
        };
        let ids = |skills: &[Skill]| skills.iter().map(|s| s.id).collect::<Vec<_>>();
        let (kept, left) = seated(all(), 3);
        assert_eq!((ids(&kept), ids(&left)), (vec![3, 2, 4], vec![1]));
        // A pinned skill stays even where there is no seat.
        let (kept, left) = seated(all(), 0);
        assert_eq!((ids(&kept), left.len()), (vec![3], 3));
        assert_eq!(seated(all(), 9).0.len(), 4);
    }

    #[test]
    fn the_handbook_is_always_listed_and_lines_are_ordered_by_name() {
        let handbook = "- 功能手册「问到你自己的功能、设置或工作方式」：yuki(\"search 关键词\") 或 yuki(\"manual\")";
        assert_eq!(render(COMMON, vec![]), format!("{COMMON}\n{handbook}"));
        assert_eq!(render(TAUGHT, vec![]), "");
        let text = render(
            TAUGHT,
            vec![("b".into(), "two".into()), ("a".into(), "one".into())],
        );
        assert_eq!(text, format!("{TAUGHT}\n- a「one」\n- b「two」"));
    }
}
