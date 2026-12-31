//! People, their accounts and devices.
use super::{Import, Row, Stage, milliseconds};
use crate::Result;
use sqlx::SqliteConnection;
use std::collections::{BTreeMap, HashMap};

/// Where the Host keeps a platform's accounts. A QQ Bot adopted without `[qq]` is `qq`, the paired
/// apps are `personal`; any other platform is named by the plugin that serves it.
pub(super) fn namespace(platform: &str) -> &str {
    match platform {
        "app" => "personal",
        other => other,
    }
}

struct Account {
    id: String,
    platform: String,
    native: String,
    display_name: String,
}

/// Each person's one root. Merges that lead nowhere or in a circle name nobody, so they stop the import.
fn roots(rows: &[Row]) -> Result<HashMap<String, String>> {
    let parents: HashMap<String, Option<String>> = rows
        .iter()
        .map(|row| {
            (
                row.string("id"),
                row.text("merged_into_person_id").map(str::to_owned),
            )
        })
        .collect();
    let mut found = HashMap::new();
    for id in parents.keys() {
        let mut at = id;
        let mut steps = 0;
        while let Some(parent) = parents.get(at).ok_or_else(|| {
            crate::refused(format!(
                "person {id} was merged into {at}, who is not in data/yuki.db"
            ))
        })? {
            at = parent;
            steps += 1;
            if steps > parents.len() {
                return Err(crate::refused(format!(
                    "person {id} was merged into people who were merged into each other"
                )));
            }
        }
        found.insert(id.clone(), at.clone());
    }
    Ok(found)
}

impl Import {
    pub(super) async fn people(&mut self, db: &mut SqliteConnection) -> Result<()> {
        let rows = self.rows("persons", "ORDER BY created_at,id").await?;
        self.roots = roots(&rows)?;
        for row in &rows {
            let id = row.string("id");
            let root = self.roots[&id] == id;
            sqlx::query("INSERT INTO persons(id,name,enabled,admin) VALUES(?,?,?,?)")
                .bind(&id)
                .bind(row.string("display_name"))
                .bind(row.is("enabled"))
                .bind(root && row.is("is_superuser"))
                .execute(&mut *db)
                .await?;
            self.count("persons", "added");
        }
        for (person, root) in &self.roots {
            if person != root {
                sqlx::query("UPDATE persons SET current_root=? WHERE id=?")
                    .bind(root)
                    .bind(person)
                    .execute(&mut *db)
                    .await?;
            }
        }
        for row in self.rows("person_aliases", "ORDER BY id").await? {
            // The Host's earlier names are read everywhere, so a group's own name for somebody is not one.
            if row.text("canonical_space_id").is_some() {
                self.count("person_aliases", "left_out_belongs_to_one_group");
                continue;
            }
            let Some(name) = row.text("alias") else {
                continue;
            };
            sqlx::query("INSERT OR IGNORE INTO person_names SELECT id,?2 FROM persons WHERE id=?1 AND name<>?2")
                .bind(row.string("canonical_person_id"))
                .bind(name)
                .execute(&mut *db)
                .await?;
            self.count("person_aliases", "taken_over");
        }
        Ok(())
    }

