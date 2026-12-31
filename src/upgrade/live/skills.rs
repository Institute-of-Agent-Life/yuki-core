//! What Yuki was taught to do.
use super::{Import, Row, may_stay};
use crate::{
    Result,
    skills::{self, Kept},
};
use sqlx::SqliteConnection;

impl Import {
    /// A skill comes with every version whose origin may come. When the current one may not, or nobody
    /// here taught it, the whole skill stays behind: an older text is not what it was.
    pub(super) async fn skills(&mut self, db: &mut SqliteConnection) -> Result<()> {
        for row in self.rows("skills", "ORDER BY id").await? {
            let id = row.number("id").unwrap_or(0);
            let versions = self
                .rows(
                    "skill_versions",
                    &format!("WHERE skill_id={id} ORDER BY version"),
                )
                .await?;
            let current = versions
                .last()
                .is_some_and(|version| self.skill_version(version));
            let teacher = row.text("teacher_person_id").map(str::to_owned);
            let taught = match &teacher {
                Some(teacher) => self.roots.contains_key(teacher),
                None => row.is("common"),
            };
            if !current || !taught {
                self.leave("skills", "left_out_its_source_is_not_here", id);
                for _ in &versions {
                    self.count("skill_versions", "left_out_with_their_skill");
                }
                continue;
            }
            let time = |row: &Row, name: &str| row.time(name).unwrap_or_else(super::now);
            let mut kept = Vec::new();
            for version in &versions {
                if !self.skill_version(version) {
                    self.count("skill_versions", "left_out_their_source_is_not_here");
                    continue;
                }
                kept.push(Kept {
                    version: version.number("version").unwrap_or(1),
                    purpose: version.string("purpose"),
                    body: version.string("body"),
                    author: version.text("author_person_id").map(str::to_owned),
                    created: time(version, "created_at"),
                });
            }
            let whole = skills::Import {
                id,
                name: row.string("name"),
                retired: row.string("status") == "retired",
                common: row.is("common"),
                pinned: row.is("pinned"),
                teacher,
                source_url: row.text("source_url").map(str::to_owned),
                last_used: row.time("last_used_at"),
                uses: row.number("use_count").unwrap_or(0),
                created: time(&row, "created_at"),
                updated: time(&row, "updated_at"),
                versions: kept,
            };
            // Its name can be one the Host does not take. No other failure leaves half a skill unseen:
            // the whole import ends with it.
            match skills::import(db, &whole).await {
                Ok(_) => {
                    self.count("skills", "added");
                    for _ in &whole.versions {
                        self.count("skill_versions", "taken_over");
                    }
                }
                Err(error)
                    if ["skill_invalid", "skill_name_conflict"]
                        .contains(&error.to_string().as_str()) =>
                {
                    self.leave("skills", "left_out_its_name_is_not_usable_here", id);
                }
                Err(error) => return Err(error),
            }
        }
        Ok(())
    }

    fn skill_version(&self, version: &Row) -> bool {
        let source = version.number("source_event_id");
        let names = self.names(source.as_slice());
        let words = ["purpose", "body"].map(|name| version.string(name));
        words.iter().all(|words| may_stay(&names, words))
            && source.is_none_or(|event| self.said.contains_key(&event))
            && version
                .text("author_person_id")
                .is_none_or(|person| self.roots.contains_key(person))
    }
}
