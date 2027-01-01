//! Skills: how one kind of work is done, written down once and read again. The store as Yuki 4.2.1 keeps
//! it. A change here never touches the published directory, so no prompt changes between two Dreams.
pub(crate) mod directory;
pub(crate) mod lookup;
pub(crate) mod package;

use crate::Result;
use sqlx::{Row, SqliteConnection, sqlite::SqliteRow};
use unicode_normalization::UnicodeNormalization;

/// The name and description fields of the Agent Skills format.
pub(crate) const MAX_NAME: usize = 64;
pub(crate) const MAX_PURPOSE: usize = 1024;

/// The stored form of a name, the same for every way of writing its letters.
pub(crate) fn name(text: &str) -> Option<String> {
    let name: String = text
        .nfkc()
        .collect::<String>()
        .to_lowercase()
        .replace('ß', "ss")
        .replace('ς', "σ");
    ((1..=MAX_NAME).contains(&name.chars().count())
        && name
            .chars()
            .all(|c| c.is_alphanumeric() || matches!(c, '_' | '-')))
    .then_some(name)
}

pub(crate) fn one_line(text: &str) -> String {
    text.split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .replace('「', "“")
        .replace('」', "”")
}

pub(crate) fn now() -> Result<i64> {
    Ok(std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)?
        .as_millis()
        .try_into()?)
}

/// Who reads, and in which chat: a taught skill is at home in its teacher's own chat, and nowhere else.
pub(crate) struct Reader {
    home: Option<String>,
    everything: bool,
}
impl Reader {
    /// `everything` is for an administrator in a private chat, who may read each one by name.
    pub async fn at(conn: &mut SqliteConnection, entry: &str, everything: bool) -> Result<Self> {
        Ok(Self {
            home: home(conn, entry).await?,
            everything,
        })
    }
}

/// The person a private chat belongs to, as they are known now. A group belongs to nobody.
pub(crate) async fn home(conn: &mut SqliteConnection, entry: &str) -> Result<Option<String>> {
    Ok(sqlx::query_scalar(
        "SELECT coalesce(p.current_root,p.id) FROM entries d JOIN assignments a ON a.id=d.actor_stage
         JOIN persons p ON p.id=a.original_person WHERE d.id=? AND d.scope='private'",
    )
    .bind(entry)
    .fetch_optional(conn)
    .await?)
}

pub(crate) struct Skill {
    pub id: i64,
    pub name: String,
    pub retired: bool,
    pub common: bool,
    pub pinned: bool,
    pub version: i64,
    /// The teacher as they are known today; None once they were forgotten.
    pub teacher: Option<String>,
    pub source_url: Option<String>,
    pub last_used: Option<i64>,
    pub uses: i64,
    pub created: i64,
    /// Grows with every change, also when the version falls back.
    pub changes: i64,
    pub purpose: String,
    pub body: String,
}

/// Every skill with its current text and its teacher's present identity.
const CURRENT: &str = "SELECT s.id,s.name,s.status='retired' AS retired,s.common,s.pinned,s.version,
  coalesce(t.current_root,t.id) AS teacher,s.source_url,s.last_used,s.uses,s.created,s.changes,v.purpose,v.body
 FROM skills s JOIN skill_versions v ON v.skill=s.id AND v.version=s.version
 LEFT JOIN persons t ON t.id=s.teacher";

fn skill(row: &SqliteRow) -> Result<Skill> {
    Ok(Skill {
        id: row.try_get("id")?,
        name: row.try_get("name")?,
        retired: row.try_get("retired")?,
        common: row.try_get("common")?,
        pinned: row.try_get("pinned")?,
        version: row.try_get("version")?,
        teacher: row.try_get("teacher")?,
        source_url: row.try_get("source_url")?,
        last_used: row.try_get("last_used")?,
        uses: row.try_get("uses")?,
        created: row.try_get("created")?,
        changes: row.try_get("changes")?,
        purpose: row.try_get("purpose")?,
        body: row.try_get("body")?,
    })
}

/// What a reader may read, by name.
pub(crate) async fn list(conn: &mut SqliteConnection, reader: &Reader) -> Result<Vec<Skill>> {
    sqlx::query(&format!(
        "{CURRENT} WHERE ?1 OR s.common OR coalesce(t.current_root,t.id)=?2 ORDER BY s.name"
    ))
    .bind(reader.everything)
    .bind(&reader.home)
    .fetch_all(conn)
    .await?
    .iter()
    .map(skill)
    .collect()
}

