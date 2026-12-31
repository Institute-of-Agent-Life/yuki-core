"""Original Admin person/binding operations with durable receipts and live authority."""
import json
import os
import uuid
import fcntl
import subprocess
import threading
import time
from tests.harness.compact import Owner
from tests.harness.install_image import INSTALLED


def store_through_the_host(ctx, owner, secrets):
    """The Host looks the person up and writes under the lock a forget clears the file with."""
    def store(person, name='KEY', value='synthetic-command-value'):
        argv=[*owner.svc.checked_argv(),'--arguments-stdin']
        done=subprocess.run(argv,input=json.dumps(['operator','privacy','store-secret','--',person,name,value]),
                            capture_output=True,text=True,timeout=20)
        return done.returncode==0 or json.loads(done.stderr)['error']
    def person(name): return owner.op('person','create','secret-'+name)['root']
    first,second=person('first'),person('second')
    ctx.equal('a current person stores a command secret',store(first),True)
    def held():
        saved=json.loads(secrets.read_text()); one=saved[first]['KEY']
        shape={person:{name:sorted(entry) for name,entry in names.items()} for person,names in saved.items()}
        return shape,one['value'],str(uuid.UUID(one['id']))==one['id'],one['id']
    *kept,earlier=held()
    ctx.equal('it is in the one file under that person',kept,[{first:{'KEY':['id','value']}},'synthetic-command-value',True])
    ctx.equal('the same name is stored again',store(first),True)
    *kept,later=held()
    ctx.equal('a save under the same name has an id of its own',[kept,later!=earlier],
              [[{first:{'KEY':['id','value']}},'synthetic-command-value',True],True])
    ctx.equal('the file is private',secrets.stat().st_mode & 0o777,0o600)
    for label,given,code in (('an unknown person',('nobody',),'secret_owner_required'),('a bad name',(first,'key'),'invalid_name'),
                             ('a short value',(first,'KEY','abc'),'short_secret'),('two lines',(first,'KEY','abcd\nefgh'),'invalid_value')):
        ctx.equal(label+' is refused by a fixed code',store(*given),'operator: '+json.dumps(code))
    # Whichever comes first, nothing of a forgotten person stays: here the store waits for the lock and the forget commits.
    outcome=[]
    with secrets.with_name('.command.secrets.lock').open('rb+') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        waiting=threading.Thread(target=lambda: outcome.append(store(second)))
        waiting.start()
        time.sleep(.5)
        forgetting=threading.Thread(target=lambda: outcome.append(owner.op('privacy','forget','secret-race',second)))
        forgetting.start()
        owner.until(lambda: owner.rows('SELECT 1 FROM forgotten_people WHERE person=?',second))
    waiting.join(); forgetting.join()
    ctx.check('a person forgotten while a store waited is refused','operator: "secret_owner_required"' in outcome)
    owner.until(lambda: owner.rows('SELECT count(*) FROM pending_secret_erasures')==[(0,)])
    ctx.equal('and has no entry',list(json.loads(secrets.read_text())),[first])


def every_place(ctx, owner, env, forgotten, kept):
    """Every place the settings ever named is cleared, also one the environment hides, one with only an unfinished
    write, and the present one. A used place that is away keeps a forget open until an operator gives it up."""
    base,name=owner.svc.data.parent,'command.secrets.json'
    present,former=base/'place-present',base/'place-former'
    present.mkdir(); former.mkdir()
    (present/'model_profiles.toml').write_text(INSTALLED)
    cfg=owner.svc.data/'yuki.toml'
    cfg.write_text('model_profiles_file="../place-former/model_profiles.toml"\n'+cfg.read_text())
    env={**env,'MODEL_PROFILES_FILE':str(present/'model_profiles.toml'),'LLM_BASE_URL':'http://127.0.0.1:9/v1',
         'LLM_API_KEY':'synthetic-place-key','LLM_MODEL':'main'}
    def write(path,value):
        path.write_text(json.dumps(value)); path.chmod(0o600)
    def settled(): return owner.rows('SELECT count(*) FROM pending_secret_erasures')==[(0,)]
    left={forgotten:{'KEY':{'value':'left behind'}},'other':kept}
    write(former/name,left)
    write(present/'.command.secrets.staged',left)
    with owner.svc.running(environment=env):
        owner.until(lambda: json.loads((former/name).read_text())=={'other':kept} and settled())
        ctx.equal('the place yuki.toml names is cleared although the environment names another',json.loads((former/name).read_text()),{'other':kept})
        ctx.equal('an unfinished write goes although there is no finished file',(present/'.command.secrets.staged').exists(),False)
        ctx.equal('and all is clear',owner.op('privacy','command-secrets')['cleared'],True)
        write(present/name,{'other':kept})
        person=owner.op('person','create','place-person')['root']
        write(present/name,{person:{'KEY':{'value':'on another disk'}},'other':kept})
        away=present.with_name('place-away'); present.rename(away); present.mkdir()
        owner.op('privacy','forget','place-forget',person)
        report=owner.op('privacy','command-secrets')
        ctx.equal('the present place without its contents keeps the forget open and is named',
                  [report['cleared'],report['pending'],report['not_cleared']],[False,1,[str((present/name).absolute())]])
        for path in present.iterdir(): path.unlink()
        present.rmdir(); away.rename(present)
        owner.until(settled)
        ctx.equal('and it is cleared when it is back',json.loads((present/name).read_text()),{'other':kept})
        former.rename(former.with_name('place-lost'))
        second=owner.op('person','create','place-second')['root']
        owner.op('privacy','forget','place-second',second)
        ctx.equal('a former place that is lost keeps a forget open',owner.op('privacy','command-secrets')['cleared'],False)
        owner.op('privacy','secret-place-gone',str((former/name).absolute()))
        owner.until(settled)
        ctx.equal("an operator's word ends it",owner.op('privacy','command-secrets')['cleared'],True)


