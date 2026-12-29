"""Two independent roots, a lost response, late input and a partial delivery."""
from tests.harness.handoff import Snapshot


def run(ctx):
    s = Snapshot(ctx)
    s.extend("""
        CREATE TABLE runtime_work(id TEXT PRIMARY KEY,parent_work_id TEXT,conversation_id TEXT,state TEXT,source_key TEXT);
        INSERT INTO runtime_work VALUES('first',NULL,'scene','cancelled','event1-a'),
            ('second',NULL,'scene','running','event1-b'),('third','second','scene','waiting_external','event1-c');
        CREATE TABLE runtime_work_inputs(id INTEGER PRIMARY KEY,work_id TEXT,event_id INTEGER,state TEXT);
        INSERT INTO runtime_work_inputs VALUES(1,'first',1,'staged'),(2,'second',1,'staged'),(3,'second',3,'staged');
        CREATE TABLE runtime_work_journal(work_id TEXT PRIMARY KEY,chain_id TEXT,phase TEXT,payload_json TEXT);
        INSERT INTO runtime_work_journal VALUES('first','a','dispatched','{}'),
            ('second','b','dispatched','{"metadata":{"input_ids":[2]}}'),
            ('third','c','response','{"opaque":"untrusted-paid-preview"}');
        CREATE TABLE runtime_work_effects(effect_key TEXT PRIMARY KEY,work_id TEXT,state TEXT,receipt_json TEXT);
        INSERT INTO runtime_work_effects VALUES('purchase-a','first','accepted','{}'),('purchase-b','second','unknown','{}');
        CREATE TABLE runtime_delivery_intents(id TEXT PRIMARY KEY,work_id TEXT,message_count INTEGER,state TEXT,receipt_json TEXT);
        INSERT INTO runtime_delivery_intents VALUES('p','second',3,'unknown','{"confirmed_count":1}');
        CREATE TABLE model_invocations(id TEXT PRIMARY KEY,plan_account TEXT,plan_credits REAL,physical_request_count INTEGER);
        INSERT INTO model_invocations VALUES('charged','plan-a',2.25,1);
        CREATE TABLE client_update_operations(operation_id TEXT PRIMARY KEY,person_id TEXT,status TEXT,token TEXT);
        INSERT INTO client_update_operations VALUES('install','alive','claimed','never-import-token');
    """)
    first = s.run()
    ctx.equal("a corrupt journal cannot restart a purchase", s.item("runtime_work_journal", "first")[0], "work_journal_corrupt")
    ctx.equal("lost paid response is a distinct outcome", s.item("runtime_work_journal", "second")[0], "work_response_not_persisted")
    ctx.equal("only proved dispatched input settles", [s.item("runtime_work_inputs", i)[0] for i in (1, 2, 3)],
              ["cancel_unproved", "settled_dispatched", "later_input_new_chain"])
    ctx.equal("old paid responses require their reader", s.item("runtime_work_journal", "third")[0], "paid_reader_required")
    ctx.equal("independent original effects keep different decisions",
              [s.item("runtime_work_effects", k)[0] for k in ("purchase-a", "purchase-b")], ["accepted_no_replay", "query_original"])
    ctx.equal("partial delivery retains the confirmed count", s.item("runtime_delivery_intents", "p")[1]["confirmed_count"], 1)
    ctx.equal("retain the billed plan amount", s.item("model_invocations", "charged")[1]["plan_credits"], 2.25)
    ctx.check("installer queries the original operation without copying a credential",
              s.item("client_update_operations", "install")[0] == "query_original" and
              not s.rows("SELECT 1 FROM history WHERE payload LIKE '%never-import-token%' OR payload LIKE '%untrusted-paid-preview%'"))
    for _ in range(2):
        ctx.equal("replay preserves all paid and unknown outcomes", s.run()["rows"], first["rows"])
    ctx.write("work-ownership-import.json", first["rows"])
    return first
