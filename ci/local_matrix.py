"""Verify the remote Linux x86-64 Docker suite on ssh win for the current PR merge."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

from assertions import platform_of
from win_budget import storage_record
from source import digest, source_identity

sys.path.insert(0, str(Path(__file__).resolve().parent / 'v4'))
import budget  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
REPO = 'Institute-of-Agent-Life/yuki-core'
CONTEXT = 'local-ci/win-docker'
RECIPE = "ci/v4/docker/win-amd64.Dockerfile"
PLATFORM = "linux-x86_64"
STAGE = "win-docker:suite"


def runner(image_id, recipe_sha256):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id or ""):
        raise ValueError("expected an immutable Docker image ID")
    return dict(host="win", engine="docker", platform="linux/amd64", image_id=image_id,
                recipe_sha256=recipe_sha256)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify_k16(directory, rules, suite_raw):
    """The received K16 stage may be inside the suite or beside it.
    It must be the gated platform's suite stage and name the digests of this run's suite.json and of the
    checkout's own policy and roots, by which it measured; its stage must have passed, within H at
    every observation, and reclaimed first if it began over the warning line."""
    policy = rules['policy']
    found = [p for p in (directory / 'k16-stage.json', directory.parent / (directory.name + '-k16-stage.json'))
             if p.is_file()]
    require(len(found) == 1, f'{PLATFORM}: no single K16 stage record for the suite')
    raw = found[0].read_bytes()
    record = json.loads(raw)
    require(record.get('stage') == STAGE and record.get('h_bytes') == policy['hard_limit_bytes']
            and record.get('warning_bytes') == policy['warning_bytes'] and record.get('suite_sha256') == digest(suite_raw)
            and record.get('policy_sha256') == rules['policy_sha256']
            and record.get('roots_sha256') == rules['roots_sha256'], f'{PLATFORM}: the K16 stage record is not this run\'s')
    first = budget.opening(record)  # after the platform switch when the stage made one; validate() checks it
    require(isinstance(first, int) and (first <= policy['warning_bytes'] or record.get('reclaimed') is True),
            f'{PLATFORM}: the K16 stage began over the warning line without a reclaim')
    require(record.get('status') == 'pass' and record.get('exit_code') == 0 and record.get('over_h') is False
            and type(record.get('peak_observed')) is int
            and 0 <= record['peak_observed'] <= policy['hard_limit_bytes']
            and not budget.validate(record, policy), f'{PLATFORM}: the K16 stage did not pass')
    return {'k16_sha256': digest(raw), 'runner': record.get('runner'), 'peak_observed': record['peak_observed'],
            'post_cleanup': record['post_cleanup']}


def rules_of(checkout):
    """The card registry and the budget rules of the checkout under review, as verify_suite takes them."""
    policy, roots = ((checkout / 'ci/v4' / name).read_bytes() for name in ('budget-policy.json', 'roots.json'))
    return ((checkout / 'ci/checks.json').read_bytes(),
            {'policy': json.loads(policy), 'policy_sha256': digest(policy), 'roots_sha256': digest(roots)})


def verify_suite(directory, source, registry, rules):
    suite_raw = (directory / 'suite.json').read_bytes()  # read once: the record, cards and receipt share it
    k16 = verify_k16(directory, rules, suite_raw)
    suite = json.loads(suite_raw)
    cards = json.loads(registry)['cards']
    require(cards and suite['verified'] is True and suite['registered'] == len(cards)
            and set(suite['cards']) == set(cards) and not suite['failed']
            and not suite['not_finished'], f'{PLATFORM}: incomplete suite')
    # The SSH launcher writes this only after docker run has exited successfully. Bind it to
    # the container's observations, both returned files and this checkout's exact recipe.
    receipt = json.loads((directory / 'win-docker.json').read_bytes())
    expected = runner(receipt.get('image_id'), source['files'][RECIPE])
    usage = receipt.get('storage', {})
    trace = json.loads((directory / 'rust-usage.json').read_bytes())
    storage = storage_record(usage.get('before_bytes'), usage.get('after_bytes'), k16['peak_observed'],
                             trace, usage.get('previous_peak'))
    require(k16['runner'] == expected and receipt == dict(expected, storage=storage, k16_sha256=k16['k16_sha256'],
            suite_sha256=digest(suite_raw)), 'wrong ssh win Docker receipt or container')
    manifests = {}
    for card, result in suite['cards'].items():
        folder = directory / card / 'ci'
        raw = (folder / 'manifest.json').read_bytes()
        require(result.get('manifest_sha256') == digest(raw), f'{PLATFORM}/{card}: not the manifest this suite ran')
        m = json.loads(raw)
        require(m['card'] == card and platform_of(m) == PLATFORM
                and m.get('k16_environment') == {'host': 'win', 'problems': []}
                and m['source']['commit'] == source['commit'] and not m['source']['dirty']
                and m['source']['tree_sha256'] == source['tree_sha256']
                and m['source']['files'] == source['files']
                and m['lock_sha256'] == digest(registry), f'{PLATFORM}/{card}: wrong source or platform')
        require(result['exit_code'] == m['exit_code'] == 0 and m['status'] == 'verified'
                and not m['failure'] and m['assertions'] and all(a['passed'] is True for a in m['assertions'])
                and cards[card]['artifact'] in m['artifacts'], f'{PLATFORM}/{card}: unverified card')
        for name, sha in m['artifacts'].items():
            path = (folder / name).resolve()
            require(path.is_relative_to(folder.resolve()) and path.is_file()
                    and digest(path.read_bytes()) == sha, f'{PLATFORM}/{card}: invalid evidence {name}')
        manifests[card] = digest(raw)
    return {'platform': PLATFORM, 'cards': len(cards), 'seconds': suite['seconds'], 'storage': storage, **k16,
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


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('pr', type=int)
    parser.add_argument('--checkout', type=Path, default=ROOT)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--win-docker', required=True, type=Path, metavar='SUITE')
    parser.add_argument('--publish', action='store_true', help='write the ssh win Docker status to the PR')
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
    result = verify_suite(args.win_docker, source, *rules_of(checkout))
    proof = {'pr': args.pr, 'base': parents[0], 'head': parents[1], 'merge': source['commit'],
             'tree_sha256': source['tree_sha256'], 'platforms': [result]}
    data = json.dumps(proof, indent=2).encode() + b'\n'
    if args.out.exists():
        require(args.out.read_bytes() == data, 'receipt already exists for a different run')
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open('xb') as f:
            f.write(data)
    if args.publish or args.merge:
        current()
        context = CONTEXT
        description = f"{result['cards']} cards, merge {source['commit'][:12]}, receipt {digest(data)[:12]}"
        status = api('statuses/' + parents[1], '--method', 'POST', '-f', 'state=success',
                     '-f', 'context=' + context, '-f', 'description=' + description)
        require(status['state'] == 'success' and status['context'] == context, 'status write failed')
    if args.merge:
        current()
        subprocess.run(['gh', 'pr', 'merge', str(args.pr), '--repo', REPO, '--merge',
                        '--match-head-commit', parents[1]], check=True)
    print(args.out, digest(data))


if __name__ == '__main__':
    main()