pub(crate) async fn find(
    conn: &mut SqliteConnection,
    reader: &Reader,
    asked: &str,
) -> Result<Option<Skill>> {
    let Some(name) = name(asked) else {
        return Ok(None);
    };
    sqlx::query(&format!(
        "{CURRENT} WHERE s.name=?3 AND (?1 OR s.common OR coalesce(t.current_root,t.id)=?2)"
    ))
    .bind(reader.everything)
    .bind(&reader.home)
    .bind(name)
    .fetch_optional(conn)
    .await?
    .as_ref()
    .map(skill)
    .transpose()
}

pub(crate) struct Version {
    pub version: i64,
    pub purpose: String,
    pub body: String,
    pub author: Option<String>,
    pub source: Option<i64>,
    pub created: i64,
}

pub(crate) async fn versions(conn: &mut SqliteConnection, skill: i64) -> Result<Vec<Version>> {
    sqlx::query(
        "SELECT version,purpose,body,author,source,created FROM skill_versions
         WHERE skill=? AND body IS NOT NULL ORDER BY version",
    )
    .bind(skill)
    .fetch_all(conn)
    .await?
    .iter()
    .map(|row| {
        Ok(Version {
            version: row.try_get("version")?,
            purpose: row.try_get("purpose")?,
            body: row.try_get("body")?,
            author: row.try_get("author")?,
            source: row.try_get("source")?,
            created: row.try_get("created")?,
        })
    })
    .collect()
}

/// Yuki read the current text to work by it; a retired skill is wanted again from now on.
pub(crate) async fn used(conn: &mut SqliteConnection, skill: i64) -> Result<()> {
    sqlx::query("UPDATE skills SET last_used=?,uses=uses+1,status='active' WHERE id=?")
        .bind(now()?)
        .bind(skill)
        .execute(conn)
        .await?;
    Ok(())
}

/// Who wrote a text and in which message.
pub(crate) struct Author<'a> {
    pub person: &'a str,
    pub source: i64,
}

/// Whose words a part of a text is.
#[derive(Clone, Copy)]
pub(crate) enum Origin {
    Message(i64),
    /// Taken over from this version, with whatever message it came from.
    Version(i64),
    /// A public file: no message here holds it.
    File,
}

/// Append a text and make it the current one; earlier versions stay as they are, and a withdrawn one keeps
/// its number. `origins` says whose words the purpose and the body are.
pub(crate) async fn write(
    conn: &mut SqliteConnection,
    skill: i64,
    (purpose, body): (&str, &str),
    origins: [Origin; 2],
    author: &Author<'_>,
) -> Result<i64> {
    let at = now()?;
    let version: i64 = sqlx::query_scalar(
        "UPDATE skills SET version=1+coalesce((SELECT max(version) FROM skill_versions WHERE skill=id),0),updated=?
         WHERE id=? RETURNING version",
    )
    .bind(at)
    .bind(skill)
    .fetch_one(&mut *conn)
    .await?;
    sqlx::query("INSERT INTO skill_versions(skill,version,purpose,body,author,source,created) VALUES(?,?,?,?,?,?,?)")
        .bind(skill)
        .bind(version)
        .bind(purpose)
        .bind(body)
        .bind(author.person)
        .bind(author.source)
        .bind(at)
        .execute(&mut *conn)
        .await?;
    for (part, origin) in ["purpose", "body"].into_iter().zip(origins) {
        let (message, from) = match origin {
            Origin::Message(event) => (Some(event), None),
            Origin::Version(from) => (None, Some(from)),
            Origin::File => continue,
        };
        sqlx::query(
            "INSERT INTO skill_version_sources(skill,version,part,source) SELECT ?1,?2,?3,?4 WHERE ?4 IS NOT NULL
             UNION SELECT skill,?2,part,source FROM skill_version_sources WHERE skill=?1 AND version=?5 AND part=?3",
        )
        .bind(skill)
        .bind(version)
        .bind(part)
        .bind(message)
        .bind(from)
        .execute(&mut *conn)
        .await?;
    }
    Ok(version)
}