    pub(super) async fn accounts(&mut self, db: &mut SqliteConnection) -> Result<()> {
        let mut history = BTreeMap::<String, Vec<Row>>::new();
        for row in self
            .rows(
                "account_assignments",
                "ORDER BY coalesce(started_at,first_seen_at),created_at,id",
            )
            .await?
        {
            history
                .entry(row.string("account_id"))
                .or_default()
                .push(row);
        }
        // One person's paired apps each had an account of their own. The Host has one per person,
        // named after the person, so the newest becomes that one and stays the app's conversation.
        let accounts = self.rows("accounts", "ORDER BY created_at,id").await?;
        let mut app = HashMap::new();
        for row in accounts
            .iter()
            .filter(|row| row.string("platform") == "app")
        {
            if let Some([only]) = history.get(&row.string("id")).map(Vec::as_slice)
                && only.string("status") == "active"
                && let Some(person) = only.text("person_id")
            {
                app.insert(person.to_owned(), row.string("id"));
            }
        }
        for row in accounts {
            let id = row.string("id");
            let Some(stages) = history.remove(&id) else {
                // What a forget leaves behind: a number that belongs to nobody.
                let platform = row.string("platform");
                let number = row.string("external_account_id");
                let number = crate::identity::native(&platform, &number).to_owned();
                self.abandoned.insert((platform, number));
                self.count("accounts", "left_out_belongs_to_nobody");
                continue;
            };
            let platform = row.string("platform");
            let one = stages[0]
                .text("person_id")
                .filter(|person| app.get(*person) == Some(&id));
            let account = Account {
                native: one.map_or_else(
                    || {
                        crate::identity::native(&platform, &row.string("external_account_id"))
                            .to_owned()
                    },
                    str::to_owned,
                ),
                display_name: row.string("display_name"),
                platform,
                id,
            };
            let taken: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM accounts WHERE platform=? AND namespace=? AND native=?)",
            )
            .bind(&account.platform)
            .bind(namespace(&account.platform))
            .bind(&account.native)
            .fetch_one(&mut *db)
            .await?;
            if taken {
                // One number spelt in two ways. Nothing says that both belong to the same person.
                self.leave(
                    "accounts",
                    "left_out_its_number_is_another_accounts",
                    &account.id,
                );
                continue;
            }
            sqlx::query("INSERT INTO accounts(id,platform,namespace,native) VALUES(?,?,?,?)")
                .bind(&account.id)
                .bind(&account.platform)
                .bind(namespace(&account.platform))
                .bind(&account.native)
                .execute(&mut *db)
                .await?;
            self.count("accounts", "added");
            let mut previous = None;
            for (index, stage) in stages.iter().enumerate() {
                // The one name an account has is the one it has now, so only who holds it now went by it.
                let name = (index + 1 == stages.len() && stage.string("status") != "ended")
                    .then_some(account.display_name.as_str());
                previous = self
                    .stage(db, &account, stage, name.unwrap_or_default(), previous)
                    .await?;
            }
        }
        Ok(())
    }

    /// One period in which an account belonged to somebody. Answers with the last one that ended.
    async fn stage(
        &mut self,
        db: &mut SqliteConnection,
        account: &Account,
        row: &Row,
        name: &str,
        previous: Option<String>,
    ) -> Result<Option<String>> {
        let id = row.string("id");
        let person = row.text("person_id").map(str::to_owned);
        if person.is_none() && row.string("kind") == "person" {
            self.leave("account_assignments", "left_out_owner_unknown", &id);
            return Ok(previous);
        }
        let seen = row
            .time("first_seen_at")
            .or(row.time("created_at"))
            .ok_or_else(|| crate::refused("account_assignments.first_seen_at cannot be read"))?;
        // The Host opens an app's account without a proven start, and finds it again only that way.
        let started = row
            .time("started_at")
            .filter(|_| account.platform != "app")
            .map(|at| at.min(seen));
        let begun = started.unwrap_or(seen);
        let status = row.string("status");
        let ended = (status == "ended").then(|| {
            row.time("ended_at")
                .or(row.time("last_seen_at"))
                .unwrap_or(begun)
                .max(begun + 1)
        });
        sqlx::query(
            "INSERT INTO assignments(id,account_id,original_person,kind,status,first_observed,started_at,ended_at,previous,ingest_eligible,display_name,end_unproven)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        )
        .bind(&id)
        .bind(&account.id)
        .bind(&person)
        .bind(if person.is_some() { "person" } else { "self" })
        .bind(&status)
        .bind(seen)
        .bind(started)
        .bind(ended)
        .bind(&previous)
        .bind(row.is("ingest_eligible") || !self.has("account_assignments", "ingest_eligible"))
        .bind(name)
        .bind(status == "ended" && row.time("ended_at").is_none())
        .execute(&mut *db)
        .await?;
        let mut states = vec![(begun, "active")];
        match (status.as_str(), ended) {
            ("disabled", _) => states.push((
                row.time("updated_at").unwrap_or(begun).max(begun + 1),
                "disabled",
            )),
            (_, Some(at)) => states.push((at, "ended")),
            _ => {}
        }
        for (at, state) in states {
            sqlx::query("INSERT INTO assignment_states(stage,at,status) VALUES(?,?,?)")
                .bind(&id)
                .bind(at)
                .bind(state)
                .execute(&mut *db)
                .await?;
        }
        self.count("account_assignments", "added");
        self.natives
            .insert(account.id.clone(), account.native.clone());
        self.numbers
            .entry((account.platform.clone(), account.native.clone()))
            .or_default()
            .push(id.clone());
        self.periods
            .entry(account.id.clone())
            .or_default()
            .push(id.clone());
        self.stages.insert(
            id.clone(),
            Stage {
                id: id.clone(),
                account: account.id.clone(),
                person,
                platform: account.platform.clone(),
                begun,
                ended,
            },
        );
        Ok(if ended.is_some() { Some(id) } else { previous })
    }

    /// The one of these periods a moment lies in, if it is whom it should be. All of them count for that: a
    /// moment in somebody else's, in two or in none stays open. Only when the row itself says who it was
    /// (`proven`) may the moment lie before their only period, because upstream writes an account down just
    /// after the message that showed it.
    pub(super) fn period(
        &self,
        candidates: &[String],
        at: i64,
        proven: bool,
        fits: impl Fn(&Stage) -> bool,
    ) -> Option<&Stage> {
        let all: Vec<_> = candidates
            .iter()
            .filter_map(|id| self.stages.get(id))
            .collect();
        let mut then = all
            .iter()
            .copied()
            .filter(|stage| stage.begun <= at && stage.ended.is_none_or(|ended| at < ended));
        match (then.next(), then.next()) {
            (Some(one), None) => Some(one).filter(|stage| fits(stage)),
            (None, _) if proven => {
                let mut theirs = all.iter().copied().filter(|stage| fits(stage));
                match (theirs.next(), theirs.next()) {
                    (Some(only), None) if at < only.begun => Some(only),
                    _ => None,
                }
            }
            _ => None,
        }
    }

    /// Paired devices. Their tokens are the same digests, so an app stays signed in.
    pub(super) async fn devices(&mut self, db: &mut SqliteConnection) -> Result<()> {
        for row in self
            .rows("client_devices", "ORDER BY created_at,id")
            .await?
        {
            let id = row.string("id");
            let person = row.string("person_id");
            if !self.roots.contains_key(&person) {
                self.leave("client_devices", "left_out_owner_unknown", &id);
                continue;
            }
            let purpose = row.text("purpose").unwrap_or("chat").to_owned();
            let entry: Option<String> = match purpose.as_str() {
                "chat" => {
                    let entry = sqlx::query_scalar(
                        "SELECT d.id FROM entries d JOIN assignments s ON s.id=d.actor_stage JOIN accounts a ON a.id=s.account_id
                         WHERE a.platform='app' AND s.original_person=? AND d.closed_at IS NULL
                         ORDER BY a.native=s.original_person DESC,d.id LIMIT 1",
                    )
                    .bind(&person)
                    .fetch_optional(&mut *db)
                    .await?;
                    if entry.is_none() {
                        self.leave("client_devices", "left_out_no_app_conversation", &id);
                        continue;
                    }
                    entry
                }
                "connector" => None,
                _ => {
                    self.leave("client_devices", "left_out_unknown_purpose", &id);
                    continue;
                }
            };
            sqlx::query("INSERT INTO device_origins(device_id,original_person) VALUES(?,?)")
                .bind(&id)
                .bind(&person)
                .execute(&mut *db)
                .await?;
            sqlx::query("INSERT INTO personal_devices(id,token_hash,purpose,label,created,revoked,entry) VALUES(?,?,?,?,?,?,?)")
                .bind(&id)
                .bind(row.string("token_hash"))
                .bind(&purpose)
                .bind(row.string("label"))
                .bind(row.time("created_at").unwrap_or_else(super::now) / 1000)
                .bind(
                    row.text("revoked_at")
                        .and_then(milliseconds)
                        .map(|at| at / 1000),
                )
                .bind(entry)
                .execute(&mut *db)
                .await?;
            self.count("client_devices", "added");
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn people(merged: &[(&str, Option<&str>)]) -> Vec<Row> {
        merged
            .iter()
            .map(
                |(id, into)| match json!({"id":id,"merged_into_person_id":into}) {
                    serde_json::Value::Object(row) => Row(row),
                    _ => unreachable!(),
                },
            )
            .collect()
    }

    #[test]
    fn merges_have_one_root_or_are_refused() {
        let found = roots(&people(&[("a", Some("b")), ("b", Some("c")), ("c", None)])).unwrap();
        assert!(found.values().all(|root| root == "c"));
        assert!(roots(&people(&[("a", Some("b")), ("b", Some("a"))])).is_err());
        assert!(roots(&people(&[("a", Some("gone"))])).is_err());
    }
}
