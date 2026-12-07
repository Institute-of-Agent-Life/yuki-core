"""Original dates survive a populated upgrade and replay through the versioned writer."""
import hashlib,json,sqlite3
from contextlib import closing
from tests.harness.service import Service,previous_schema


def run(ctx):
    # Contract 41's save_memory carries no validity dates and update_metadata is retired from the
    # model, so v4's dated model writes have no call left to make; the operator keeps the dates.
    return {'upgrade':upgrade(ctx),'paid_calls':0}


def upgrade(ctx):
    path=ctx.root/'fixtures/memory/reader44-temporal.json';old=json.loads(path.read_bytes())
    svc=Service(ctx,ctx.working/'temporal-upgrade');previous_schema(ctx,svc.data,44)
    (svc.data/'SOUL.md').write_text('Fixed public character.')
    with closing(sqlite3.connect(svc.data/'core.sqlite')) as db:
        triggers=db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'").fetchall()
        for name,_ in triggers:db.execute('DROP TRIGGER "'+name+'"')
        for name,data in old['tables'].items():
            db.execute('DELETE FROM "'+name+'"')
            columns=','.join('"'+c+'"' for c in data['columns'])
            db.executemany('INSERT INTO "'+name+'"('+columns+') VALUES('+','.join('?' for _ in data['columns'])+')',data['rows'])
        for _,sql in triggers:db.execute(sql)
        db.execute('INSERT INTO memory_retrieval_fts(rowid,content,memory_key,category) SELECT number,content,fact_key,category FROM retrieval_documents')
        ctx.equal('recorded reader 44 fixture has valid relations',db.execute('PRAGMA foreign_key_check').fetchall(),[])
        db.commit()
    def rows(sql,*args):
        with closing(sqlite3.connect((svc.data/'core.sqlite').as_uri()+'?mode=ro',uri=True)) as db:return db.execute(sql,args).fetchall()
    erased,active=old['erased_fact'],old['active_fact']
    original=rows('SELECT * FROM memory_operations ORDER BY original_key')
    active_details=rows('SELECT * FROM extract_fact_details WHERE fact=?',active)
    count=rows('SELECT count(*) FROM memory_versions')
    ctx.equal('old reader really retained erased dates',rows('SELECT kind,importance,valid_until FROM extract_fact_details WHERE fact=?',erased),[('episode',4,'2032-01-01T00:00:00Z')])
    reader = max(int(path.name.split('_', 1)[0]) for path in (ctx.root/'migrations').glob('[0-9]*.sql'))
    ctx.equal('populated reader 44 upgrades without a down migration',svc.command('migrate')['schema_version'],reader)
    ctx.equal('upgrade clears only erased detail content',rows('SELECT category,kind,importance,temporal_mode,valid_from,valid_until FROM extract_fact_details WHERE fact=?',erased),[(None,)*6])
    ctx.equal('upgrade keeps active original dates',rows('SELECT * FROM extract_fact_details WHERE fact=?',active),active_details)
    ctx.equal('upgrade preserves original operation identities and hashes',rows('SELECT * FROM memory_operations ORDER BY original_key'),original)
    with svc.running():
        op=old['operations'][1]
        got=svc.command('operator','memory','edit',op['execution'],old['actor'],op['key'],json.dumps(op['body']))
        ctx.equal('old dated receipt replays without replacing active dates',got,op['result'])
        ctx.equal('replay never resets original temporal metadata',rows('SELECT * FROM extract_fact_details WHERE fact=?',active),active_details)
        ctx.equal('replay never creates an extra fact version',rows('SELECT count(*) FROM memory_versions'),count)
    with svc.running():
        ctx.equal('cold upgraded erasure remains cleared',rows('SELECT valid_from,valid_until FROM extract_fact_details WHERE fact=?',erased),[(None,None)])
        ctx.equal('cold populated upgrade has valid relations',rows('PRAGMA foreign_key_check'),[])
    return {'fixture_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),'source_commit':old['source_commit'],'binary_sha256':old['binary_sha256'],'retained_operations':len(original)}
