use crate::{Result, runtime::effects};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub(crate) async fn root(db: &mut SqliteConnection, root: &str, limit: Option<i64>) -> Result<()> {
    sqlx::query(
        "INSERT INTO root_tool_budgets(root,max_calls) VALUES(?,?) ON CONFLICT(root) DO NOTHING",
    )
    .bind(root)
    .bind(limit)
    .execute(&mut *db)
    .await?;
    let original: Option<i64> =
        sqlx::query_scalar("SELECT max_calls FROM root_tool_budgets WHERE root=?")
            .bind(root)
            .fetch_one(db)
            .await?;
    if limit.is_some() && original != limit {
        return Err("original tool budget cannot be replaced".into());
    }
    Ok(())
}

/// What was said to a Work, or handed to it, and it has not read. Progress, ends and receipts are no instruction, and
/// talk that was only overheard is no input of the run. A message said to Yuki does not stop a call that changes
/// nothing (?2); what tells the Work what to do does (upstream `WorkRepository._interrupting_input_clause`).
const UNREAD: &str = "SELECT EXISTS(SELECT 1 FROM work_runs r WHERE r.execution=?1 AND(
  (NOT ?2 AND EXISTS(SELECT 1 FROM main_inputs i WHERE i.execution=r.execution AND NOT i.consumed
    AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=i.event)))
  OR EXISTS(SELECT 1 FROM work_mail m WHERE m.work=r.work AND m.body IS NOT NULL
    AND m.id>coalesce((SELECT watermark FROM work_consumption WHERE work=r.work),0)
    AND(m.kind IN('instruction','human_answer','matched_input','question','delegation_request')
     OR m.kind IN('assignment','message','reply') AND NOT EXISTS(SELECT 1 FROM work_runs c JOIN work_nodes n ON n.id=c.work
      WHERE c.execution=m.origin_execution AND n.parent=m.work)))))";

