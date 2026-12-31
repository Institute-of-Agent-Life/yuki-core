//! People, their accounts and devices.
use super::{Import, Stage, Step, milliseconds};
use crate::Result;
use serde_json::json;
use sqlx::SqliteConnection;
use std::collections::{BTreeMap, BTreeSet, HashMap};

/// Where the Host keeps a platform's accounts. A QQ Bot adopted without `[qq]` is `qq`, the paired
/// apps are `personal`; any other platform is named by the plugin that serves it.
pub(super) fn namespace(platform: &str) -> &str {
    match platform {
        "app" => "personal",
        other => other,
    }
}

struct Account {
    platform: String,
    native: String,
}

impl Import {
    pub(super) async fn people(&mut self, db: &mut SqliteConnection) -> Result<()> {
        let rows = self.rows("persons", "ORDER BY created_at,id").await?;
        let parent: HashMap<String, String> = rows
            .iter()
            .filter_map(|row| Some((row.string("id"), row.text("merged_into_person_id")?.into())))
            .collect();
        let root = |id: &str| {
            let mut at = id;
            for _ in 0..=parent.len() {
                match parent.get(at) {
                    Some(next) => at = next,
                    None => break,
                }
            }
            at.to_owned()
        };
        let mut families = BTreeMap::<String, Vec<String>>::new();
        for row in &rows {
            let id = row.string("id");
            families.entry(root(&id)).or_default().push(id);
        }
        let forgotten: BTreeSet<String> = sqlx::query_scalar("SELECT person FROM forgotten_people")
            .fetch_all(&mut *db)
            .await?
            .into_iter()
            .collect();
        let aliases = self.met_twice(db, &families).await?;
        for row in &rows {
            let id = row.string("id");
            let target = match self.known.get(&("persons", id.clone())) {
                Some(known) => known.target.clone(),
                None => aliases.get(&id).cloned().unwrap_or_else(|| id.clone()),
            };
            self.persons.insert(id, target);
        }
        for family in families.values() {
            if family
                .iter()
                .any(|id| forgotten.contains(&self.persons[id]))
            {
                self.withheld.extend(family.iter().cloned());
            }
        }
        let mut merged = Vec::new();
        for row in &rows {
            let id = row.string("id");
            if self.withheld.contains(&id) {
                // Not named in the report: that would be a trace.
                self.count("persons", "withheld_forgotten_here");
                continue;
            }
            let target = self.persons[&id].clone();
            let top = Some(self.persons[&root(&id)].clone()).filter(|top| *top != target);
            let name = row.string("display_name");
            let admin = top.is_none() && row.is("is_superuser");
            let given = json!([name, row.is("enabled"), admin, top]);
            let step = self
                .step(db, "persons", &id, &given, || format!("person {target}"))
                .await?;
            match step {
                Step::Insert if aliases.contains_key(&id) => {
                    self.count("persons", "already_here_through_their_account");
                }
                Step::Insert => {
                    sqlx::query("INSERT INTO persons(id,name,enabled,admin) VALUES(?,?,?,?)")
                        .bind(&target)
                        .bind(&name)
                        .bind(row.is("enabled"))
                        .bind(admin)
                        .execute(&mut *db)
                        .await?;
                    self.count("persons", "added");
                }
                Step::Follow(_) => {
                    sqlx::query("UPDATE persons SET name=?1,enabled=?2,admin=?3,revision=revision+1 WHERE id=?4")
                        .bind(&name)
                        .bind(row.is("enabled"))
                        .bind(admin)
                        .bind(&target)
                        .execute(&mut *db)
                        .await?;
                    self.count("persons", "updated");
                }
                Step::Keep(_) => {
                    self.count("persons", "unchanged");
                    continue;
                }
                Step::Gone => {
                    self.count("persons", "erased_here");
                    continue;
                }
            }
            merged.push((target.clone(), top));
            self.remember("persons", &id, &target, &given);
        }
        for (person, top) in merged {
            sqlx::query(
                "UPDATE persons SET current_root=?1 WHERE id=?2 AND current_root IS NOT ?1",
            )
            .bind(&top)
            .bind(&person)
            .execute(&mut *db)
            .await?;
        }
        for row in self.rows("person_aliases", "ORDER BY id").await? {
            let person = row.string("canonical_person_id");
            if self.withheld.contains(&person) {
                self.count("person_aliases", "withheld_forgotten_here");
                continue;
            }
            // The Host's earlier names are read everywhere, so a group's own name for somebody is not one.
            if row.text("canonical_space_id").is_some() {
                self.count("person_aliases", "left_out_belongs_to_one_group");
                continue;
            }
            let (Some(person), Some(name)) = (self.persons.get(&person), row.text("alias")) else {
                continue;
            };
            sqlx::query("INSERT OR IGNORE INTO person_names SELECT id,?2 FROM persons WHERE id=?1 AND name<>?2")
                .bind(person)
                .bind(name)
                .execute(&mut *db)
                .await?;
            self.count("person_aliases", "taken_over");
        }
        Ok(())
    }

