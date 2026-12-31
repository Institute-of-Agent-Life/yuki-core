use super::tables::Table;
use crate::Result;
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::collections::{BTreeMap, BTreeSet};

pub(super) struct Record {
    pub namespace: String,
    pub key: String,
    pub status: &'static str,
    pub payload: Option<String>,
}
#[derive(Default)]
pub(super) struct State {
    /// Whoever was forgotten, under every id they were ever merged from.
    denied: BTreeSet<String>,
    /// Their accounts and the periods they had them, and each account's number.
    theirs: BTreeSet<String>,
    numbers: BTreeMap<String, String>,
    /// Whether each message with a number came, by conversation and number.
    numbered: BTreeMap<(String, String), Vec<bool>>,
    /// Messages Yuki took back.
    back: BTreeSet<String>,
    /// Everybody the source has, kept here or not.
    people: BTreeSet<String>,
    known: BTreeMap<&'static str, BTreeSet<String>>,
    plugins: BTreeMap<String, (String, i64, i64)>,
    staged: BTreeMap<String, BTreeSet<i64>>,
    dispatched: BTreeMap<String, BTreeSet<i64>>,
}
fn key(v: &Value) -> Option<String> {
    match v {
        Value::String(s) if !s.is_empty() => Some(s.clone()),
        Value::Number(n) if n.is_i64() => Some(n.to_string()),
        _ => None,
    }
}
fn receipt(v: &mut Value, name: &str) -> Option<Value> {
    let raw = v.as_object_mut()?.remove(name)?;
    v["receipt_sha256"] = json!(crate::memory::scope::hash(&raw));
    serde_json::from_str(raw.as_str()?).ok()
}