/// The original logical operation reserves once, shared by direct and VM dispatch. A call decided before what its
/// Work has not read yet is refused here, in the transaction that would admit it: one that was admitted stays so,
/// whatever is said later and whatever restarts (upstream `admit_dispatch`).
pub(crate) async fn charge(
    db: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    op: &str,
    read: bool,
) -> Result<Value> {
    let row = sqlx::query("SELECT o.action,o.target,o.state,m.root FROM operations o JOIN budget_members m ON m.execution=o.namespace WHERE o.namespace=? AND o.operation_id=?")
        .bind(exec).bind(op).fetch_one(&mut *db).await?;
    if row.get::<&str, _>("state") != "intent" {
        return Ok(json!(true));
    }
    effects::authorize(db, exec, actor, true).await?;
    if let Some(accepted) = sqlx::query_scalar::<_, bool>(
        "SELECT accepted FROM tool_charges WHERE execution=? AND operation=?",
    )
    .bind(exec)
    .bind(op)
    .fetch_optional(&mut *db)
    .await?
    {
        return Ok(json!(accepted));
    }
    let action: &str = row.get("action");
    let target: &str = row.get("target");
    // What only manages Works goes on, and a wait is settled where its Work next asks the model.
    let steers = action == "external"
        && matches!(
            target,
            "get_tasks" | "manage_task" | "wait" | "start_subtask" | "message_task"
        );
    let interrupted = !steers
        && sqlx::query_scalar::<_, bool>(UNREAD)
            .bind(exec)
            .bind(read)
            .fetch_one(&mut *db)
            .await?;
    if interrupted {
        // Upstream NEW_INPUT_REFUSAL.
        let refusal = super::contract::Refusal::new(
            "new_input_before_execution",
            "有新消息到了，这次没有执行；先处理新消息，仍然需要时再调用。",
        );
        super::finish_guarded(db, exec, actor, op, Err(refusal.result()), None).await?;
        return Ok(json!(false));
    }
    // Reading a result and steering one's own Work never spend the root's call budget.
    let free = steers || (action == "external" && target == "read_result");
    let charged = !free;
    let root: String = row.get("root");
    let accepted = !charged || sqlx::query("UPDATE root_tool_budgets SET used_calls=used_calls+1 WHERE root=? AND (max_calls IS NULL OR used_calls<max_calls)")
        .bind(&root).execute(&mut *db).await?.rows_affected() == 1;
    sqlx::query(
        "INSERT INTO tool_charges VALUES(?,?,?,?,?,CAST(unixepoch('subsec')*1000 AS INTEGER))",
    )
    .bind(exec)
    .bind(op)
    .bind(root)
    .bind(charged && accepted)
    .bind(accepted)
    .execute(&mut *db)
    .await?;
    if !accepted {
        sqlx::query("UPDATE operations SET state='failed',result=? WHERE namespace=? AND operation_id=? AND state='intent'")
            .bind(json!({"error":"root_tool_budget_exhausted","dispatched":false}).to_string()).bind(exec).bind(op).execute(db).await?;
    }
    Ok(json!(accepted))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::commands::tests::{ALICE, opened};

    /// The run of message 3 for its Work, with one worker below it, and calls the model has decided.
    const RUNNING: &str = r#"UPDATE executions SET state='running',work_id='work-3' WHERE id='turn-3';
     INSERT INTO root_tool_budgets(root) VALUES('turn-3');
     INSERT INTO root_budgets(root,max_requests,max_units) VALUES('turn-3',4,100000);
     INSERT INTO budget_members(execution,root) VALUES('turn-3','turn-3');
     INSERT INTO main_turns(execution,conversation,window,ready_after) VALUES('turn-3','private',1,0);
     INSERT INTO work_runs(execution,work,occurrence,kind) VALUES('turn-3','work-3','3','start'),('worker','below','1','child');
     INSERT INTO work_nodes(id,root,parent,owner_execution,principal,entry,budget,profile,goal,status,updated)
      SELECT 'below','work-3','work-3','turn-3',principal,entry,budget,profile,'part','active',1 FROM work_nodes WHERE id='work-3';
     INSERT INTO operations(namespace,operation_id,action,target,payload,state) VALUES
      ('turn-3','first','external','send','{"text":"a"}','intent'),('turn-3','later','external','send','{"text":"b"}','intent'),
      ('turn-3','look','external','read_chat','{}','intent'),('turn-3','tasks','external','get_tasks','{}','intent');"#;

    #[tokio::test]
    async fn a_call_is_admitted_or_refused_once_by_what_its_work_has_not_read() {
        opened("call-admission", async |db| {
            sqlx::raw_sql(RUNNING).execute(&mut *db).await?;
            // How its worker gets on is no instruction.
            sqlx::raw_sql("INSERT INTO work_mail(work,origin_execution,source_key,kind,body) VALUES
              ('work-3','worker','p','message','half done'),('work-3','worker','e','child_terminal','done'),
              ('work-3','worker','s','sandbox_completion','exit 0')")
                .execute(&mut *db)
                .await?;
            assert_eq!(charge(db, "turn-3", ALICE, "first", false).await?, true);
            sqlx::raw_sql("INSERT INTO main_inputs(event,execution) VALUES(2,'turn-3')")
                .execute(&mut *db)
                .await?;
            // What was admitted before the message goes on after a restart; what changes nothing is not stopped by it.
            assert_eq!(charge(db, "turn-3", ALICE, "first", false).await?, true);
            assert_eq!(charge(db, "turn-3", ALICE, "look", true).await?, true);
            assert_eq!(charge(db, "turn-3", ALICE, "later", false).await?, false);
            let refused: (String, String) = sqlx::query_as(
                "SELECT state,result FROM operations WHERE namespace='turn-3' AND operation_id='later'",
            )
            .fetch_one(&mut *db)
            .await?;
            assert_eq!(refused.0, "failed");
            assert!(refused.1.contains("new_input_before_execution"), "{}", refused.1);
            // The call of the request that has read it is admitted, until its Work is told something.
            sqlx::raw_sql("UPDATE main_inputs SET consumed=1;
              INSERT INTO operations(namespace,operation_id,action,target,payload,state) VALUES
               ('turn-3','again','external','send','{}','intent'),('turn-3','told','external','send','{}','intent'),
               ('turn-3','reread','external','read_chat','{}','intent');")
                .execute(&mut *db)
                .await?;
            assert_eq!(charge(db, "turn-3", ALICE, "again", false).await?, true);
            sqlx::raw_sql("INSERT INTO work_mail(work,origin_execution,source_key,kind,body)
              VALUES('work-3','turn-1','i','instruction','use the blue one')")
                .execute(&mut *db)
                .await?;
            assert_eq!(charge(db, "turn-3", ALICE, "told", false).await?, false);
            assert_eq!(charge(db, "turn-3", ALICE, "reread", true).await?, false);
            assert_eq!(charge(db, "turn-3", ALICE, "tasks", false).await?, true);
            Ok(())
        })
        .await;
    }
}
