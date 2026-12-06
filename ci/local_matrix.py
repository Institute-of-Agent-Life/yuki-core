"""Verify three native suites for the current GitHub PR merge checkout."""
import argparse
import json
from pathlib import Path
import subprocess

from source import digest, source_identity

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent / 'v4'))
import budget  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
REPO = 'Institute-of-Agent-Life/yuki-core'
PLATFORMS = {'macos': 'macOS-', 'linux': 'Linux-', 'windows': 'Windows-'}
STAGES = {'macos': 'mac:suite', 'linux': 'linux:suite', 'windows': 'windows:suite'}  # each runner's stage name


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify_k16(directory, platform, rules, suite_raw):
    """The suite's K16 stage record: hjw's runner keeps it in the suite's folder, the Mac's beside it.
    It must be this platform's suite stage and name the digests of this run's suite.json and of the
    checkout's own policy and roots, by which it measured; its stage must have passed, within H at
    every observation, and reclaimed first if it began over the warning line."""
    policy = rules['policy']
    found = [p for p in (directory / 'k16-stage.json', directory.parent / (directory.name + '-k16-stage.json'))
             if p.is_file()]
    require(len(found) == 1, f'{platform}: no single K16 stage record for the suite')
    raw = found[0].read_bytes()
    record = json.loads(raw)
    require(record.get('stage') == STAGES[platform] and record.get('h_bytes') == policy['hard_limit_bytes']
            and record.get('warning_bytes') == policy['warning_bytes'] and record.get('suite_sha256') == digest(suite_raw)
            and record.get('policy_sha256') == rules['policy_sha256']
            and record.get('roots_sha256') == rules['roots_sha256'], f'{platform}: the K16 stage record is not this run\'s')
    # The host after the platform switch, when the stage made one, else as the stage found it.
    seen = {o.get('at'): o.get('bytes') for o in reversed(record.get('observations') or []) if isinstance(o, dict)}
    first = seen.get('pre_stage_after_switch', seen.get('pre_stage'))
    require(isinstance(first, int) and isinstance(seen.get('pre_stage'), int)
            and (first <= policy['warning_bytes'] or record.get('reclaimed') is True),  # as budget.stage decides
            f'{platform}: the K16 stage began over the warning line without a reclaim')
    require(record.get('status') == 'pass' and record.get('exit_code') == 0 and record.get('over_h') is False
            and type(record.get('peak_observed')) is int
            and 0 <= record['peak_observed'] <= policy['hard_limit_bytes']
            and not budget.validate(record, policy), f'{platform}: the K16 stage did not pass')
    return {'k16_sha256': digest(raw), 'peak_observed': record['peak_observed'],
            'post_cleanup': record['post_cleanup']}


def verify_suite(directory, platform, source, registry, rules):
    suite_raw = (directory / 'suite.json').read_bytes()  # read once: the record, cards and receipt share it
    k16 = verify_k16(directory, platform, rules, suite_raw)
    suite = json.loads(suite_raw)
    cards = json.loads(registry)['cards']
    require(suite['verified'] is True and suite['registered'] == len(cards)
            and set(suite['cards']) == set(cards) and not suite['failed']
            and not suite['not_finished'], f'{platform}: incomplete suite')
    manifests = {}
    for card, result in suite['cards'].items():
        folder = directory / card / 'ci'
        raw = (folder / 'manifest.json').read_bytes()
        require(result.get('manifest_sha256') == digest(raw), f'{platform}/{card}: not the manifest this suite ran')
        m = json.loads(raw)
        require(m['card'] == card and m['platform'].startswith(PLATFORMS[platform])
                and m['source']['commit'] == source['commit'] and not m['source']['dirty']
                and m['source']['tree_sha256'] == source['tree_sha256']
                and m['source']['files'] == source['files']
                and m['lock_sha256'] == digest(registry), f'{platform}/{card}: wrong source or platform')
        require(result['exit_code'] == m['exit_code'] == 0 and m['status'] == 'verified'
                and not m['failure'] and m['assertions'] and all(a['passed'] is True for a in m['assertions'])
                and cards[card]['artifact'] in m['artifacts'], f'{platform}/{card}: unverified card')
        for name, sha in m['artifacts'].items():
            path = (folder / name).resolve()
            require(path.is_relative_to(folder.resolve()) and path.is_file()
                    and digest(path.read_bytes()) == sha, f'{platform}/{card}: invalid evidence {name}')
        manifests[card] = digest(raw)
    return {'platform': platform, 'cards': len(cards), 'seconds': suite['seconds'], **k16,
            'manifest_sha256': manifests, 'suite_sha256': digest(suite_raw)}


