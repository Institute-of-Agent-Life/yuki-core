"""Normal authority and paid-chain sequence, then actual interrupted file commits."""
import hashlib
import json
import os
import time
import uuid
from datetime import datetime
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from tests.harness.compact import Owner, call, reply
from tests.harness.crash import kill_writer
from tests.peers.chat.recorder import Recorder
from tests.harness.cargo_target import cargo_binary


def identity():
    return str(uuid.uuid4())


def wire(address, path, token, body=None, method=None):
    req = Request('http://' + address + path, method=method,
                  headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token},
                  data=None if body is None else json.dumps(body).encode())
    try:
        with urlopen(req, timeout=12) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


def character(ctx, results):
    with Recorder() as http:
        owner = Owner(ctx, 'control-character', 20)
        owner.config(http)
        cfg = owner.svc.data / 'yuki.toml'
        cfg.write_text('operator_registry_file="operators.toml"\nbot_aliases=[" Yuki ","雪","","雪"]\n' + cfg.read_text())
        writer = 'fixture-control-writer-token-0000000000000000'
        reader = 'fixture-control-reader-token-0000000000000000'
        registry = owner.svc.data / 'operators.toml'
        registry.write_text('[[operators]]\nprincipal_id="' + identity() + '"\ntoken_env="CONTROL_WRITER"\n'
                            'capabilities=["control.character.read","control.character.mutate","control.operation.read","control.health.read"]\n'
                            '[[operators]]\nprincipal_id="' + identity() + '"\ntoken_env="CONTROL_READER"\n'
                            'capabilities=["control.character.read"]\n')
        env = {**os.environ, 'CONTROL_WRITER': writer, 'CONTROL_READER': reader}
        with owner.svc.running(environment=env):
            code, document = wire(owner.svc.address, '/admin/v1/character', reader)
            ctx.equal('restricted operator reads public character', code, 200)
            initial = document['data']
            initial_identity=owner.op('control','read','character.identity')
            ctx.equal('public identity uses canonical name and deduplicated deployment aliases',initial_identity['aliases'],['Yuki','雪'])
            ctx.equal('local CLI and Admin share the original role',
                      owner.op('control', 'read', 'character.get'), initial)
            ctx.equal('character read grant does not grant health access', wire(owner.svc.address, '/admin/v1/health', reader)[0], 403)
            for suffix in ('', '/apply', '/secrets', '/test', '/discover'):
                url = '/admin/v1/models' + suffix
                payload = {} if suffix else None
                ctx.equal('unknown model credential before profile lookup ' + url,
                          wire(owner.svc.address, url, identity(), payload)[0], 401)
                ctx.equal('model scope required before profile lookup ' + url,
                          wire(owner.svc.address, url, reader, payload)[0], 403)
            code, health = wire(owner.svc.address, '/admin/v1/health', writer)
            ctx.equal('operator health endpoint is available', code, 200)
            modules = {v['name']:v for v in health['data']}
            ctx.check('health observes actual Main scheduler', modules['work']['running'] and modules['automation']['running'])
            work = modules['work']
            ctx.equal('no operational history before first admission',
                      [work[field] for field in ('active_work_count', 'active_wait_count',
                                                 'pending_oldest_seconds', 'active_wait_oldest_seconds')]
                      + [modules['automation']['active_count']], [0] * 5)
            audit = modules['memory_consistency']
            ctx.equal('fresh authorized consistency counts',
                      (audit['active_contested_count'], audit['superseded_without_chain_count']), (0, 0))
            dream = modules['memory_dream_worker']
            ctx.equal('fresh authorized Dream detail',
                      (dream['run_count'], dream['last_run_status'], dream['recent_runs']), (0, None, []))
            reflection = modules['memory_self_reflection']
            ctx.equal('fresh authorized reflection detail has no fabricated work',
                      (reflection['enabled'], reflection['running'], reflection['calls_today'],
                       reflection['last_run_status'], reflection['backlog']['provider_requests']),
                      (False, False, 0, None, []))
            with urlopen('http://' + owner.svc.address + '/healthz', timeout=5) as response:
                public = json.load(response)
            ctx.equal('public probe exposes only reflection runtime flags',
                      public['memory_self_reflection'], {'enabled': False, 'running': False})
            ctx.check('public probe sees both running workers',
                      public['runtime_work']['running'] and public['automation_worker_running'])
            ctx.check('public health omits historical and administrative detail',
                      not {'memory_consistency', 'memory_dream_worker', 'recent_runs', 'active_count'}.intersection(public)
                      and not {'active_work_count', 'pending_oldest_seconds', 'active_wait_count',
                               'active_wait_oldest_seconds'}.intersection(public['runtime_work']))
            ctx.check('public health sees the live wait poll and scheduler flags',
                      public['runtime_work']['wait_running'] and public['runtime_work']['chat_admission_enabled']
                      and isinstance(public['runtime_work']['phase_timings'], dict))
            original = owner.human('keep the original identity and SOUL after operator edit')
            before, answer = owner.wire(http)
            change = {'request_id': identity(), 'expected_revision': initial['revision'], 'display_name': '新名稱'}
            ctx.equal('read-only operator cannot become a writer',
                      wire(owner.svc.address, '/admin/v1/character', reader, change, 'PATCH')[0], 403)
            code, changed = wire(owner.svc.address, '/admin/v1/character', writer, change, 'PATCH')
            ctx.equal('authorized character write', code, 200)
            ctx.equal('presentation edit keeps permanent character ID', changed['data']['id'], initial['id'])
            current_identity=owner.op('control','read','character.identity')
            ctx.equal('role rename immediately changes current identity aliases',current_identity['aliases'],['新名稱','Yuki','雪'])
            ctx.equal('identity aliases use the permanent role ID',current_identity['id'],initial['id'])
            ctx.equal('same role request replays original result',
                      wire(owner.svc.address, '/admin/v1/character', writer, change, 'PATCH')[1], changed)
            ctx.equal('same revision cannot overwrite newer role',
                      wire(owner.svc.address, '/admin/v1/character', writer, {**change, 'request_id': identity()}, 'PATCH')[0], 409)
            soul = owner.op('control', 'read', 'character.soul.read')
            save = {'request_id': identity(), 'expected_revision': soul['revision'], 'content': 'NEW SOUL {{name}}'}
            code, saved = wire(owner.svc.address, '/admin/v1/character/soul', writer, save, 'PUT')
            ctx.equal('SOUL write and reload share one original receipt', code, 200)
            ctx.equal('SOUL activation equals committed bytes', saved['data']['active_revision'], 'sha256:' + hashlib.sha256(save['content'].encode()).hexdigest())
            reply(answer, calls=[call('original-time', 'set_short_note', {'slot': 1, 'text': 'time'})])
            continuation, answer = owner.wire(http)
            ctx.equal('paid continuation retains original SOUL and role', continuation['messages'][0], before['messages'][0])
            reply(answer, 'done')
            owner.finished(original)
            newer = owner.human('new request must use newly saved role')
            after, answer = owner.wire(http)
            ctx.check('next logical activation sees new role and SOUL', 'NEW SOUL 新名稱' in after['messages'][0]['content'])
            reply(answer, 'done')
            owner.finished(newer)
            code, receipt = wire(owner.svc.address, '/admin/v1/operations/' + save['request_id'], writer)
            ctx.equal('original operation is readable by its issuer', code, 200)
            ctx.check('operation reader omits staged body', 'NEW SOUL' not in json.dumps(receipt))
            original_registry = registry.read_text()
            registry.write_text(original_registry.replace('"control.character.read"', '"control.preference.read"'))
            ctx.equal('already open management screen stops after revocation',
                      wire(owner.svc.address, '/admin/v1/character', reader)[0], 403)
            registry.write_text(original_registry)
            results['character'] = {'before': initial, 'after': changed['data'], 'soul_receipt': saved['data']}
        with owner.svc.running(environment=env):
            ctx.equal('role identity survives restart', owner.op('control', 'read', 'character.get')['id'], initial['id'])
            ctx.equal('cold identity retains deployment aliases and canonical new name',owner.op('control','read','character.identity'),current_identity)
            ctx.equal('saved SOUL is active after cold restart', owner.op('control', 'read', 'character.soul.read')['active_revision'], saved['data']['active_revision'])
    for phase in ('soul-prepared-before-rename', 'soul-renamed-before-activation'):
        owner = Owner(ctx, phase, 20)
        with owner.svc.running():
            original = owner.op('control', 'read', 'character.soul.read')
        body = {'request_id': identity(), 'expected_revision': original['revision'], 'content': 'recovered ' + phase}
        kill_writer(ctx, owner.svc.data, 'soul_crash_child', phase, {'YUKI_SOUL_TEST_BODY': json.dumps(body)})
        stamp = (owner.svc.data / 'SOUL.md').stat().st_mtime_ns
        with owner.svc.running():
            pending = owner.op('control', 'read', 'character.soul.read')
            ctx.equal('interrupted save retains previously active SOUL', pending['active_revision'], original['active_revision'])
            applied = owner.op('control', 'write', 'character.soul.save', json.dumps(body))
            ctx.equal('same operation recovers and remains immutable', owner.op('control', 'write', 'character.soul.save', json.dumps(body)), applied)
            if phase == 'soul-renamed-before-activation':
                ctx.equal('known file rename is never repeated', (owner.svc.data / 'SOUL.md').stat().st_mtime_ns, stamp)
            ctx.equal('recovered activation matches original intended bytes', applied['revision'], 'sha256:' + hashlib.sha256(body['content'].encode()).hexdigest())
            results[phase] = applied


