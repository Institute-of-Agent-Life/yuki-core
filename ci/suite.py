"""Run every registered card on one native checkout. Only case processes overlap."""
import argparse
import hashlib
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import json
import os
from pathlib import Path
import sys
import unittest
import time

sys.dont_write_bytecode = True  # a formal run writes nothing into the checkout
from check import ROOT, keep_prepared, run_card


def run(out, one_builder=False):
    """Run every card into out. With one_builder, the cards that build run one at a time, as outside a held slot,
    and the rest two at a time; under a held slot, each then leaves the shared target as the prepared build."""
    out.mkdir(parents=True, exist_ok=False)
    cards = json.loads((ROOT / 'ci/checks.json').read_bytes())['cards']
    if not cards:
        raise ValueError('empty registry')
    results = {}
    started = time.monotonic()

    def one(card, prepared=None):
        print('Starting ' + card, flush=True)
        clock = time.monotonic()
        rc = run_card(argparse.Namespace(card=card, out=out / card / 'ci', fault=None), prepared)
        if prepared and builds[card] and one_builder and os.environ.get('YUKI_V4_LEASE'):
            # It ran alone, in the slot this suite holds: what it built for itself in the shared target goes before
            # the next card starts, on the prepared build alone. CORE-074's SDK probes were 111 MB (suite-165). A
            # card that failed, a timeout or a lost lease included, may have left a cargo writing there.
            if rc:
                print(f'{card} exited {rc}: the shared target keeps what it built', flush=True)
            else:
                keep_prepared(prepared[1])
        manifest = out / card / 'ci' / 'manifest.json'  # the evidence this run, and its K16 record, cover
        return {'exit_code': rc, 'seconds': round(time.monotonic() - clock, 3),
                'manifest_sha256': hashlib.sha256(manifest.read_bytes()).hexdigest() if manifest.is_file() else None}

    def save():
        pending = sorted(cards.keys() - results.keys())
        failed = [c for c, r in results.items() if r['exit_code']]
        ok = not pending and not failed
        summary = {'verified': ok, 'failed': failed, 'not_finished': pending, 'cards': results,
                   'registered': len(cards), 'workers': 2, 'seconds': round(time.monotonic() - started, 3)}
        (out / 'suite.json').write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
        return ok

    # Build both profiles before readers start, and retain the original stage logs in every card. A
    # card that measures the footprint prepares first: cold, after every generation is emptied, then
    # warm, in this run on this host; every other Rust card reuses that build under its own key.
    anchor = next((c for c, s in cards.items() if s.get('footprint')), None)
    if anchor is None:
        anchor = next((c for c, s in cards.items() if s.get('release')), None)
    if anchor is None:
        anchor = next((c for c, s in cards.items() if s.get('rust')), None)
    prepared = None
    save()
    if anchor:
        results[anchor] = one(anchor)
        save()
        if results[anchor]['exit_code']:
            return 1
        path = out / anchor / 'ci'
        receipt = json.loads((path / 'manifest.json').read_bytes())
        if receipt['status'] != 'verified' or receipt['card'] != anchor:
            raise ValueError('no verified native build')
        prepared = path, receipt

    # Start the slowest observed Windows cases first; new cards are always included. Outside a held
    # slot a card that builds takes the host's slot itself, which also sets this process's
    # environment, so it runs alone: the cards that build go first, one at a time, then the rest.
    # The Mac's linux-aarch64 suite asks for the same order (one_builder): its cards share one
    # container's tmpfs, where two that built together held both cards' temporaries at once.
    heavy = ['CORE-051', 'CORE-050', 'CORE-034', 'CORE-037', 'CORE-058', 'CORE-035', 'CORE-023']
    alone = one_builder or not os.environ.get('YUKI_V4_LEASE')
    builds = {card: alone and bool(cards[card].get('builds')) for card in cards}
    queue = sorted(cards.keys() - results.keys(),
                   key=lambda c: (not builds[c], heavy.index(c) if c in heavy else len(heavy), c))

    def fits(card):
        return not active if builds[card] else len(active) < 2 and not any(builds[c] for c in active.values())
    failed = False
    with ThreadPoolExecutor(max_workers=2) as pool:
        active = {}
        while True:
            while not failed and queue and fits(queue[0]):
                card = queue.pop(0)
                active[pool.submit(one, card, prepared)] = card
            if not active:
                break
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                card = active.pop(future)
                results[card] = future.result()
                failed |= bool(results[card]['exit_code'])
            save()
    return 0 if save() else 1


