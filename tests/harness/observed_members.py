"""Original member directory through normal Main with no gateway roster request."""
import hashlib
import subprocess
import sys
import json
import os
import time
import uuid
from tests.harness.compact import Owner, call, reply
from tests.harness import outcome
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer as QQ
from tests.harness.cargo_target import cargo_binary


def run(ctx):
    owner=Owner(ctx,'observed-members',42)
    space=json.dumps(['qq','compact','700'],separators=(',',':'))
    foreign=json.dumps(['qq','compact','701'],separators=(',',':'))
    bob=str(uuid.uuid4());stranger=str(uuid.uuid4());admin=str(uuid.uuid4())
    with owner.svc.running():
        owner.op('person','create',bob);owner.op('person','create',stranger)
        # The group's one switch belongs to a superuser of its own; the reader stays an ordinary member.
        owner.op('person','create',admin);owner.op('person','set-admin',admin,'true')
        owner.op('account','open','qq','compact','209',1,'--person',admin,'--start',1)
        second=owner.op('account','open','qq','compact','201',1,'--person',owner.actor,'--start',1)
        peer=owner.op('account','open','qq','compact','202',1,'--person',bob,'--start',1)
        hidden=owner.op('account','open','qq','compact','203',1,'--person',stranger,'--start',1)
        def record(account,key,group,card,when=10):
            return owner.op('ingress','record',json.dumps({'source':key,'account':account['account'],'bot_stage':owner.bot['assignment'],'reply_bot':'100','kind':'message','space':group,'occurred':when,'observed':when,'sender':{'nickname':'nick-'+key,'card':card},'segments':[{'type':'text','text':'observed '+key}]}))['event']
        record(owner.user,'alice',space,'Alice')
        record(second,'second-account',space,'Second account')
        record(second,'card-cleared',space,'',when=30)
        record(second,'late-old-card',space,'Outdated card',when=20)
        bob_source=record(peer,'bob',space,'Bob card')
        record(hidden,'private-group',foreign,'Hidden')
    with Recorder() as model:
        owner.config(model)
        cfg=owner.svc.data/'yuki.toml';text=cfg.read_text();text=text.replace('root_slots=8','root_slots=20')
        cfg.write_text(text+f'''\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n[qq.groups]\n"700"="observe"\n[[qq.bots]]\nself_id="100"\nstage={json.dumps(owner.bot['assignment'])}\ntoken_env="MEMBERS_QQ"\n''')
        environment={**os.environ,'MEMBERS_QQ':'offline-members'}
        with owner.svc.running(environment=environment):
            socket=QQ(owner.svc.address,'100','offline-members')
            try:
                owner.until(lambda:owner.op('qq','status','100')['online'])
                socket.send({'post_type':'message','message_type':'group','self_id':100,'user_id':200,'group_id':700,'message_id':13001,'time':100,'sender':{'user_id':200,'nickname':'Alice live'},'message':[{'type':'at','data':{'qq':'777','name':'unassigned mention'}},{'type':'text','data':{'text':' observed account only'}}]})
                owner.until(lambda:owner.rows("SELECT id FROM accounts WHERE namespace='compact' AND native='777'"))
                unknown=owner.rows("SELECT id FROM accounts WHERE namespace='compact' AND native='777'")[0][0]
                owner.until(lambda:owner.rows("SELECT id FROM events WHERE EXISTS(SELECT 1 FROM json_each(events.mentions) m WHERE json_extract(m.value,'$.account')=?)",unknown))
            finally:socket.close()
            owner.until(lambda:not owner.op('qq','status','100')['online'])
            ctx.equal('observing an unknown mention does not fabricate identity',owner.rows('SELECT count(*) FROM assignments WHERE account_id=?',unknown),[(0,)])
        def switch(text,message_id,probe=False):
            """The superuser's native group switch, answered by the Bot online for it alone."""
            socket=QQ(owner.svc.address,'100','offline-members')
            try:
                owner.until(lambda:owner.op('qq','status','100')['online'])
                socket.send({'post_type':'message','message_type':'group','self_id':100,'user_id':209,'group_id':700,'message_id':message_id,'time':100,'sender':{'user_id':209,'nickname':'Group admin'},'message':text})
                action=socket.receive()
                if probe:
                    socket.send({'echo':action['echo'],'status':'ok','retcode':0,'data':{'group_id':700,'user_id':100}})
                    action=socket.receive()
                return action['params']['message']
            finally:
                socket.close()
                owner.until(lambda:not owner.op('qq','status','100')['online'])
        with owner.svc.running(environment=environment):
            # A closed group admits nothing, an operator's accepted record included, so the turn starts while the
            # group is open; its sends then pause under it, and the Bot goes offline, before it reads.
            event=owner.human('Read the observed member directory',group=space)
            wire,q=owner.wire(model)
            ctx.equal('the group closes while the turn waits',switch('/ai admin group current disable',13002),f'已停用群 {space}：启用 → 停用，已立即生效。撤回：/ai admin group {space} enable')
            ctx.equal('normal Main declares get_members as contract 41 pins it',next(t['function'] for t in wire['tools'] if t['function']['name']=='get_members'),outcome.declaration('get_members'))
            snapshots=[]
            def invoke(args,accepted=True):
                nonlocal q
                key=str(uuid.uuid4());reply(q,calls=[call(key,'get_members',args)])
                wire,q=owner.wire(model)
                receipt=outcome.receipt(json.loads(next(m['content'] for m in wire['messages'] if m.get('tool_call_id')==key)))
                ctx.equal('member result is paired with its original model call',receipt['state'],'confirmed' if accepted else 'failed')
                snapshots.append({'args':args,'receipt':receipt})
                ctx.write('observed-members-progress.json',{'calls':snapshots,'bindings':owner.rows('SELECT * FROM contact_space_bindings'),'observed':owner.rows('SELECT * FROM observed_space_bindings')})
                return receipt['result']
            page=invoke({'limit':1});binding=page['binding_id'];items=page['items']
            while page.get('next_cursor'):
                page=invoke({'limit':1,'cursor':page['next_cursor']});items+=page['items']
            expected=sorted([owner.user['account'],second['account'],peer['account'],unknown])
            ctx.equal('keyset pages preserve every observed account exactly once',[item['account_id'] for item in items],expected)
            by_id={item['account_id']:item for item in items}
            ctx.equal('same person keeps two separate observed accounts',[by_id[x]['person_id'] for x in [owner.user['account'],second['account']]],[owner.actor,owner.actor])
            ctx.equal('unknown mention remains unassigned',[by_id[unknown]['assignment_id'],by_id[unknown]['person_id'],by_id[unknown]['presence_id']],[None,None,None])
            ctx.equal('later empty card clears previous name and ignores late old input',by_id[second['account']]['display_name'],'nick-card-cleared')
            ctx.equal('directory returns actual group card',by_id[peer['account']]['display_name'],'Bob card')
            ctx.check('opaque account references keep original account IDs',all(item['reference']=='@{account:'+item['account_id']+'}' for item in items))
            full=invoke({'target':{'binding_id':binding},'limit':100})
            ctx.equal('offline and send-paused directory remains observed',full['coverage'],'observed')
            ctx.equal('explicit original binding keeps the same members',full['items'],items)
            transferred=owner.op('account','transfer',second['assignment'],200000,200001,'--person',stranger)
            current=invoke({'target':{'binding_id':binding},'limit':100})
            account=next(item for item in current['items'] if item['account_id']==second['account'])
            ctx.equal('directory reports the current stage without reattributing old sources',[account['assignment_id'],account['person_id']],[transferred['assignment'],stranger])
            ctx.check('new account owner does not grant their unrelated group membership',hidden['account'] not in [item['account_id'] for item in current['items']])
            invoke({'cursor':'bad-cursor'},False)
            invoke({'target':{'space_id':str(uuid.uuid4())}},False)
            missing=invoke({'target':{'binding_id':str(uuid.uuid4())}})
            ctx.equal('unavailable original binding is not silently replaced',missing['error'],'space_entry_unavailable')
            ctx.equal('group directory performs no social sends',owner.rows('SELECT count(*) FROM social_outbound'),[(0,)])
            execution=owner.rows('SELECT id FROM executions WHERE source=?',event)[0][0]
            ctx.check('read result records actual member evidence',bool(owner.rows('SELECT event FROM main_dependencies WHERE execution=? AND event=?',execution,bob_source)))
            reply(q);owner.finished(event)
            owner.op('privacy','forget','member-bob-erasure',bob)
            # The account has a new owner, and then a group message of the forgotten owner's time arrives, twice.
            newcomer=str(uuid.uuid4());owner.op('person','create',newcomer)
            began=int(time.time()*1000);owner.op('account','open','qq','compact','202',began,'--person',newcomer,'--start',began)
            said={'source':'bob-late','account':peer['account'],'bot_stage':owner.bot['assignment'],'reply_bot':'100','kind':'message','space':space,'occurred':15,'observed':began,
                  'segments':[{'type':'text','text':'late forgotten words'}],'sender':{'card':'Late forgotten card','nickname':'Late forgotten nick'}}
            late=[owner.op('ingress','record',json.dumps(said)) for _ in range(2)]
            ctx.equal('a late message of somebody forgotten is one erased event',(late[0]['event'],[x.get('erased') for x in late],[x['accepted'] for x in late]),(late[1]['event'],[True,True],[False,False]))
            ctx.equal('nothing it said or called itself is kept',(owner.rows('SELECT envelope,mentions FROM events WHERE id=?',late[0]['event']),owner.rows('SELECT count(*) FROM history_items WHERE source_event=?',late[0]['event']),
                owner.rows("SELECT count(*) FROM qq_social_names WHERE name LIKE 'Late forgotten%'"),owner.rows('SELECT name FROM persons WHERE id=?',newcomer)),([('{}','[]')],[(0,)],[(0,)],[('',)]))
        with owner.svc.running(environment=environment):
            ctx.equal('the group reopens after restart',switch('/ai admin group current enable',13003,True),'已启用当前群并恢复可用路由；会话和记忆保持不变。')
            fresh=owner.human('Read current observed directory after restart',group=space)
            _,q=owner.wire(model)
            # The fresh turn is admitted while the group is open; the ordinary member then reads with the group
            # closed and the Bot offline.
            ctx.equal('the group closes again before the fresh read',switch('/ai admin group current disable',13004),f'已停用群 {space}：启用 → 停用，已立即生效。撤回：/ai admin group {space} enable')
            reply(q,calls=[call('after-erasure','get_members',{})])
            wire,q=owner.wire(model)
            result=outcome.receipt(json.loads(next(m['content'] for m in wire['messages'] if m.get('tool_call_id')=='after-erasure')))
            ctx.equal('fresh original directory call succeeds after restart',result['state'],'confirmed')
            ctx.check('the late words and names of somebody forgotten reach no later request','ate forgotten' not in json.dumps(wire,ensure_ascii=False))
            ctx.check('erased membership evidence does not reappear',peer['account'] not in [item['account_id'] for item in result['result']['items']])
            ctx.equal('no platform roster fallback after erasure',owner.rows('SELECT count(*) FROM social_outbound'),[(0,)])
            reply(q);owner.finished(fresh)
    built=subprocess.run([sys.executable,str(ctx.root/'ci/publish-contract.py'),'build','--out',str(ctx.output/'sdk-distributions'),'--verify-work',str(ctx.working/'members-sdk')],capture_output=True,text=True,timeout=120)
    ctx.write('members-sdk-build.json',{'exit_code':built.returncode,'stderr':built.stderr})
    ctx.equal('members candidate contains independently verified SDK packages',built.returncode,0)
    binary=cargo_binary(ctx.root)
    return {'binary_sha256':hashlib.sha256(binary.read_bytes()).hexdigest(),
            'host_idl_sha256':hashlib.sha256((ctx.root/'sdk/rust/src/host-preview.json').read_bytes()).hexdigest(),
            'members_oracle_sha256':hashlib.sha256((ctx.root/'fixtures/social/v4-members.json').read_bytes()).hexdigest(),
            'cases':snapshots,'after_erasure':result,'original_oracle':'329ca7c487414d2f54ddd98ff4727446ed2446cd','coverage':'observed','directory_executed_offline':True}