def admin_routes(ctx):
    owner = Owner(ctx, 'control-platforms', 20)
    path = owner.svc.data
    config = path / 'yuki.toml'
    config.write_text('operator_registry_file="operators.toml"\n' + config.read_text())
    reader = identity()
    writer = identity()
    user = ['control.config.file.content.read']
    manager = user + ['control.config.file.mutate', 'identity.client.pair', 'identity.client.revoke',
                      'control.operation.read']
    (path / 'operators.toml').write_text(''.join(
        '[[operators]]\nprincipal_id="' + identity() + '"\ntoken_env="' + name + '"\ncapabilities=' +
        json.dumps(caps) + '\n' for name, caps in [('ADMIN_READ', user), ('ADMIN_WRITE', manager)]))
    env = dict(os.environ, ADMIN_READ=reader, ADMIN_WRITE=writer)

    def api(route, body=None, *, token=writer, status=200, problem=None, method=None):
        code, data = wire(owner.svc.address, '/admin/v1/' + route, token, body, method)
        ctx.equal('Admin ' + route + ' status', code, status)
        if problem:
            ctx.equal('Admin ' + route + ' denial', data['problem']['code'], problem)
        return data.get('data')

    def request(**values):
        return dict(request_id=identity(), **values)

    with owner.svc.running(environment=env):
        api('models/oauth', token=identity(), status=401, problem='unauthenticated')
        api('models/oauth', token=reader, status=503, problem='unavailable')
        for action in ('login', 'complete', 'logout'):
            target = 'models/oauth/isolated/' + action
            body = {'callback_url': 'http://127.0.0.1/isolated'} if action == 'complete' else None
            api(target, body, token=reader, method='POST', status=403, problem='forbidden')
            api(target, body, method='POST', status=503, problem='unavailable')
        api('models/oauth/INVALID/login', method='POST', status=422)
        api('models/oauth/isolated/complete', {}, status=422)

        asked = time.time()
        issued = {purpose: api('persons/' + owner.actor + '/client-pair', request(purpose=purpose))
                  for purpose in ('chat', 'connector')}
        ctx.equal('a code an administrator issues over the Admin API lasts a day, for either purpose',
                  [purpose for purpose, value in issued.items() if not 86_390
                   <= datetime.fromisoformat(value['expires_at']).timestamp() - asked <= 86_460], [])
        code = issued['chat']['code']
        status, device = wire(owner.svc.address, '/client/v1/pair', '', {'code': code, 'device_label': 'temporary'})
        ctx.equal('device paired', status, 200)
        device_id = device['data']['device_id']
        base = 'devices/' + device_id
        api(base + '/delete', request(), token=reader, status=403)
        api(base + '/delete', request(), status=409, problem='precondition_failed')
        api(base + '/revoke', request())
        deletion = request()
        result = api(base + '/delete', deletion)
        ctx.equal('deleted only after revocation', result, dict(device_id=device_id, deleted=True, replay=False))
        ctx.equal('deleted result replays', api(base + '/delete', deletion), dict(result, replay=True))
        api(base + '/delete', request(), status=404)

        view = api('platforms', token=reader)
        ctx.equal('empty bundle', view['revision'], 0)
        ctx.equal('known platforms', sorted(view['platforms']), ['feishu', 'lark', 'qq', 'qq_official', 'telegram'])
        ctx.check('QQ remains deployment-only', not view['platforms']['qq']['savable'])
        change = request(platform='feishu', expected_revision=0, enabled=False, settings={'app_id': ' app '})
        api('platforms/apply', change, token=reader, status=403)
        api('platforms/apply', change, status=422)
        api('platforms/apply', dict(change, platform='qq', request_id=identity()), status=422)
        marker = identity()
        save = dict(change, request_id=identity(), secrets={'app_secret': marker})
        receipt = api('platforms/apply', save)
        ctx.equal('configuration saved for restart', receipt['effective_state']['status'], 'saved_pending_restart')
        ctx.equal('request replay', api('platforms/apply', save), receipt)
        api('platforms/apply', dict(save, enabled=True), status=409, problem='request_conflict')
        api('platforms/apply', dict(save, request_id=identity()), status=409, problem='version_conflict')
        projection = api('platforms', token=reader)
        item = projection['platforms']['feishu']
        ctx.equal('saved setting', item['settings'], {'app_id': 'app'})
        ctx.check('configured but inactive', item['configured'] and not item['enabled'])
        ctx.equal('only secret names are public', item['saved_secrets'], ['app_secret'])
        operation = api('operations/' + save['request_id'])
        ctx.equal('receipt revision', operation['result_revision'], projection['revision'])
        ctx.check('private values absent from responses and receipts',
                  marker not in json.dumps([projection, receipt, operation, owner.rows(
                      "SELECT value FROM core_meta WHERE key LIKE 'control-receipt:%'")]))
        private = path / 'platforms.secrets.json'
        ctx.check('private sidecar', private.stat().st_mode & 0o077 == 0 and
                  marker not in (path / 'platforms.toml').read_text())
        digest = hashlib.sha256(hashlib.sha256((path / 'platforms.toml').read_bytes()).digest() +
                                hashlib.sha256(private.read_bytes()).digest()).hexdigest()
        ctx.equal('compatible bundle revision', projection['revision'], int(digest[:13], 16) + 1)
    with owner.svc.running(environment=env):
        ctx.equal('restart preserves device receipt', api(base + '/delete', deletion), dict(result, replay=True))
        ctx.equal('restart preserves platform receipt', api('platforms/apply', save), receipt)
        ctx.equal('restart preserves settings', api('platforms')['platforms']['feishu'], item)
        cleared = request(platform='feishu', expected_revision=receipt['revision'], enabled=False,
                          settings={'app_id': ''}, secrets={'app_secret': ''})
        api('platforms/apply', cleared)
        ctx.check('secret deletion survives reread', not api('platforms')['platforms']['feishu']['configured']
                  and marker not in private.read_text())
    return dict(device_deleted=True, platform_roundtrip=True, oauth='provider_unavailable', external_calls=0)