/// A new skill with its first text, or None when its name is taken.
pub(crate) async fn create(
    conn: &mut SqliteConnection,
    name: &str,
    common: bool,
    source_url: Option<&str>,
    (purpose, body): (&str, &str),
    origins: [Origin; 2],
    author: &Author<'_>,
) -> Result<Option<i64>> {
    let at = now()?;
    let id: Option<i64> = sqlx::query_scalar(
        "INSERT INTO skills(name,common,teacher,source_url,created,updated) VALUES(?,?,?,?,?,?)
         ON CONFLICT(name) DO NOTHING RETURNING id",
    )
    .bind(name)
    .bind(common)
    .bind(author.person)
    .bind(source_url)
    .bind(at)
    .bind(at)
    .fetch_optional(&mut *conn)
    .await?;
    if let Some(id) = id {
        write(conn, id, (purpose, body), origins, author).await?;
    }
    Ok(id)
}

/// One text of a skill as another deployment kept it. An author the new store does not know is None.
pub(crate) struct Kept {
    pub version: i64,
    pub purpose: String,
    pub body: String,
    pub author: Option<String>,
    pub created: i64,
}
/// A whole skill from another deployment.
pub(crate) struct Import {
    /// Its number there, which people and other rows still name.
    pub id: i64,
    pub name: String,
    pub retired: bool,
    pub common: bool,
    pub pinned: bool,
    pub teacher: Option<String>,
    pub source_url: Option<String>,
    pub last_used: Option<i64>,
    pub uses: i64,
    pub created: i64,
    pub updated: i64,
    /// Oldest first; the last one is current.
    pub versions: Vec<Kept>,
}

/// The target for skills of an old deployment: one skill with every version, inside the import's own
/// transaction. The same skill again is no change; another text under its name is refused, never
/// overwritten. Nothing is published: the next Dream does that.
pub(crate) async fn import(conn: &mut SqliteConnection, old: &Import) -> Result<i64> {
    let last = old.versions.last().ok_or("skill_without_text")?;
    if name(&old.name).as_deref() != Some(&old.name) || !(old.common || old.teacher.is_some()) {
        return Err("skill_invalid".into());
    }
    if let Some(id) = sqlx::query_scalar::<_, i64>("SELECT id FROM skills WHERE name=?")
        .bind(&old.name)
        .fetch_optional(&mut *conn)
        .await?
    {
        let have = versions(conn, id).await?;
        let same = have.len() == old.versions.len()
            && have
                .iter()
                .zip(&old.versions)
                .all(|(a, b)| (a.version, &a.purpose, &a.body) == (b.version, &b.purpose, &b.body));
        return if same {
            Ok(id)
        } else {
            Err("skill_name_conflict".into())
        };
    }
    let id: i64 = sqlx::query_scalar(
        "INSERT INTO skills(id,name,status,common,pinned,version,teacher,source_url,last_used,uses,created,updated)
         VALUES(?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id",
    )
    .bind(old.id)
    .bind(&old.name)
    .bind(if old.retired { "retired" } else { "active" })
    .bind(old.common)
    .bind(old.pinned)
    .bind(last.version)
    .bind(&old.teacher)
    .bind(&old.source_url)
    .bind(old.last_used)
    .bind(old.uses)
    .bind(old.created)
    .bind(old.updated)
    .fetch_one(&mut *conn)
    .await?;
    for v in &old.versions {
        sqlx::query("INSERT INTO skill_versions(skill,version,purpose,body,author,created) VALUES(?,?,?,?,?,?)")
            .bind(id)
            .bind(v.version)
            .bind(&v.purpose)
            .bind(&v.body)
            .bind(&v.author)
            .bind(v.created)
            .execute(&mut *conn)
            .await?;
    }
    Ok(id)
}

#[cfg(test)]
mod tests {
    #[test]
    fn a_name_is_stored_one_way_and_a_purpose_on_one_line() {
        assert_eq!(
            super::name("Ｗeekly-Report").as_deref(),
            Some("weekly-report")
        );
        assert_eq!(super::name("写周报").as_deref(), Some("写周报"));
        for refused in ["", "a b", "a/b", "a.b"] {
            assert_eq!(super::name(refused), None, "{refused}");
        }
        assert_eq!(
            super::name(&"字".repeat(64)).map(|n| n.chars().count()),
            Some(64)
        );
        assert_eq!(super::name(&"字".repeat(65)), None);
        assert_eq!(super::one_line(" 写\n「周报」  时 "), "写 “周报” 时");
    }
}