def guarded(out, host_name):
    """Run the suite in this host's build slot with the controlled environment and K16 observations.
    Everything checkable without side effects is checked before the slot is taken. Exits 0 only
    when the suite and the K16 stage both pass."""
    import os
    sys.path.insert(0, str(ROOT / 'ci/v4'))
    import budget
    if out.exists():
        print('output exists; choose a new attempt directory', file=sys.stderr)
        return 2
    if not json.loads((ROOT / 'ci/checks.json').read_bytes())['cards']:
        raise ValueError('empty registry')
    policy = budget.load_policy()
    cfg = budget.host(budget.load_roots(), host_name)
    root = cfg['controlled_root']
    name = {'macos': 'mac'}.get(cfg['platform'], cfg['platform'])
    stage_name = name + ':suite'
    runner = None
    if host_name == 'win':
        from win_docker import STAGE, container_runner
        runner = container_runner()
        stage_name = STAGE
    result = {}
    emptied = [Path(cfg['env_root']) / policy['controlled_env'][name] for name in budget.REGENERABLE]
    if any(out.resolve().is_relative_to(Path(path).resolve()) for path in emptied + [Path(root) / 'runs']):
        print('the output lies where the stage cleanup or reclaim empties; choose another', file=sys.stderr)
        return 2
    bound = {name + '_sha256': hashlib.sha256(path().read_bytes()).hexdigest()
             for name, path in (('policy', budget.policy_path), ('roots', budget.roots_path))}

    def stage():
        budget.fetch_crates(ROOT, dict(os.environ))  # a switch may have emptied the cache's downloads
        result['exit_code'] = run(out, one_builder=True) if runner else run(out)
        if result['exit_code']:
            raise RuntimeError('the suite exited ' + str(result['exit_code']))

    def save(record):  # also when Ctrl-C ends the stage
        record['exit_code'] = result.get('exit_code')
        summary = out / 'suite.json'  # binds the record to this run, its policy and roots for the merge gate
        try:
            record['suite_sha256'] = hashlib.sha256(summary.read_bytes()).hexdigest()
        except OSError:
            record['suite_sha256'] = None
        record.update(bound)
        if runner:
            record['runner'] = runner
        record['validation'] = budget.validate(record, policy)
        out.parent.mkdir(parents=True, exist_ok=True)  # a refused run never created it
        (out.parent / (out.name + '-k16-stage.json')).write_text(json.dumps(record, indent=2) + '\n',
                                                                 encoding='utf-8')

    env_root = cfg['env_root']
    with budget.Lease(cfg['lock'], 'core:suite', policy, cfg) as lease:
        os.environ.update(budget.controlled_env(policy, root, env_root), **budget.toolchain_env(cfg),
                          YUKI_V4_HOST=cfg['name'], YUKI_V4_LEASE=lease.token)
        record = budget.stage(stage_name, stage, lambda: budget.observe_host(cfg), policy,
                              reclaim=lease.reclaim, lease=lease, save=save, switch=lease.reclaim_inactive,
                              cleanup=lambda: budget.empty(env_root / policy['controlled_env']['TMPDIR']))
    print(json.dumps({'k16': record['status'], 'peak_observed': record['peak_observed'],
                      'post_cleanup': record['post_cleanup'], 'problems': record['problems']}))
    return 0 if (record['exit_code'] == 0 and record['status'] == 'pass' and not record['validation']
                 and record.get('suite_sha256')) else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--k16', metavar='HOST', help='run under the K16 guard (win via ci/win_docker.py, mac, hjw)')
    parser.add_argument('--one-builder', action='store_true',
                        help='run the cards that build one at a time, also under a held slot')
    arguments = parser.parse_args()
    output = arguments.out.resolve()
    tests = unittest.defaultTestLoader.discover(str(ROOT / "ci"), pattern="test_*.py")
    if not unittest.TextTestRunner().run(tests).wasSuccessful():
        sys.exit(1)
    sys.exit(guarded(output, arguments.k16) if arguments.k16 else run(output, arguments.one_builder))