def run(ctx):
    from tests.harness.control_sdk import prepare
    phases=[]
    def measured(name, operation, *args):
        started=time.monotonic()
        phase={'name':name,'status':'running'};phases.append(phase)
        ctx.write('control-phase-timings.json',phases)
        try:
            result=operation(*args)
        except BaseException:
            phase.update(status='failed',seconds=round(time.monotonic()-started,6))
            ctx.write('control-phase-timings.json',phases)
            raise
        phase.update(status='passed',seconds=round(time.monotonic()-started,6))
        ctx.write('control-phase-timings.json',phases)
        return result
    results = {"sdk": measured('installed-sdk-consumers',prepare,ctx)}
    measured('character-and-recovery',character,ctx,results)
    results['admin_routes'] = measured('admin-routes', admin_routes, ctx)
    from tests.harness.control_config import run as configuration
    results['plugin_configuration'] = measured('plugin_configuration',configuration,ctx,wire)
    from tests.harness.control_discovery import run as discovery
    results['plugin_discovery'] = measured('plugin_discovery',discovery,ctx,wire)
    from tests.harness.control_authority import run as authority
    results['host_authority'] = measured('host_authority',authority,ctx,wire)
    from tests.harness.control_trace import run as trace
    results['trace'] = measured('trace',trace,ctx,wire)
    from tests.harness.control_identity import run as identities
    results['identity'] = measured('identity',identities,ctx,wire)
    from tests.harness.control_usage import run as usage
    results['usage'] = measured('usage',usage,ctx,wire)
    from tests.harness.control_presence import run as presence
    results['presence'] = measured('presence',presence,ctx,wire)
    from tests.harness.control_work import run as work
    results['work'] = measured('work',work,ctx,wire)
    from tests.harness.control_model_probes import run as probes
    results['model_probes'] = measured('model_probes',probes,ctx,wire)
    from tests.harness.control_outbox import run as outbox
    results['outbox'] = measured('outbox',outbox,ctx,wire)
    from tests.harness.control_failure_receipts import run as failures
    results['deterministic_failures'] = measured('deterministic_failures',failures,ctx,wire)
    # Contract 41 retired get_my_capabilities and read_tool_artifact, the tools the permission
    # directory was read through.
    binary=cargo_binary(ctx.root)
    return {'phase':'implemented-unpublished-candidate','results':results,'paid_calls':0,
            'real_extension_consumption':False,'database_schema_revision':results['outbox']['database_schema_version'],
            'binary_sha256':hashlib.sha256(binary.read_bytes()).hexdigest(),
            'host_idl_sha256':hashlib.sha256((ctx.root/'sdk/rust/src/host-preview.json').read_bytes()).hexdigest(),
            'control_schema_sha256':hashlib.sha256((ctx.root/'protocol/plugin/control/methods.json').read_bytes()).hexdigest(),
            'admin_openapi_sha256':hashlib.sha256((ctx.root/'protocol/baseline-v4/admin-openapi.json').read_bytes()).hexdigest(),
            'validated_control_methods':['control.read','control.write','plugin.config.get','plugin.secrets.get','plugin.observe'],
            'validated_action_families':['character','soul','plugin-configuration','plugin-lifecycle','plugin-discovery','outbox','person','binding','presence','work','model','usage','health','trace','operation'],
            'actual_sdk_consumers':['python-wheel','rust-crate']}