    /// People both images met on their own: a new source person whose only account already belongs to
    /// somebody here who has no other. The account says it is the same one.
    async fn met_twice(
        &mut self,
        db: &mut SqliteConnection,
        families: &BTreeMap<String, Vec<String>>,
    ) -> Result<HashMap<String, String>> {
        let mut aliases = HashMap::new();
        if self.fresh {
            return Ok(aliases);
        }
        let mut accounts = HashMap::new();
        for row in self.rows("accounts", "").await? {
            accounts.insert(
                row.string("id"),
                (row.string("platform"), row.string("external_account_id")),
            );
        }
        let mut owned = BTreeMap::<String, BTreeSet<String>>::new();
        for row in self
            .rows("account_assignments", "WHERE kind='person'")
            .await?
        {
            owned
                .entry(row.string("person_id"))
                .or_default()
                .insert(row.string("account_id"));
        }
        let taken: BTreeSet<String> = self
            .known
            .iter()
            .filter(|((domain, _), _)| *domain == "persons")
            .map(|(_, known)| known.target.clone())
            .collect();
        for (person, held) in &owned {
            if self.known.contains_key(&("persons", person.clone())) {
                continue;
            }
            let mut here = BTreeSet::new();
            for account in held {
                let Some((platform, native)) = accounts.get(account) else {
                    continue;
                };
                let owners: Vec<String> = sqlx::query_scalar(
                    "SELECT DISTINCT s.original_person FROM assignments s JOIN accounts a ON a.id=s.account_id
                     WHERE a.platform=? AND a.namespace=? AND a.native=? AND s.status<>'ended' AND s.original_person IS NOT NULL
                     AND s.id NOT IN(SELECT target FROM upgrade_rows WHERE domain='account_assignments')",
                )
                .bind(platform)
                .bind(namespace(platform))
                .bind(native)
                .fetch_all(&mut *db)
                .await?;
                here.extend(owners);
            }
            let Some(owner) = here.iter().next() else {
                continue;
            };
            let single: bool = sqlx::query_scalar(
                "SELECT (SELECT count(*) FROM persons WHERE coalesce(current_root,id)=(SELECT coalesce(current_root,id) FROM persons WHERE id=?1))=1
                 AND (SELECT count(DISTINCT account_id) FROM assignments WHERE original_person=?1)=1",
            )
            .bind(owner)
            .fetch_one(&mut *db)
            .await?;
            let alone = families.get(person).is_some_and(|family| family.len() == 1);
            if here.len() == 1 && held.len() == 1 && single && alone && !taken.contains(owner) {
                aliases.insert(person.clone(), owner.clone());
            } else {
                self.conflicts.push(format!(
                    "an account of person {person} belongs to somebody else here ({owner})"
                ));
            }
        }
        Ok(aliases)
    }

