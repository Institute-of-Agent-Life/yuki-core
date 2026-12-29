"""Namespace and sequence checks never restore execution grants."""
from tests.harness.handoff import Snapshot


def run(ctx):
    s = Snapshot(ctx)
    s.extend("""
        CREATE TABLE plugin_installations(plugin_id TEXT PRIMARY KEY,version TEXT,plugin_api TEXT,approved_permissions_json TEXT);
        INSERT INTO plugin_installations VALUES('alpha','1','retired','private-permission-canary'),
            ('beta','2','current','private-permission-canary');
        CREATE TABLE plugin_agent_sessions(session_id TEXT PRIMARY KEY,plugin_id TEXT,scope_type TEXT,name TEXT,
            status TEXT,next_sequence INTEGER,canonical_owner_person_id TEXT,canonical_space_id TEXT);
        INSERT INTO plugin_agent_sessions(session_id,plugin_id,scope_type,name,status,next_sequence,canonical_owner_person_id) VALUES('a','alpha','user','display7','closed',3,'alive'),
            ('b','beta','user','display7','active',2,'alive'),('c','beta','user','unsorted','active',3,'alive'),
            ('d','alpha','user','unknown','active',1,NULL);
        CREATE TABLE plugin_agent_messages(id INTEGER PRIMARY KEY,session_id TEXT,sequence INTEGER,role TEXT,
            canonical_sender_person_id TEXT,content TEXT);
        INSERT INTO plugin_agent_messages VALUES(1,'a',1,'user','alive','only-alpha'),
            (2,'b',1,'user','alive','only-beta'),(3,'a',2,'user','erased','forgotten-content'),
            (4,'c',2,'user','alive','out-of-order'),(5,'c',1,'user','alive','out-of-order');
    """)
    first = s.run()
    ctx.equal("plugin histories preserve independent first messages", s.rows(
        "SELECT namespace,json_extract(payload,'$.content') FROM history WHERE domain='plugin_agent_messages' AND payload IS NOT NULL ORDER BY namespace"),
        [("alpha", "only-alpha"), ("beta", "only-beta")])
    ctx.equal("both old and current plugins need new approval", first["rows"]["plugin_installations"], {"approval_required": 2})
    ctx.equal("missing original owner prevents adoption", s.item("plugin_agent_sessions", "d")[0], "quarantined")
    ctx.equal("out of sequence records cannot join history", s.item("plugin_agent_sessions", "c")[0], "sequence_unproved")
    ctx.check("neither approvals nor forgotten content survive the projection", not s.rows(
        "SELECT 1 FROM history WHERE payload LIKE '%forgotten-content%' OR payload LIKE '%private-permission-canary%'"))
    ctx.equal("repeat import creates no additional messages", s.run()["rows"], first["rows"])
    return first
