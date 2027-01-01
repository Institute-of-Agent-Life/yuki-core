use super::contract::Builtin;
use crate::Result;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::{Row, SqliteConnection};
use std::collections::BTreeMap;

#[derive(Clone, Deserialize, Serialize)]
pub struct Provider {
    pub id: String,
    pub revision: String,
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Tool {
    pub name: String,
    pub description: String,
    pub schema: Value,
    pub parallel_read: bool,
    pub cacheable: bool,
    /// v63 plugin tools said whether Code could call them directly. Code is retired and never
    /// reads it, but an install that gave it serializes it back where v63 did, so the install's
    /// revision, and the approval recorded under that revision, stay the same.
    #[serde(
        default,
        rename = "code_direct",
        skip_serializing_if = "Option::is_none"
    )]
    pub _code_direct: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub provider: Option<Provider>,
}
impl Tool {
    pub fn wire(&self) -> Value {
        json!({"type":"function","function":{"name":self.name,"description":self.description,"parameters":self.schema}})
    }
}
/// The tools one execution may call, frozen when it starts: contract 42 and approved plugin tools.
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Manifest {
    pub contract: u32,
    pub tools: BTreeMap<String, Tool>,
}
impl Manifest {
    pub fn freeze(tools: impl IntoIterator<Item = Tool>) -> Result<Self> {
        let mut all = BTreeMap::new();
        for tool in tools {
            let name = tool.name.clone();
            if all.insert(name.clone(), tool).is_some() {
                return Err(format!("duplicate tool name: {name}").into());
            }
        }
        Ok(Self {
            contract: 42,
            tools: all,
        })
    }
    /// The built-in tools this deployment declares: all 29 with web, the other 27 without.
    pub fn core(web: bool) -> Self {
        Self::freeze(
            Builtin::ALL
                .into_iter()
                .filter(|b| web || !b.web())
                .map(Builtin::declaration),
        )
        .expect("unique contract tools")
    }
    pub fn get(&self, name: &str) -> Option<&Tool> {
        self.tools.get(name)
    }
    pub fn revision(&self) -> Result<String> {
        Ok(format!("{:x}", Sha256::digest(serde_json::to_vec(self)?)))
    }
    /// What the model is offered. A plugin tool named after a sandbox method only backs a built-in.
    pub fn declarations(&self) -> Vec<Value> {
        self.tools
            .values()
            .filter(|t| t.provider.is_none() || !super::contract::is_method(&t.name))
            .filter(|t| !super::contract::retired(&t.name))
            .map(Tool::wire)
            .collect()
    }
    /// A plugin tool that runs the given sandbox method, if one is installed.
    pub fn method(&self, method: &str) -> Option<&Tool> {
        self.tools.get(method).filter(|t| t.provider.is_some())
    }
}
/// An execution frozen under an earlier tool surface never runs again: its old names are history.
#[derive(Debug)]
pub struct Retired;
impl std::fmt::Display for Retired {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("tool_contract_retired")
    }
}
impl std::error::Error for Retired {}
pub fn frozen(body: &str) -> Result<Manifest> {
    if let Ok(manifest) = serde_json::from_str(body) {
        return Ok(manifest);
    }
    // v63 froze a bare name-to-tool map. Its paid calls still settle: a name contract 42 keeps
    // runs as stored, and a retired name is refused at dispatch, never run.
    serde_json::from_str::<BTreeMap<String, Tool>>(body)
        .map(|tools| Manifest { contract: 0, tools })
        .map_err(|_| Retired.into())
}
/// Contract 42's core tools and every enabled plugin's, as a new execution freezes them.
pub(crate) async fn current(
    conn: &mut SqliteConnection,
    cfg: &crate::runtime::main::Config,
) -> Result<Manifest> {
    let mut tools: Vec<Tool> = Manifest::core(cfg.bridge_search)
        .tools
        .into_values()
        .collect();
    let installed = sqlx::query(
        "SELECT i.plugin,i.revision,i.tools,i.generation,json_extract(m.value,'$.external_search.tool') AS search_tool
         FROM host_installations i LEFT JOIN core_meta m ON m.key='plugin-install:'||i.plugin
         WHERE i.enabled ORDER BY i.plugin",
    )
    .fetch_all(&mut *conn)
    .await?;
    for row in installed {
        let id: String = row.try_get("plugin")?;
        let revision: String = row.try_get("revision")?;
        let search_tool = row.try_get::<Option<&str>, _>("search_tool")?;
        for mut tool in serde_json::from_str::<Vec<Tool>>(row.try_get("tools")?)? {
            // An installation recorded before a name was retired never offers it again.
            if search_tool == Some(tool.name.as_str())
                || super::contract::retired(&tool.name)
                || Builtin::from_name(&tool.name).is_some()
            {
                continue;
            }
            if tool.name == super::contract::PAGE_READER {
                if id != "web-fetch" {
                    continue;
                }
                if !cfg.bridge_search {
                    tools.push(Builtin::ReadWebpage.declaration());
                }
            }
            tool.provider = Some(Provider {
                id: id.clone(),
                revision: revision.clone(),
            });
            tools.push(tool);
        }
    }
    Manifest::freeze(tools)
}
/// Whether the turn is still frozen on a manifest v63 wrote, which names no contract.
pub async fn under_v63(conn: &mut SqliteConnection, exec: &str) -> Result<bool> {
    let Some(body) = sqlx::query_scalar::<_, String>("SELECT m.body FROM execution_tool_views v JOIN tool_manifests m USING(revision) WHERE v.execution=?").bind(exec).fetch_optional(&mut *conn).await? else {
        return Ok(false);
    };
    Ok(frozen(&body)?.contract == 0)
}
/// Moves a turn still frozen under v63 to contract 42's current manifest. Main calls it only in
/// the transaction that reserves the turn's next request with contract 42's tools: a step that
/// returns before that, such as a compaction, leaves the turn on v63, so its next step is given
/// contract 42's tools again.
pub async fn refreeze(
    conn: &mut SqliteConnection,
    exec: &str,
    cfg: &crate::runtime::main::Config,
) -> Result<()> {
    if !under_v63(conn, exec).await? {
        return Ok(());
    }
    let manifest = current(conn, cfg).await?;
    let rev = manifest.revision()?;
    sqlx::query("INSERT INTO tool_manifests VALUES(?,?) ON CONFLICT(revision) DO NOTHING")
        .bind(&rev)
        .bind(serde_json::to_string(&manifest)?)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE execution_tool_views SET revision=? WHERE execution=?")
        .bind(rev)
        .bind(exec)
        .execute(&mut *conn)
        .await?;
    Ok(())
}
/// The manifest a request of the turn declares: the one the turn froze, or contract 42's current
/// one while the turn is still frozen under v63, whose table is never offered again.
pub async fn pinned(
    conn: &mut SqliteConnection,
    exec: &str,
    cfg: &crate::runtime::main::Config,
) -> Result<Manifest> {
    if let Some(body) = sqlx::query_scalar::<_, String>("SELECT m.body FROM execution_tool_views v JOIN tool_manifests m USING(revision) WHERE v.execution=?").bind(exec).fetch_optional(&mut *conn).await? {
        let manifest = frozen(&body)?;
        if manifest.contract == 0 {
            return current(conn, cfg).await;
        }
        return Ok(manifest);
    }
    let manifest = current(conn, cfg).await?;
    let rev = manifest.revision()?;
    sqlx::query("INSERT INTO tool_manifests VALUES(?,?) ON CONFLICT(revision) DO NOTHING")
        .bind(&rev)
        .bind(serde_json::to_string(&manifest)?)
        .execute(&mut *conn)
        .await?;
    sqlx::query("INSERT INTO execution_tool_views VALUES(?,?,?,?,?,?)")
        .bind(exec)
        .bind(rev)
        // Code projection is retired; the column keeps what earlier executions recorded.
        .bind(false)
        .bind(
            crate::settings::get()
                .result_page()
                .or(cfg.result_page_budget)
                .unwrap_or(super::results::DEFAULT_PAGE) as i64,
        )
        .bind(
            cfg.result_storage_bytes
                .unwrap_or(super::results::DEFAULT_QUOTA),
        )
        .bind(cfg.timezone.as_deref().unwrap_or("Asia/Shanghai"))
        .execute(&mut *conn)
        .await?;
    crate::host::selected_processor::pin(conn, exec, cfg.attachment_processor.as_deref()).await?;
    Ok(manifest)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn manifests_are_versioned_and_collisions_fail() {
        let a = Builtin::Send.declaration();
        let b = Builtin::ReadChat.declaration();
        assert!(
            Manifest::freeze([a.clone(), a.clone()])
                .err()
                .unwrap()
                .to_string()
                .contains("send")
        );
        let m = Manifest::freeze([a.clone(), b.clone()]).unwrap();
        assert_eq!(
            m.revision().unwrap(),
            Manifest::freeze([b.clone(), a.clone()])
                .unwrap()
                .revision()
                .unwrap()
        );
        assert_eq!(Manifest::core(true).tools.len(), 29);
        assert_eq!(Manifest::core(false).tools.len(), 27);
        assert!(frozen(r#"{"get":{"name":"get"}}"#).is_err());
        let v63 = frozen(r#"{"send":{"name":"send","description":"d","schema":{"type":"object"},"parallel_read":false,"cacheable":false,"code_direct":true}}"#).unwrap();
        assert_eq!(
            (v63.contract, v63.get("send").map(|t| t.parallel_read)),
            (0, Some(false))
        );
    }
    #[test]
    fn a_v63_tool_serializes_code_direct_back() {
        let v63 = r#"{"name":"t","description":"d","schema":{"type":"object"},"parallel_read":false,"cacheable":false,"code_direct":false}"#;
        let tool: Tool = serde_json::from_str(v63).unwrap();
        assert_eq!(
            serde_json::to_value(&tool).unwrap(),
            serde_json::from_str::<Value>(v63).unwrap()
        );
        assert!(
            serde_json::to_value(Builtin::Send.declaration())
                .unwrap()
                .get("code_direct")
                .is_none()
        );
    }
}