    pub(super) async fn accounts(&mut self, db: &mut SqliteConnection) -> Result<()> {
        let mut history = BTreeMap::<String, Vec<super::Row>>::new();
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
                self.count("accounts", "left_out_belongs_to_nobody");
                continue;
            };
            let open: Vec<_> = stages
                .into_iter()
                .filter(|stage| {
                    let withheld = stage
                        .text("person_id")
                        .is_some_and(|p| self.withheld.contains(p));
                    if withheld {
                        self.count("account_assignments", "withheld_forgotten_here");
                    }
                    !withheld
                })
                .collect();
            if open.is_empty() {
                self.count("accounts", "withheld_forgotten_here");
                continue;
            }
            let platform = row.string("platform");
            let one = open[0]
                .text("person_id")
                .filter(|person| app.get(*person) == Some(&id));
            let account = Account {
                native: one
                    .and_then(|person| self.persons.get(person).cloned())
                    .unwrap_or_else(|| {
                        crate::identity::native(&platform, &row.string("external_account_id"))
                            .to_owned()
                    }),
                platform,
            };
            let target = self.account(db, &id, &account).await?;
            self.accounts.insert(id, target.clone());
            for stage in open {
                self.stage(db, &target, &account, &row.string("display_name"), &stage)
                    .await?;
            }
        }
        Ok(())
    }

    async fn account(
        &mut self,
        db: &mut SqliteConnection,
        id: &str,
        account: &Account,
    ) -> Result<String> {
        if let Some(known) = self.known.get(&("accounts", id.to_owned())) {
            let target = known.target.clone();
            self.count("accounts", "unchanged");
            return Ok(target);
        }
        let here: Option<String> = sqlx::query_scalar(
            "SELECT id FROM accounts WHERE platform=? AND namespace=? AND native=?",
        )
        .bind(&account.platform)
        .bind(namespace(&account.platform))
        .bind(&account.native)
        .fetch_optional(&mut *db)
        .await?;
        let target = match here {
            Some(target) => {
                self.count("accounts", "already_here");
                target
            }
            None => {
                sqlx::query("INSERT INTO accounts(id,platform,namespace,native) VALUES(?,?,?,?)")
                    .bind(id)
                    .bind(&account.platform)
                    .bind(namespace(&account.platform))
                    .bind(&account.native)
                    .execute(&mut *db)
                    .await?;
                self.count("accounts", "added");
                id.to_owned()
            }
        };
        self.remember("accounts", id, &target, &json!(target));
        Ok(target)
    }

    /// One period in which an account belonged to somebody.
    async fn stage(
        &mut self,
        db: &mut SqliteConnection,
        account: &str,
        native: &Account,
        display_name: &str,
        row: &super::Row,
    ) -> Result<()> {
        let id = row.string("id");
        let person = match row.text("person_id") {
            Some(person) => {
                let Some(person) = self.persons.get(person).cloned() else {
                    self.leave("account_assignments", "left_out_owner_unknown", &id);
                    return Ok(());
                };
                Some(person)
            }
            None => None,
        };
        let seen = row
            .time("first_seen_at")
            .or(row.time("created_at"))
            .ok_or_else(|| crate::refused("account_assignments.first_seen_at cannot be read"))?;
        // The Host opens an app's account without a proven start, and finds it again only that way.
        let started = row
            .time("started_at")
            .filter(|_| native.platform != "app")
            .map(|at| at.min(seen));
        let begun = started.unwrap_or(seen);
        let status = row.string("status");
        let ended = (status == "ended").then(|| {
            row.time("ended_at")
                .or(row.time("last_seen_at"))
                .unwrap_or(begun)
                .max(begun + 1)
        });
        let given = json!([status, person, row.is("ingest_eligible")]);
        let label = format!("the {} account {}", native.platform, native.native);
        let step = self
            .step(db, "account_assignments", &id, &given, || label.clone())
            .await?;
        let target = match step {
            Step::Gone => {
                self.count("account_assignments", "erased_here");
                return Ok(());
            }
            Step::Keep(target) => {
                self.count("account_assignments", "unchanged");
                target
            }
            Step::Follow(target) => {
                let latest: i64 = sqlx::query_scalar(
                    "SELECT coalesce(max(at),0) FROM assignment_states WHERE stage=?",
                )
                .bind(&target)
                .fetch_one(&mut *db)
                .await?;
                let at = ended.unwrap_or_else(super::now).max(latest + 1);
                sqlx::query("UPDATE assignments SET status=?1,ended_at=CASE WHEN ?1='ended' THEN ?2 END,ingest_eligible=?3,original_person=?4,revision=revision+1 WHERE id=?5 AND status<>'ended'")
                    .bind(&status)
                    .bind(at)
                    .bind(row.is("ingest_eligible"))
                    .bind(&person)
                    .bind(&target)
                    .execute(&mut *db)
                    .await?;
                sqlx::query("INSERT INTO assignment_states(stage,at,status) VALUES(?,?,?)")
                    .bind(&target)
                    .bind(at)
                    .bind(&status)
                    .execute(&mut *db)
                    .await?;
                if status == "ended" {
                    sqlx::query("UPDATE entries SET closed_at=?1 WHERE closed_at IS NULL AND (actor_stage=?2 OR bot_stage=?2)")
                        .bind(at)
                        .bind(&target)
                        .execute(&mut *db)
                        .await?;
                }
                self.count("account_assignments", "updated");
                self.remember("account_assignments", &id, &target, &given);
                target
            }
            Step::Insert => {
                let current: Option<(String, Option<String>)> = sqlx::query_as(
                    "SELECT id,original_person FROM assignments WHERE account_id=? AND status<>'ended'",
                )
                .bind(account)
                .fetch_optional(&mut *db)
                .await?;
                let target = match current {
                    // Both images opened it for the same person, or for Yuki.
                    Some((here, owner)) if status != "ended" && owner == person => {
                        self.count("account_assignments", "already_here");
                        here
                    }
                    Some(_) if status != "ended" => {
                        self.conflicts.push(format!(
                            "{label} was given to different people by the previous image and here"
                        ));
                        return Ok(());
                    }
                    _ => {
                        self.open(
                            db,
                            &id,
                            account,
                            &person,
                            row,
                            (begun, started, seen, ended),
                        )
                        .await?;
                        sqlx::query("UPDATE assignments SET display_name=? WHERE id=?")
                            .bind(display_name)
                            .bind(&id)
                            .execute(&mut *db)
                            .await?;
                        self.count("account_assignments", "added");
                        id.clone()
                    }
                };
                self.remember("account_assignments", &id, &target, &given);
                target
            }
        };
        self.stages.insert(
            id,
            Stage {
                id: target,
                account: account.to_owned(),
                person,
                platform: native.platform.clone(),
                native: native.native.clone(),
            },
        );
        Ok(())
    }

    async fn open(
        &mut self,
        db: &mut SqliteConnection,
        id: &str,
        account: &str,
        person: &Option<String>,
        row: &super::Row,
        (begun, started, seen, ended): (i64, Option<i64>, i64, Option<i64>),
    ) -> Result<()> {
        let status = row.string("status");
        let previous: Option<String> = sqlx::query_scalar(
            "SELECT s.id FROM assignments s WHERE s.account_id=? AND s.status='ended'
             AND NOT EXISTS(SELECT 1 FROM assignments n WHERE n.previous=s.id)
             ORDER BY s.ended_at DESC,s.id DESC LIMIT 1",
        )
        .bind(account)
        .fetch_optional(&mut *db)
        .await?;
        sqlx::query(
            "INSERT INTO assignments(id,account_id,original_person,kind,status,first_observed,started_at,ended_at,previous,ingest_eligible)
             VALUES(?,?,?,?,?,?,?,?,?,?)",
        )
        .bind(id)
        .bind(account)
        .bind(person)
        .bind(if person.is_some() { "person" } else { "self" })
        .bind(&status)
        .bind(seen)
        .bind(started)
        .bind(ended)
        .bind(previous)
        .bind(row.is("ingest_eligible") || !self.has("account_assignments", "ingest_eligible"))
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
                .bind(id)
                .bind(at)
                .bind(state)
                .execute(&mut *db)
                .await?;
        }
        Ok(())
    }

    /// Paired devices. Their tokens are the same digests, so an app stays signed in.
    pub(super) async fn devices(&mut self, db: &mut SqliteConnection) -> Result<()> {
        for row in self
            .rows("client_devices", "ORDER BY created_at,id")
            .await?
        {
            let id = row.string("id");
            let owner = row.string("person_id");
            if self.withheld.contains(&owner) {
                self.count("client_devices", "withheld_forgotten_here");
                continue;
            }
            let Some(person) = self.persons.get(&owner).cloned() else {
                self.leave("client_devices", "left_out_owner_unknown", &id);
                continue;
            };
            let purpose = row.text("purpose").unwrap_or("chat").to_owned();
            let revoked = row
                .text("revoked_at")
                .and_then(milliseconds)
                .map(|at| at / 1000);
            let given = json!([revoked.is_some()]);
            match self
                .step(db, "client_devices", &id, &given, || format!("device {id}"))
                .await?
            {
                Step::Insert => {}
                Step::Follow(target) => {
                    sqlx::query(
                        "UPDATE personal_devices SET revoked=coalesce(revoked,?) WHERE id=?",
                    )
                    .bind(revoked)
                    .bind(&target)
                    .execute(&mut *db)
                    .await?;
                    self.count("client_devices", "updated");
                    self.remember("client_devices", &id, &target, &given);
                    continue;
                }
                Step::Keep(_) => {
                    self.count("client_devices", "unchanged");
                    continue;
                }
                Step::Gone => {
                    self.count("client_devices", "erased_here");
                    continue;
                }
            }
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
                .bind(revoked)
                .bind(entry)
                .execute(&mut *db)
                .await?;
            self.count("client_devices", "added");
            self.remember("client_devices", &id, &id, &given);
        }
        Ok(())
    }

    /// Somebody taken over earlier and gone from the Python database was forgotten there. An older
    /// database was refused before this, so absence means nothing else.
    pub(super) async fn forgotten_there(&mut self, db: &mut SqliteConnection) -> Result<()> {
        let mut gone: Vec<(String, String)> = self
            .known
            .iter()
            .filter(|((domain, source), known)| {
                *domain == "persons" && known.given.is_some() && !self.persons.contains_key(source)
            })
            .map(|((_, source), known)| (source.clone(), known.target.clone()))
            .collect();
        gone.sort();
        for (_, person) in gone {
            let live: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM persons WHERE id=?1) AND NOT EXISTS(SELECT 1 FROM forgotten_people WHERE person=?1)",
            )
            .bind(&person)
            .fetch_one(&mut *db)
            .await?;
            if live {
                crate::privacy::forget::apply(db, &format!("python-upgrade:{person}"), &person)
                    .await?;
                self.changed = true;
            }
        }
        Ok(())
    }
}