def api(endpoint, *args):
    return json.loads(subprocess.check_output(['gh', 'api', f'repos/{REPO}/{endpoint}', *args]))


def verify_pr(number, parents, tested_merge, merge_into_main):
    pr = api(f'pulls/{number}')
    base = pr['base']
    require(pr['state'] == 'open' and base['repo']['full_name'] == REPO
            and pr['head']['repo']['full_name'] == REPO
            and pr['head']['sha'] == parents[1] and pr['merge_commit_sha'] == tested_merge,
            'PR head, repository or prospective merge changed')
    if merge_into_main:
        require(base['ref'] == 'main', 'merge requires a main PR')
    # A stacked PR can retain its original base.sha after its parent lands.
    # Validate the tested first parent against the live target branch.
    live_base = api('git/ref/heads/' + base['ref'])['object']['sha']
    require(live_base == parents[0], 'target branch advanced after the tested merge')


def verify_hosted_windows(directory, source, url):
    receipt = json.loads((directory / 'hosted-run.json').read_bytes())
    require(receipt['merge_commit'] == source['commit'] and receipt['url'] == url
            and url == f"https://github.com/{REPO}/actions/runs/{receipt['run']}",
            'Windows Actions receipt belongs to a different run or merge')
    run = api(f"actions/runs/{receipt['run']}")
    require(run['head_sha'] == receipt['workflow_commit'] and run['html_url'] == url
            and run['path'] == '.github/workflows/check.yml'
            and run['run_attempt'] == receipt['attempt'] and run['conclusion'] == 'success',
            'Windows Actions run changed or did not succeed')
    job = api(f"actions/jobs/{receipt['job']}")
    require(job['run_id'] == receipt['run'] and job['conclusion'] == 'success'
            and job['labels'] == ['windows-latest'], 'Windows Actions job did not succeed')
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('pr', type=int)
    parser.add_argument('--checkout', type=Path, default=ROOT)
    parser.add_argument('--out', required=True, type=Path)
    for platform in PLATFORMS:
        parser.add_argument('--' + platform, required=True, type=Path)
    parser.add_argument('--windows-actions-url', help='link to the exact successful Windows run')
    parser.add_argument('--publish', action='store_true', help='write CI statuses to the PR')
    parser.add_argument('--merge', action='store_true', help='publish and merge a verified main PR')
    args = parser.parse_args()
    checkout = args.checkout.resolve()
    require(not (checkout / '.yuki-source.json').exists(), 'verification requires a clean Git checkout')
    source = source_identity(checkout)
    require(not source['dirty'], 'verification requires a clean Git checkout')
    parents = subprocess.check_output(['git', '-C', str(checkout), 'show', '-s', '--format=%P',
                                       source['commit']], text=True).split()
    require(len(parents) == 2, 'expected the PR merge commit')

    def current():
        verify_pr(args.pr, parents, source['commit'], args.merge)

    current()
    registry = (checkout / 'ci/checks.json').read_bytes()
    policy, roots = ((checkout / 'ci/v4' / name).read_bytes() for name in ('budget-policy.json', 'roots.json'))
    rules = {'policy': json.loads(policy), 'policy_sha256': digest(policy), 'roots_sha256': digest(roots)}  # under review
    results = [verify_suite(getattr(args, platform), platform, source, registry, rules) for platform in PLATFORMS]
    if args.windows_actions_url:
        results[-1]['github_actions'] = verify_hosted_windows(
            args.windows, source, args.windows_actions_url)
    proof = {'pr': args.pr, 'base': parents[0], 'head': parents[1], 'merge': source['commit'],
             'tree_sha256': source['tree_sha256'], 'platforms': results}
    data = json.dumps(proof, indent=2).encode() + b'\n'
    if args.out.exists():
        require(args.out.read_bytes() == data, 'receipt already exists for a different run')
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open('xb') as f:
            f.write(data)
    if args.publish or args.merge:
        current()
        for result in results:
            context = 'local-ci/' + result['platform']
            options = []
            if result.get('github_actions'):
                context = 'github-actions/windows'
                options = ['-f', 'target_url=' + result['github_actions']['url']]
            description = f"{result['cards']} cards, merge {source['commit'][:12]}, receipt {digest(data)[:12]}"
            status = api('statuses/' + parents[1], '--method', 'POST', '-f', 'state=success',
                         '-f', 'context=' + context, '-f', 'description=' + description, *options)
            require(status['state'] == 'success' and status['context'] == context, 'status write failed')
    if args.merge:
        current()
        subprocess.run(['gh', 'pr', 'merge', str(args.pr), '--repo', REPO, '--merge',
                        '--match-head-commit', parents[1]], check=True)
    print(args.out, digest(data))


if __name__ == '__main__':
    main()