def run(ctx, wire):
    owner = Owner(ctx, 'control-identity', 20)
    token = 'fixture-control-identity-token-000000000000000'
    cfg = owner.svc.data / 'yuki.toml'
    cfg.write_text('operator_registry_file="operators.toml"\n' + cfg.read_text())
    (owner.svc.data / 'operators.toml').write_text('[[operators]]\nprincipal_id="' + str(uuid.uuid4()) + '"\ntoken_env="CONTROL_IDENTITY"\ncapabilities=' + json.dumps([v for v in json.loads((ctx.root / 'protocol/admin/capabilities.json').read_text())['capabilities'] if v.startswith('identity.') or v=='control.operation.read']) + '\n')
    env = {**os.environ, 'CONTROL_IDENTITY': token, 'MODEL_PROFILES_FILE': str(owner.svc.data / 'model_profiles.toml')}
    receipts = []
    def request(**values): return {'request_id':str(uuid.uuid4()), **values}
    def api(path, body=None, expected=200, selected=token):
        code, value = wire(owner.svc.address, '/admin/v1/' + path, selected, body)
        if code != expected: ctx.write('identity-http-failure.json',{'path':path,'status':code,'expected':expected,'problem':value.get('problem')})
        ctx.equal('Admin ' + path + ' status', (code, value.get('problem')), (expected, None) if expected == 200 else (expected, value.get('problem')))
        return value.get('data', value)
    with owner.svc.running(environment=env):
        create = request(expected_revision=0, display_name='  original owner  ')
        created = api('persons',create)
        person = created['resource_id']
        ctx.equal('create normalizes original display name', api('persons/' + person)['display_name'], 'original owner')
        ctx.equal('same create request never creates another person',api('persons',create),created)
        api('persons',{**create,'display_name':'different'},409)
        api('persons',{**request(expected_revision=0),'id':person},422)
        receipt = api('operations/' + create['request_id'])
        ctx.equal('control receipt identifies actual created resource',receipt['result_resource_id'],person)
        receipts.append(receipt)
        # A write method cannot become a read shortcut, even on the OS channel.
        owner.svc.command('operator','control','read','person.disable',json.dumps({'id':person}),accepted=False)
        owner.svc.command('operator','control','write','person.get',json.dumps({'id':person,**request()}),accepted=False)
        page=api('persons?limit=1')
        ctx.equal('person page has exactly requested size',len(page['items']),1)
        ctx.check('person page cursor has an actual continuation',bool(page['next_cursor']) and bool(api('persons?after='+page['next_cursor'])['items']))
        rename = request(display_name='renamed owner')
        ctx.equal('rename returns original v4 result',api('persons/'+person+'/rename',rename),{'person_id':person,'replay':False})
        ctx.equal('rename replay is explicit',api('persons/'+person+'/rename',rename),{'person_id':person,'replay':True})
        ctx.equal('rename retains original name once',owner.rows('SELECT name FROM person_names WHERE person=?',person),[('original owner',)])
        before=api('persons/'+person)
        api('persons/'+person+'/disable',request(expected_revision=before['revision']-1),409)
        disable=request(expected_revision=before['revision'])
        disabled=api('persons/'+person+'/disable',disable)
        ctx.equal('disabled person is actually disabled',api('persons/'+person)['enabled'],False)
        ctx.equal('same disable replays before revision check',api('persons/'+person+'/disable',disable),disabled)
        api('persons/'+person+'/enable',request(expected_revision=api('persons/'+person)['source_revision']))
        # Current device grants follow the canonical root, not the device's claimed role.
        pair=request()
        code=api('persons/'+person+'/client-pair',pair)
        ctx.equal('one-time code absent on replay',api('persons/'+person+'/client-pair',pair)['code'],None)
        status, paired=wire(owner.svc.address,'/client/v1/pair','',{'code':code['code'],'device_label':'identity test'})
        ctx.equal('actual first-party device paired',status,200)
        device=paired['data']; bearer=device['token']
        api('persons/'+person,expected=403,selected=bearer)
        api('persons/'+person+'/superuser/grant',request(expected_revision=api('persons/'+person)['revision']))
        ctx.equal('current superuser device reads actual current person',api('persons/'+person,selected=bearer)['id'],person)
        binding_request=request(expected_revision=api('persons/'+person)['revision'],platform='qq',external_account_id='3701',display_name='binding source')
        bound=api('persons/'+person+'/bindings',binding_request)
        binding=bound['resource_id']
        original=api('bindings/'+binding)
        ctx.equal('binding owns the original person',original['person_id'],person)
        ctx.check('binding known start is ISO time',isinstance(original['started_at'],str) and 'T' in original['started_at'])
        unknown=owner.op('account','open','qq','compact','3702',2,'--person',person)['assignment']
        ctx.equal('unknown assignment start remains unknown',api('bindings/'+unknown)['started_at'],None)
        ctx.equal('new binding replay retains stage',api('persons/'+person+'/bindings',binding_request),bound)
        ctx.equal('actual external-account filter',api('bindings?platform=qq&external_account_id=3701')['items'][0]['id'],binding)
        api('bindings/'+binding+'/unbind',request(expected_revision=original['revision']),403,selected=bearer)
        ctx.equal('denied operator-only mutation leaves stage active',api('bindings/'+binding)['status'],'active')
        api('bindings/'+binding+'/disable',request(expected_revision=original['revision']))
        api('bindings/'+binding+'/enable',request(expected_revision=original['revision']),409)
        api('bindings/'+binding+'/enable',request(expected_revision=api('bindings/'+binding)['revision']))
        target=api('persons',request(expected_revision=0,display_name='target'))['resource_id']
        transfer=request(to_person=target)
        transferred=api('bindings/'+binding+'/transfer',transfer)
        current=transferred['binding_id']
        ctx.check('transfer creates a different stage',current!=binding)
        ctx.equal('old assignment original person never changes',api('bindings/'+binding)['person_id'],person)
        ctx.equal('old assignment ended',api('bindings/'+binding)['status'],'ended')
        ctx.equal('new stage actual target',api('bindings/'+current)['person_id'],target)
        ctx.equal('same transfer returns original successor',api('bindings/'+binding+'/transfer',transfer)['binding_id'],current)
        unbind=request(expected_revision=api('bindings/'+current)['revision'])
        ended=api('bindings/'+current+'/unbind',unbind)
        ctx.equal('OS-deployed operator can actually unbind',ended['effective_state']['status'],'ended')
        ctx.equal('unbind replay retains original revision',api('bindings/'+current+'/unbind',unbind),ended)
        api('bindings/'+current+'/enable',request(expected_revision=ended['revision']),409)
        # A disabled alias and disabled root are independently restored by the original enable route.
        owner.op('person','set-enabled',person,'false')
        merge=request(to_person=target)
        api('persons/'+person+'/merge',merge,422)
        ctx.equal('a superuser is not merged into a person who is none',api('persons/'+person)['id'],person)
        api('persons/'+target+'/superuser/grant',request(expected_revision=api('persons/'+target)['revision']))
        api('persons/'+person+'/merge',merge)
        before=api('persons/'+person)
        ctx.equal('merge retains disabled original alias',before['source_enabled'],False)
        api('persons/'+target+'/disable',request(expected_revision=before['revision']))
        api('persons/'+person+'/enable',request(expected_revision=before['source_revision']))
        after=api('persons/'+person)
        ctx.check('enable restores both original alias and current root',after['source_enabled'] and after['enabled'])
        api('persons/'+target+'/superuser/revoke',request(expected_revision=after['revision']))
        api('persons/'+target,expected=403,selected=bearer)
        revoke=request()
        revoked=api('devices/'+device['device_id']+'/revoke',revoke)
        ctx.equal('actual original device revoke result',revoked,{'device_id':device['device_id'],'revoked':True,'replay':False})
        ctx.equal('revoke receipt survives retry',api('devices/'+device['device_id']+'/revoke',revoke)['replay'],True)
        ctx.equal('revocation blocks existing browser token',wire(owner.svc.address,'/client/v1/character',bearer)[0],401)
        # Command credentials lie in a file outside the database: here one nobody can read.
        secrets=owner.svc.data/'command.secrets.json'
        secrets.write_text('{"'+target+'":'); secrets.chmod(0o600)
        forget=request()
        api('persons/'+target+'/forget',forget,503)
        ctx.equal('a forget is pending while command secrets remain',api('operations/'+forget['request_id'])['status'],'pending')
        report=owner.op('privacy','command-secrets')
        ctx.equal('the Host names the file and says it is not clear',[report['file'],report['cleared'],report['pending']],[str(secrets.absolute()),False,2])
        kept={'KEPT':{'value':'another person'}}
        secrets.write_text(json.dumps({target:{'KEY':{'value':'root'}},person:{'KEY':{'value':'merged'}},'other':kept}))
        owner.until(lambda: owner.rows('SELECT count(*) FROM pending_secret_erasures')==[(0,)])
        ctx.equal('the forget is complete once they are gone',api('operations/'+forget['request_id'])['status'],'succeeded')
        ctx.equal('the Host itself retries and clears the whole merged family, and no one else',json.loads(secrets.read_text()),{'other':kept})
        ctx.equal('the rewritten file stays private',secrets.stat().st_mode & 0o777,0o600)
        secrets.write_text(json.dumps({target:{'KEY':{'value':'stored late'}},'other':kept}))
        ctx.equal('a secret stored after its owner was forgotten is taken out on request',
                  [owner.op('privacy','command-secrets')['cleared'],json.loads(secrets.read_text())],[True,{'other':kept}])
        forgotten=api('persons/'+target+'/forget',forget)
        ctx.check('forget invokes actual closure',forgotten['deleted'] and 'managed_storage' in forgotten)
        ctx.equal('erase scrubs private identity receipt',api('operations/'+rename['request_id'])['status'],'succeeded')
        values=owner.rows("SELECT value FROM core_meta WHERE key LIKE 'control-receipt:%'")
        ctx.check('forgotten names and account labels absent from stored receipt results',all('binding source' not in v[0] and 'renamed owner' not in v[0] for v in values))
        ctx.equal('forgotten old aliases removed',owner.rows('SELECT name FROM person_names WHERE person=?',person),[])
        ctx.equal('forgotten binding label removed',api('bindings/'+binding)['display_name'],'')
        api('persons/'+target+'/enable',request(expected_revision=api('persons/'+target)['revision']),409)
    with owner.svc.running(environment=env):
        ctx.equal('cold restart preserves exact create receipt metadata',api('operations/'+create['request_id'])['result_resource_id'],person)
        ctx.equal('cold restart preserves ended stage',api('bindings/'+current)['status'],'ended')
        secrets.unlink()
        store_through_the_host(ctx,owner,secrets)
    # The file a deployment used before an upgrade gave the Host its own model file.
    earlier=owner.svc.data.parent/'webui-config'/'command.secrets.json'
    earlier.parent.mkdir(exist_ok=True)
    earlier.write_text(json.dumps({target:{'KEY':{'value':'left behind'}},'other':kept})); earlier.chmod(0o600)
    with owner.svc.running(environment=env):
        owner.until(lambda: owner.rows('SELECT count(*) FROM pending_secret_erasures')==[(0,)])
        ctx.equal('a start clears the file an earlier model file had beside it',json.loads(earlier.read_text()),{'other':kept})
        leaving=api('persons',request(expected_revision=0,display_name='leaving'))['resource_id']
        earlier.write_text('{"'+leaving+'":')
        forget=request()
        api('persons/'+leaving+'/forget',forget,503)
        report=owner.op('privacy','command-secrets')
        ctx.equal('one earlier file that cannot be cleared keeps the forget open, and is named',
                  [report['cleared'],report['pending'],report['not_cleared']],[False,1,[str(earlier.absolute())]])
        ctx.equal('its operation is still pending',api('operations/'+forget['request_id'])['status'],'pending')
        owner.svc.command('operator','privacy','secret-place-gone',str(earlier.absolute()),accepted=False,name='a file that is there is not given up')
        earlier.parent.rename(earlier.parent.with_name('webui-config-away'))
        ctx.equal('nor does a folder that went away close it',owner.op('privacy','command-secrets')['cleared'],False)
        earlier.parent.with_name('webui-config-away').rename(earlier.parent)
        earlier.write_text(json.dumps({leaving:{'KEY':{'value':'late'}},'other':kept}))
        owner.until(lambda: owner.rows('SELECT count(*) FROM pending_secret_erasures')==[(0,)])
        ctx.equal('the forget is complete once every file is clear',
                  [api('operations/'+forget['request_id'])['status'],json.loads(earlier.read_text())],['succeeded',{'other':kept}])
    every_place(ctx,owner,env,target,kept)
    return {'person':person,'transferred_stage':current,'original_receipt':receipts[0], 'surface':'actual Admin HTTP and shared local operator', 'private_device_token_saved':False}