impl State {
    pub fn new(denied: BTreeSet<String>, back: BTreeSet<String>) -> Self {
        Self {
            denied,
            back,
            ..Default::default()
        }
    }
    fn has(&self, table: &str, v: &Value) -> bool {
        key(v).is_some_and(|id| self.known.get(table).is_some_and(|seen| seen.contains(&id)))
    }
    /// Whether somebody who was forgotten was in a message: upstream took out who they were, but not the name.
    fn names_a_forgotten(&self, v: &Value, parts: Option<&Value>) -> bool {
        const MARK: &str = crate::privacy::mentions::FORGOTTEN;
        let parts = parts.and_then(Value::as_str).unwrap_or_default();
        v["content"]
            .as_str()
            .is_some_and(|text| text.contains(MARK))
            || parts.contains(MARK)
            || serde_json::from_str::<Vec<Value>>(parts)
                .unwrap_or_default()
                .iter()
                .any(|part| {
                    let data = &part["data"];
                    if let Some(person) = data["person_id"].as_str() {
                        return !self.people.contains(person) || self.denied.contains(person);
                    }
                    // Nobody wrote down who it was: any sign of a forgotten person counts.
                    [
                        &data["assignment_id"],
                        &data["account_id"],
                        &data["qq"],
                        &data["source"]["data"]["qq"],
                    ]
                    .into_iter()
                    .filter_map(key)
                    .any(|sign| self.theirs.contains(&sign))
                })
    }
    /// Whether an answer that names a message only by its number names one that came, and no other. The number can
    /// stand in a segment only.
    fn answers_one_here(&self, v: &Value, number: Option<String>, parts: Option<&Value>) -> bool {
        let number = number.or_else(|| {
            let parts: Vec<Value> = serde_json::from_str(parts?.as_str()?).ok()?;
            let data = &parts.iter().find(|part| part["type"] == "reply")?["data"];
            key(&data["id"]).or(key(&data["message_id"]))
        });
        let Some(number) = number else {
            return true;
        };
        key(&v["canonical_conversation_id"])
            .and_then(|place| self.numbered.get(&(place, number)))
            .is_some_and(|came| came.as_slice() == [true])
    }
    fn journal(&mut self, v: &mut Value, work: &str) -> &'static str {
        let Some(body) = receipt(v, "payload_json").filter(|b| b.is_object()) else {
            return "work_journal_corrupt";
        };
        if !self.has("runtime_work", &v["work_id"]) {
            return "unclaimed";
        }
        match v["phase"].as_str() {
            Some("dispatched") => {
                let Some(ids) = body["metadata"]["input_ids"].as_array() else {
                    return "work_journal_corrupt";
                };
                let staged = self.staged.get(work);
                let mut proved = BTreeSet::new();
                for value in ids {
                    let Some(n) = value.as_i64() else {
                        return "work_journal_corrupt";
                    };
                    if !staged.is_some_and(|s| s.contains(&n)) || !proved.insert(n) {
                        return "work_journal_corrupt";
                    }
                }
                v["input_ids"] = json!(proved);
                self.dispatched.insert(work.to_owned(), proved);
                "work_response_not_persisted"
            }
            Some("response") => "paid_reader_required",
            _ => "unclaimed",
        }
    }
    pub fn project(&mut self, t: &Table, mut v: Value) -> Result<Record> {
        let mut id = key(&v[t.key]).ok_or("missing original key")?;
        let mut namespace = String::new();
        let mut keep = true;
        let mut status = "history";
        for field in [
            "person_id",
            "teacher_person_id",
            "author_person_id",
            "actor_person_id",
            "owner_person_id",
            "canonical_person_id",
            "canonical_subject_person_id",
            "canonical_visibility_person_id",
            "canonical_owner_person_id",
            "canonical_sender_person_id",
        ] {
            if !v[field].is_null() && !self.has("persons", &v[field]) {
                keep = false;
            }
        }
        for field in [
            "space_id",
            "canonical_space_id",
            "canonical_subject_space_id",
            "canonical_visibility_space_id",
            "owner_space_id",
        ] {
            if !v[field].is_null() && !self.has("spaces", &v[field]) {
                keep = false;
            }
        }
        match t.name {
            "persons" => {
                self.people.insert(id.clone());
                if v["enabled"] != 1
                    || self.denied.contains(&id)
                    || !v["merged_into_person_id"].is_null()
                {
                    keep = false
                }
            }
            "accounts" => {
                if let Some(number) = key(&v["external_account_id"]) {
                    self.numbers.insert(id.clone(), number);
                }
            }
            "account_assignments" => {
                if !self.has("accounts", &v["account_id"]) {
                    return Err("unresolved account binding".into());
                }
                if v["kind"] == "person" && v["person_id"].is_null() {
                    return Err("missing assignment owner".into());
                }
                if let (Some(person), Some(account)) = (key(&v["person_id"]), key(&v["account_id"]))
                    && self.denied.contains(&person)
                {
                    self.theirs.extend(self.numbers.get(&account).cloned());
                    self.theirs.extend([id.clone(), account]);
                }
            }
            "spaces" => keep = v["enabled"] == 1,
            "memberships" => {
                namespace = key(&v["canonical_space_id"]).ok_or("missing membership owner")?
            }
            "canonical_conversations" => {
                if v["person_id"].is_null() && v["space_id"].is_null() {
                    keep = false
                }
            }
            "chat_events" => {
                keep &= self.has("canonical_conversations", &v["canonical_conversation_id"])
                    && (v["suppression_status"].is_null() || v["suppression_status"] == "keeper")
                    && (v["author_kind"] != "person"
                        || self.has("persons", &v["author_person_id"]));
                let parts = v
                    .as_object_mut()
                    .and_then(|row| row.remove("segments_json"));
                let answered = v
                    .as_object_mut()
                    .and_then(|row| row.remove("reply_to_message_id"));
                let cut = self.names_a_forgotten(&v, parts.as_ref());
                keep &= !cut && !self.back.contains(&id);
                let missing = |name: &str| !v[name].is_null() && !self.has("chat_events", &v[name]);
                if v["author_kind"] == "yuki"
                    && (missing("caused_by_event_id")
                        || missing("reply_to_event_id")
                        || v["reply_to_event_id"].is_null()
                            && !self.answers_one_here(
                                &v,
                                answered.as_ref().and_then(key),
                                parts.as_ref(),
                            ))
                {
                    // What Yuki answered can stand in her answer.
                    keep = false;
                }
                if missing("reply_to_event_id") {
                    status = "orphan_reply";
                    v["reply_to_event_id"] = Value::Null;
                }
                if v["suppression_status"] != "duplicate"
                    && let Some(number) = key(&v["native_message_id"])
                    && let Some(place) = key(&v["canonical_conversation_id"])
                {
                    self.numbered.entry((place, number)).or_default().push(keep);
                }
            }
            "memory_facts" => {
                let review = v.as_object_mut().and_then(|row| row.remove("review_state"));
                let expired = v["valid_until"].as_str().is_some_and(|until| {
                    crate::upgrade::milliseconds(until)
                        .is_none_or(|until| until <= crate::upgrade::now())
                });
                keep &= v["status"] == "active"
                    && review.as_ref().and_then(Value::as_str) != Some("quarantined")
                    && !expired
                    && match v["scope_type"].as_str() {
                        Some("person") => self.has("persons", &v["canonical_subject_person_id"]),
                        Some("person_group") => {
                            self.has("persons", &v["canonical_subject_person_id"])
                                && self.has("spaces", &v["canonical_subject_space_id"])
                        }
                        Some("group") => self.has("spaces", &v["canonical_subject_space_id"]),
                        Some("self") => {
                            v["visibility_type"] == "global"
                                || self.has("persons", &v["canonical_visibility_person_id"])
                                || self.has("spaces", &v["canonical_visibility_space_id"])
                        }
                        _ => false,
                    };
            }
            "memory_evidence" => {
                if !self.has("memory_facts", &v["fact_id"])
                    || !self.has("chat_events", &v["event_id"])
                {
                    status = "orphan_evidence";
                    v = json!({"fact_id":v["fact_id"]});
                }
            }
            "memory_distill_pending" => {
                keep = self.has("memory_facts", &v["fact_id"]);
                status = "not_queued";
            }
            "memory_profile_versions" => keep = self.has("memory_profiles", &v["profile_id"]),
            "skill_versions" => {
                keep &= self.has("skills", &v["skill_id"])
                    && (v["source_event_id"].is_null()
                        || self.has("chat_events", &v["source_event_id"]))
            }
            "runtime_work" => {
                keep &= self.has("canonical_conversations", &v["conversation_id"]);
                status = "frozen";
            }
            "runtime_work_inputs" => {
                keep &= self.has("runtime_work", &v["work_id"])
                    && (v["event_id"].is_null() || self.has("chat_events", &v["event_id"]));
                if keep && v["state"] == "staged" {
                    let work = key(&v["work_id"]).ok_or("missing work owner")?;
                    self.staged
                        .entry(work)
                        .or_default()
                        .insert(v["id"].as_i64().ok_or("non-numeric input id")?);
                    status = "cancel_unproved";
                }
            }
            "runtime_work_budgets" => keep = self.has("runtime_work", &v["root_id"]),
            "runtime_work_moves" | "runtime_work_recovery" => {
                keep &= self.has("runtime_work", &v["work_id"])
            }
            "runtime_work_journal" => status = self.journal(&mut v, &id),
            "runtime_delivery_intents" | "runtime_work_effects" => {
                keep = self.has("runtime_work", &v["work_id"]);
                let r = receipt(&mut v, "receipt_json");
                if let Some(count) = r.as_ref().and_then(|r| r["confirmed_count"].as_u64()) {
                    v["confirmed_count"] = json!(count);
                }
                status = match v["state"].as_str() {
                    Some("accepted" | "confirmed") => "accepted_no_replay",
                    Some("unknown" | "dispatched") => "query_original",
                    _ => "unclaimed",
                };
            }
            "model_invocations" => {
                if !v["canonical_conversation_id"].is_null() {
                    keep = self.has("canonical_conversations", &v["canonical_conversation_id"])
                }
                status = "accounting_only"
            }
            "external_agent_executions" => {
                keep = self.has("external_agent_sessions", &v["session_id"]);
                status = "query_original"
            }
            "client_update_operations" => status = "query_original",
            "plugin_installations" => {
                namespace = id.clone();
                status = "approval_required";
            }
            "plugin_agent_sessions" => {
                namespace = key(&v["plugin_id"]).ok_or("missing plugin namespace")?;
                keep &= self.has("plugin_installations", &v["plugin_id"])
                    && match v["scope_type"].as_str() {
                        Some("user") => self.has("persons", &v["canonical_owner_person_id"]),
                        Some("group") => self.has("spaces", &v["canonical_space_id"]),
                        Some("plugin") => true,
                        _ => false,
                    };
                if keep {
                    self.plugins.insert(
                        id.clone(),
                        (
                            namespace.clone(),
                            1,
                            v["next_sequence"].as_i64().unwrap_or(0),
                        ),
                    );
                }
            }
            "plugin_agent_messages" => {
                if let Some((plugin, next, bound)) =
                    key(&v["session_id"]).and_then(|id| self.plugins.get_mut(&id))
                {
                    namespace = plugin.clone();
                    if v["sequence"].as_i64() != Some(*next) || *next >= *bound {
                        *next = 0;
                        keep = false;
                    } else {
                        *next += 1;
                    }
                    if v["role"] == "user" && v["canonical_sender_person_id"].is_null() {
                        keep = false
                    }
                } else {
                    keep = false
                }
            }
            _ => {}
        }
        if !keep {
            status = "quarantined";
        } else if matches!(
            t.name,
            "persons"
                | "accounts"
                | "spaces"
                | "canonical_conversations"
                | "chat_events"
                | "memory_facts"
                | "memory_profiles"
                | "skills"
                | "runtime_work"
                | "external_agent_sessions"
                | "plugin_installations"
        ) {
            self.known.entry(t.name).or_default().insert(id.clone());
        }
        if t.name == "plugin_agent_messages" {
            id = json!([v["session_id"], id]).to_string();
        }
        Ok(Record {
            namespace,
            key: id,
            status,
            payload: keep.then(|| v.to_string()),
        })
    }
    pub async fn finish(self, db: &mut SqliteConnection) -> Result<()> {
        // A missing ancestor invalidates a whole branch. Do not guess parentage
        // from the shared trigger event: two roots can legitimately share it.
        sqlx::raw_sql("
            CREATE TEMP TABLE inherited_work(id TEXT PRIMARY KEY);
            WITH RECURSIVE reachable(id) AS (
                SELECT source_key FROM history WHERE domain='runtime_work' AND payload IS NOT NULL AND json_extract(payload,'$.parent_work_id') IS NULL
                UNION SELECT h.source_key FROM history h JOIN reachable p ON json_extract(h.payload,'$.parent_work_id')=p.id
                 WHERE h.domain='runtime_work' AND h.payload IS NOT NULL
            ) INSERT INTO inherited_work SELECT id FROM reachable;
            UPDATE history SET disposition='orphan_work',payload=NULL WHERE payload IS NOT NULL AND (
                (domain='runtime_work' AND source_key NOT IN inherited_work) OR
                (domain LIKE 'runtime_work_%' OR domain='runtime_delivery_intents') AND
                coalesce(json_extract(payload,'$.work_id'),json_extract(payload,'$.root_id')) NOT IN inherited_work
            );
            DROP TABLE inherited_work;
            UPDATE history SET disposition='quarantined',payload=NULL WHERE domain='accounts' AND NOT EXISTS(
                SELECT 1 FROM history a WHERE a.domain='account_assignments' AND json_extract(a.payload,'$.account_id')=history.source_key);
            UPDATE history SET disposition='orphan_evidence',payload=NULL WHERE domain='memory_facts' AND payload IS NOT NULL AND
              (EXISTS(SELECT 1 FROM history e WHERE e.domain='memory_evidence' AND e.disposition='orphan_evidence' AND cast(json_extract(e.payload,'$.fact_id') AS TEXT)=history.source_key)
               OR NOT EXISTS(SELECT 1 FROM history e WHERE e.domain='memory_evidence' AND e.disposition='history' AND cast(json_extract(e.payload,'$.fact_id') AS TEXT)=history.source_key));
            UPDATE history SET disposition='quarantined',payload=NULL WHERE domain='memory_distill_pending' AND source_key NOT IN(
                SELECT source_key FROM history WHERE domain='memory_facts' AND disposition='history');
        ").execute(&mut *db).await?;
        for (work, ids) in self.dispatched {
            sqlx::query("UPDATE history SET disposition=CASE WHEN cast(source_key AS INTEGER) IN(SELECT value FROM json_each(?)) THEN 'settled_dispatched' ELSE 'later_input_new_chain' END WHERE domain='runtime_work_inputs' AND disposition='cancel_unproved' AND json_extract(payload,'$.work_id')=?")
                .bind(serde_json::to_string(&ids)?).bind(work).execute(&mut *db).await?;
        }
        for (session, (plugin, next, expected)) in self.plugins {
            if next == expected && next >= 1 {
                continue;
            }
            sqlx::query("UPDATE history SET disposition='sequence_unproved',payload=NULL WHERE namespace=? AND domain IN('plugin_agent_sessions','plugin_agent_messages') AND json_extract(payload,'$.session_id')=?")
                .bind(plugin).bind(session).execute(&mut *db).await?;
        }
        Ok(())
    }
}
