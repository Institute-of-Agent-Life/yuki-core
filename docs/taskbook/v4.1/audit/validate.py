#!/usr/bin/env python3
"""Offline v4.1 taskbook validation. No product build, disk cleanup or live test."""
from __future__ import annotations
import argparse
from collections import Counter
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sys

sys.dont_write_bytecode = True
from path_tools import build_review, expand_braces, split_top_level

ROOT = Path(__file__).resolve().parent.parent
AUDIT = ROOT / 'audit'
H, W = 3221225472, 2684354560
BACKENDS = {f'EXT-{n:03}' for n in [15,16,17,18,39,46,48,49,50,52,78]}
TS_ALLOWED = {'EXT-039','EXT-044','EXT-073','EXT-078'} | {f'DESK-{n:03}' for n in range(1,6)}
ORIGINAL_TESTS = ['duplicate_commit','missing_commit','altered_original_title','missing_migration',
    'missing_old_card','duplicate_EXT028','missing_K00_field','retired_prerequisite',
    'dependency_cycle','quota_plus_one_byte','wrong_wave','missing_full_card']


def read_json(path: Path):
    return json.loads(path.read_text(encoding='utf-8'))


def model() -> dict:
    mapping = read_json(AUDIT / 'document-map.json')
    m = {'mapping': mapping, 'docs': {n: (ROOT/n).read_text(encoding='utf-8') for n in mapping['documents']}}
    for key, filename in {
        'commits':'commit-dispositions.json','migrations':'migration-map.json','registry':'card-registry.json',
        'cards':'execution-cards.json','dag':'dependency-waves.json','budget':'budget-policy.json',
        'e2e':'e2e-matrix.json','paths':'path-review.json','path_delta':'path-review-delta.json',
        'reduction':'dependency-reduction.json','superseded':'superseded-cards.json',
        'preservation':'preservation-report.json','baseline':'v4.0-baseline-validation.json',
        'original_dag':'dependency-v4.0-reference.json','source_manifest':'source/MANIFEST.json',
        'desktop_lock':'desktop-integration-lock.json','desktop_observations':'desktop-remote-observations.json',
        'desktop_tail':'desktop-upstream-tail.json','desktop_paths':'desktop-paths.json'
    }.items(): m[key] = read_json(AUDIT/filename)
    m['original_commits'] = read_json(AUDIT/'source/upstream-yuki-delta/compare-329ca7c-to-HEAD.json')['commits']
    m['original_structure'] = (AUDIT/'source/upstream-yuki-delta/structure-and-migrations.txt').read_text(encoding='utf-8')
    return m


def ancestors(graph: dict, node: str, skip: tuple[str,str] | None = None) -> set[str]:
    seen = set()
    pending = [d for d in graph.get(node, []) if (node,d) != skip]
    while pending:
        dep = pending.pop()
        if dep in seen: continue
        seen.add(dep)
        pending.extend(d for d in graph.get(dep, []) if (dep,d) != skip and d not in seen)
    return seen


def redundant_edges(graph: dict) -> list[list[str]]:
    return [[n,d] for n in sorted(graph) for d in graph[n] if d in ancestors(graph,n,(n,d))]


def topology(graph: dict) -> tuple[list[list[str]], set[str]]:
    remaining, done, waves = set(graph), set(), []
    while remaining:
        ready = sorted(n for n in remaining if set(graph[n]) <= done)
        if not ready: break
        waves.append(ready); done.update(ready); remaining.difference_update(ready)
    return waves, remaining


HEX40=re.compile(r'[0-9a-f]{40}');HEX64=re.compile(r'[0-9a-f]{64}');OS_ARCH=re.compile(r'(macos|linux|windows)-(arm64|aarch64|x86_64)')
# The categories each Phase 0 owner measures, and the four observations every measured stage holds.
PHASE0_OWNER_CATEGORIES={'CORE-061':['core_target'],'EXT-072':['ext_target'],'EXT-073':['python_build','web_build','shared_cache_and_temp'],'DESK-001':['desktop_build']}
PHASE0_OBSERVATIONS=('pre_stage','peak_observed','post_stage','post_cleanup')
# How a platform.platform() string, or an OS and a machine on their own, name a platform.
PHASE0_SYSTEMS={'macos':'macos','darwin':'macos','linux':'linux','windows':'windows'}
PHASE0_MACHINES={'arm64':'arm64','aarch64':'aarch64','x86_64':'x86_64','amd64':'x86_64','x64':'x86_64'}
def stated_platform(reads: list) -> tuple:
    """The hosts, and the platforms as os-machine, that a ref's platform readings state its evidence ran on."""
    def values(k):return [str(x.get('value')).lower() for x in reads if isinstance(x,dict) and x.get('states')==k]
    found=set()
    for text in values('platform'):
        parts=text.split('-');found.add(f"{PHASE0_SYSTEMS.get(parts[0])}-{next((PHASE0_MACHINES[p] for p in parts if p in PHASE0_MACHINES),None)}")
    systems,machines=values('os'),values('arch')
    if systems or machines:found.add(f"{PHASE0_SYSTEMS.get(systems[0]) if len(systems)==1 else None}-{PHASE0_MACHINES.get(machines[0]) if len(machines)==1 else None}")
    return set(values('host')),found
def platform_bound(refs: list) -> bool:
    """Each ref's host and platform are the ones its own evidence records, in readings of files of its evidence, and
    no evidence file, by SHA-256, backs refs of two hosts: evidence relabelled for another host is refused."""
    owners={}
    for r in refs:
        reads=r.get('platform_readings');files={e.get('file') for e in r.get('evidence') or [] if isinstance(e,dict)}
        if not isinstance(reads,list) or not reads or not all(isinstance(x,dict) and x.get('states') in ('host','platform','os','arch') and isinstance(x.get('value'),str) and x.get('file') in files and isinstance(x.get('path'),str) and x['path'].startswith('/') for x in reads):return False
        hosts,platforms=stated_platform(reads)
        if platforms!={r.get('os_arch')} or not hosts<={str(r.get('host_id')).split('-')[0]}:return False
        for e in r.get('evidence') or []:owners.setdefault(e.get('sha256') if isinstance(e,dict) else None,set()).add(r.get('host_id'))
    return all(len(h)==1 for h in owners.values())
def measurement_ref_ok(r: dict) -> bool:
    """A Phase 0 measurement ref that can be checked: its evidence files by SHA-256, the policy SHA-256 it was measured
    under, a source by commit or snapshot digest, stages that all passed with their four observations, and each
    reading a number at a JSON path of a file of its evidence."""
    ev=r.get('evidence') or []
    files={e.get('file') for e in ev if isinstance(e,dict)}
    def number(v):return isinstance(v,int) and not isinstance(v,bool) and v>=0
    def reading(x):
        if not isinstance(x,dict):return False
        paths=x.get('paths') if x.get('derived')=='difference' else [x.get('path')]
        return number(x.get('value')) and x.get('file') in files and isinstance(paths,list) and bool(paths) and all(isinstance(p,str) and p.startswith('/') for p in paths)
    stages=r.get('cold_warm_stage_receipts') or [];source=r.get('source_tuple') or {}
    return (bool(ev) and all(isinstance(e,dict) and isinstance(e.get('file'),str) and bool(HEX64.fullmatch(str(e.get('sha256')))) for e in ev)
        and bool(HEX64.fullmatch(str(r.get('policy_sha256'))))
        and isinstance(source,dict) and any(HEX40.fullmatch(str(v)) or HEX64.fullmatch(str(v)) for v in source.values())
        and bool(stages) and all(isinstance(s,dict) and s.get('status')=='pass' and all(number(s.get(k)) for k in PHASE0_OBSERVATIONS) for s in stages)
        and bool(r.get('readings')) and all(reading(x) for x in r['readings']))


def measured_fixture(budget: dict) -> dict:
    """A phase0_measured policy for the self-tests alone, built from budget whatever its own calibration status: one
    ref per owner and category it owns, measured on the first required host and pending on the other, each with
    fixture evidence, a reading and a passed stage holding the four observations. Its numbers are fixture values,
    never measurements."""
    b=copy.deepcopy(budget);cal=b['calibration'];first='mac'
    hosts={'mac':'macos-arm64','mac-linux':'linux-aarch64','hjw-linux':'linux-x86_64'};required=['mac','mac-linux']
    refs=[]
    for owner,categories in PHASE0_OWNER_CATEGORIES.items():
        for category in categories:
            file=f'fixture/{owner}/{category}.json'
            ref={k:'fixture' for k in cal.get('required_context',[])}
            ref.update(owner=owner,category=category,host_id=first,os_arch=hosts[first],source_tuple={'fixture':'0'*40},
                policy_sha256='0'*64,evidence=[{'file':file,'sha256':format(len(refs)+1,'064x')}],
                platform_readings=[{'states':'host','value':first,'file':file,'path':'/host'},{'states':'platform','value':'macOS-fixture-arm64','file':file,'path':'/platform'}],
                cold_warm_stage_receipts=[dict(stage='fixture',status='pass',**{k:1 for k in PHASE0_OBSERVATIONS})],
                readings=[{'name':'peak','value':1,'file':file,'path':'/peak'}])
            refs.append(ref)
    cal.update(status='phase0_measured',measured_at='fixture',measurement_refs=refs,hosts=hosts,required_hosts=required,
        owner_categories=copy.deepcopy(PHASE0_OWNER_CATEGORIES))
    owned={c for cs in PHASE0_OWNER_CATEGORIES.values() for c in cs}
    for k,v in b['categories'].items():
        v.pop('measured_hosts',None);v.pop('pending_hosts',None);v['measurement_status']='pending'
        if k in owned:v.update(measurement_status='measured',measured_hosts=[first],pending_hosts={h:'fixture' for h in required if h!=first})
    return b


def policy_errors(b: dict) -> list[str]:
    errors = []
    def req(c, code):
        if not c: errors.append(code)
    req(b.get('hard_limit_bytes') == H, 'budget_hard_limit')
    req(b.get('warning_bytes') == W, 'budget_warning')
    req(b.get('hard_limits') == ['aggregate_bytes'], 'budget_single_hard_limit')
    req(b.get('scope') == 'per_host_three_repository_active_builds', 'budget_local_scope')
    cats = b.get('categories',{})
    req(set(cats) == {'core_target','ext_target','python_build','web_build','latest','evidence','shared_cache_and_temp','desktop_build'}, 'budget_categories')
    for k,v in cats.items():
        req(v.get('enforcement') == 'soft_guidance' and 'quota_bytes' not in v and
            isinstance(v.get('soft_guidance_bytes'),int) and v.get('soft_guidance_bytes',0)>0, 'budget_category_soft:'+k)
    g = b.get('gate',{})
    req(g.get('mode')=='local_stage_gate' and g.get('lock_scope')=='host_three_repos_build_clean', 'budget_local_lock')
    req(g.get('requires_os_quota') is False and g.get('optional_hardened_mode') is True, 'budget_optional_os_quota')
    req(g.get('requires_cross_machine_lease') is False, 'budget_no_cross_machine_lease')
    req(set(g.get('required_measurements',[]))=={'pre_stage','post_stage','peak_observed','post_cleanup'}, 'budget_measurements')
    req(set(g.get('required_controlled_env',[])) >= {'CARGO_TARGET_DIR','CARGO_HOME','UV_CACHE_DIR','PIP_CACHE_DIR','TMPDIR','npm_config_cache'}, 'budget_env_whitelist')
    req(g.get('peak_claim')=='observed_not_continuous_proof', 'budget_peak_honesty')
    req(g.get('fail_on_observed_total_over_hard_limit') is True and g.get('fail_on_soft_guidance_exceeded') is False, 'budget_gate_semantics')
    req(g.get('requires_no_residual_worktree') is True, 'budget_no_worktree_residue')
    target=b.get('active_target_policy',{})
    req(target.get('mode')=='active_build_slot_mutual_eviction' and {'active_target','global_latest','immutable_receipts','source_and_user_data'}<=set(target.get('preserve',[])), 'budget_target_reclamation')
    req(set(target.get('slots',[]))=={'core','extensions','desktop'} and target.get('max_active_build_slots')==1, 'budget_single_active_slot')
    req(target.get('desktop_target_os_arch_per_stage')==1, 'budget_single_desktop_target')
    req(target.get('forbid_known_oversized_sparseimage_creation') is True, 'budget_sparseimage_preflight')
    req(bool(target.get('before_backend_build')) and bool(target.get('before_desktop_build')) and bool(target.get('after_desktop_package')), 'budget_eviction_directions')
    req(g.get('requires_no_residual_sparseimage') is True, 'budget_no_sparseimage_residue')
    req({'TEMP','TMP','ELECTRON_CACHE','ELECTRON_BUILDER_CACHE','PLAYWRIGHT_BROWSERS_PATH','YUKI_E2E_OUTPUT'} <= set(g.get('platform_aliases',[])), 'budget_platform_caches')
    desktop=b.get('desktop',{})
    req(desktop.get('included_in_aggregate') is True and 'external_desktop' not in b, 'budget_desktop_included')
    req(desktop.get('package_staging_and_installed_test_copy_counted') is True, 'budget_desktop_copies_counted')
    req(desktop.get('release_reference_requires_digest') is True, 'budget_release_digest')
    cal=b.get('calibration',{})
    measured={k for k,v in cats.items() if v.get('measurement_status')=='measured'}
    refs=[r for r in cal.get('measurement_refs') or [] if isinstance(r,dict)]
    if cal.get('status')=='pending':
        req(cal.get('measured_at') is None and not cal.get('measurement_refs') and not measured, 'budget_unmeasured_not_claimed')
    else:  # Phase 0 measured: each measured category and host backed by checkable refs from each owner
        req(cal.get('status')=='phase0_measured' and bool(cal.get('measured_at')) and bool(refs) and
            len(refs)==len(cal.get('measurement_refs')) and
            all(set(cal.get('required_context',[]))<=set(r) and r.get('category') in cats for r in refs) and
            {r.get('category') for r in refs}==measured and
            all(v.get('measurement_status') in ('measured','pending') for v in cats.values()), 'budget_unmeasured_not_claimed')
        req({r.get('owner') for r in refs}==set(cal.get('owners',[])), 'budget_measurement_owners')
        owned=cal.get('owner_categories')
        req(owned==PHASE0_OWNER_CATEGORIES and all(r.get('category') in owned[r.get('owner')] for r in refs
            if r.get('owner') in owned), 'budget_measurement_owner_category')
        hosts=cal.get('hosts') if isinstance(cal.get('hosts'),dict) else {}
        required=cal.get('required_hosts') if isinstance(cal.get('required_hosts'),list) else []
        req(bool(hosts) and all(isinstance(v,str) and OS_ARCH.fullmatch(v) for v in hosts.values()) and
            bool(required) and set(required)<=set(hosts) and
            all(r.get('host_id') in hosts and r.get('os_arch')==hosts[r.get('host_id')] for r in refs) and
            platform_bound(refs), 'budget_measurement_platform')
        def placed(k,v):  # each required host measured by a ref or pending with a reason, never both
            m=v.get('measured_hosts') or [];p=v.get('pending_hosts') or {}
            return (isinstance(m,list) and isinstance(p,dict) and len(set(m))==len(m) and
                set(m)=={r.get('host_id') for r in refs if r.get('category')==k} and not set(m)&set(p) and
                set(required)<=set(m)|set(p)<=set(hosts) and all(isinstance(w,str) and w for w in p.values()))
        req(all(placed(k,v) for k,v in cats.items() if k in measured) and
            not any(v.get('measured_hosts') for k,v in cats.items() if k not in measured), 'budget_measurement_hosts')
        req(all(measurement_ref_ok(r) for r in refs), 'budget_measurement_evidence')
    req(set(cal.get('owners',[]))=={'CORE-061','EXT-072','EXT-073','DESK-001'} and cal.get('runtime_policy_path')=='ci/v4/budget-policy.json' and cal.get('category_enforcement_after_calibration')=='soft_guidance', 'budget_calibration_owners')
    req(cal.get('packaging_revalidation_owner')=='DESK-005', 'budget_packaging_revalidation')
    # Deliberately no sum(soft_guidance) == H and no per-category hard gate.
    return errors


def receipt_contract_errors(receipt: dict, budget: dict) -> list[str]:
    """Synthetic receipt contract validation only; does NOT measure any filesystem."""
    errors=[]
    stages=receipt.get('stages',[])
    if not stages: errors.append('receipt_missing_stages')
    totals=[]
    for stage in stages:
        for key in ('pre_stage','post_stage'):
            value=stage.get(key)
            if not isinstance(value,int) or isinstance(value,bool) or value<0:errors.append('receipt_missing_measurement')
            else:totals.append(value)
    for key in ('peak_observed','post_cleanup'):
        value=receipt.get(key)
        if not isinstance(value,int) or isinstance(value,bool) or value<0:errors.append('receipt_missing_measurement')
        else:totals.append(value)
    if any(v>budget['hard_limit_bytes'] for v in totals):errors.append('receipt_observed_over_hard_limit')
    peak=receipt.get('peak_observed')
    if isinstance(peak,int) and totals and peak<max(totals):errors.append('receipt_understated_peak')
    for key in ('local_lock_valid','environment_controlled','worktrees_clean','cleanup_complete','sparseimages_clean','desktop_accounted','single_active_slot'):
        if receipt.get(key) is not True:errors.append('receipt_'+key)
    # OS quota evidence, soft category size and other hosts are intentionally not required.
    return errors


def synthetic_receipt() -> dict:
    return {'stages':[{'pre_stage':1024,'post_stage':2048}], 'peak_observed':2048,'post_cleanup':512,
        'local_lock_valid':True,'environment_controlled':True,'worktrees_clean':True,'cleanup_complete':True,
        'os_quota_evidence':None,'sparseimages_clean':True,'desktop_accounted':True,'single_active_slot':True}


def drift_problems(entry, cards: dict) -> list[str]:
    """The fields of one Desktop drift entry that are missing, malformed or unknown."""
    def sha(v):return isinstance(v,str) and re.fullmatch('[0-9a-f]{40}',v) is not None
    def text(v):return isinstance(v,str) and bool(v.strip())
    def count(v):return type(v) is int and v>=0
    def when(v):
        try:return isinstance(v,str) and datetime.fromisoformat(v.replace('Z','+00:00')).tzinfo is not None
        except ValueError:return False
    rules={'sha':sha,'parent':sha,'committed_at':when,'title':text,'pr':lambda v:v is None or (type(v) is int and v>0),
        'files_changed':count,'insertions':count,'deletions':count,'summary':text,
        'cards':lambda v:isinstance(v,list) and all(isinstance(x,str) and x in cards for x in v) and len(set(v))==len(v),
        'disposition':text}
    entry=entry if isinstance(entry,dict) else {}
    return [k for k,ok in rules.items() if k not in entry or not ok(entry[k])]+sorted(set(entry)-set(rules))


def desktop_errors(m: dict) -> list[str]:
    errors=[]
    def req(value,code,detail=''):
        if not value: errors.append(code+(': '+str(detail) if detail else ''))
    l=m['desktop_lock'];c=m['cards'];g=m['dag']['edges'];o=m['desktop_observations']
    # The cards, their evidence and desktop_source_pin stay at the commit they were read at. The lock's Desktop
    # commit is the aligned pin: the baseline, or the end of a drift chain that records each commit since.
    desktop='8db78d3bac1f7454b5227dfe3840e82a058c7a1e'
    oracle='930292c762b8746b8c80baa3be3af9691b406e25'
    d=l.get('repositories',{}).get('desktop',{});drift=d.get('drift')
    req(d.get('baseline_commit')==desktop,'desktop_baseline_pin')
    req(isinstance(drift,list),'desktop_drift_shape','drift')
    tip,seen=desktop,{desktop}
    for i,entry in enumerate(drift if isinstance(drift,list) else []):
        bad=drift_problems(entry,c)
        req(not bad,'desktop_drift_shape',f'{i}: {", ".join(bad)}')
        entry=entry if isinstance(entry,dict) else {}
        sha=entry.get('sha') if isinstance(entry.get('sha'),str) else None
        req(entry.get('parent')==tip and sha not in seen,'desktop_drift_chain',str(i))
        tip=sha;seen.add(sha)
    pins={'core':'c440e69af09a09baa2409f5a6f0b261593891d3a','extensions':'9388cc1599ff4d96cdb09950fc861b73fe4a8e2c','desktop':tip}
    req(set(l.get('repositories',{}))==set(pins),'desktop_repository_set')
    for name,pin in pins.items():
        req(l.get('repositories',{}).get(name,{}).get('commit')==pin,'desktop_repository_pin',name)
    req(o.get('commit')==desktop and m['desktop_paths'].get('commit')==desktop,'desktop_evidence_pin')
    req(l.get('oracle',{}).get('desktop_contract_commit')==oracle and l.get('oracle',{}).get('current_reference_commit')=='b4d04bf937150fa0b4e724acd1dfb365338e1faf','desktop_oracle_pin')
    expected_contracts={
        'client':('client-api.openapi.json',276448,'79b31085e0a6dca4c1530643f2adcb9cd7fc8067324d3655795f864ff606f1f4'),
        'admin':('admin-api.openapi.json',172287,'854285a284855af68f97a054511803c26b97626a8ff8caae296990b55f7113a6')}
    contracts=l.get('baseline_contracts',{})
    req(set(contracts)==set(expected_contracts),'desktop_contract_set')
    for name,(file,size,digest) in expected_contracts.items():
        v=contracts.get(name,{})
        req((v.get('file'),v.get('bytes'),v.get('sha256'),v.get('serverVersion'))==(file,size,digest,'4.0.2'),'desktop_contract_pin',name)
    req(contracts.get('client',{}).get('apiRevision')==15 and 'apiRevision' not in contracts.get('admin',{}),'desktop_api_revision')
    req(l.get('connector',{}).get('target_version')=='0.10.1' and l.get('connector',{}).get('wire_revision')==4,'desktop_connector_version')
    req(l.get('server_runtimes')==['Rust 1.96.0','Python 3.12'],'desktop_two_backend_runtimes')
    h=l.get('contract_handoff',{})
    req(h.get('producer')=='EXT-078' and h.get('consumer')=='DESK-002' and h.get('files')==['client-api.openapi.json','admin-api.openapi.json'] and h.get('requires_same_producer_tuple') is True,'desktop_dual_contract_handoff')
    req(h.get('requires_legacy_python_import') is False,'desktop_no_monolith_exporter_required')
    req(l.get('deploy_handoff',{}).get('producer')=='EXT-040' and l.get('deploy_handoff',{}).get('consumer')=='DESK-004' and l.get('deploy_handoff',{}).get('owner')=='yuki-setup','desktop_deploy_handoff')
    eh=l.get('e2e_handoff',{})
    req((eh.get('provider'),eh.get('consumer'),eh.get('final_owner'))==('EXT-044','DESK-005','CORE-047') and eh.get('requires_real_electron') is True and eh.get('required_missing_is_skip_pass') is False,'desktop_real_e2e_required')
    candidate=l.get('candidate',{})
    req(candidate.get('status')=='pending' and all(v is None for k,v in candidate.items() if k!='status'),'desktop_candidate_not_fabricated')
    required=[['DESK-001','CORE-060'],['DESK-002','EXT-078'],['DESK-003','EXT-075'],['DESK-004','EXT-040'],['EXT-044','DESK-002'],['EXT-044','DESK-003'],['DESK-005','EXT-044'],['DESK-005','DESK-004'],['CORE-046','DESK-005'],['CORE-047','DESK-005']]
    req(l.get('required_reachability')==required,'desktop_required_handoff_inventory')
    for consumer,producer in required:
        req(producer in ancestors(g,consumer),'desktop_cross_repo_dependency',consumer+'<-'+producer)
    req(g.get('DESK-001')==['CORE-060'] and c.get('DESK-001',{}).get('wave')==2 and 'EXT-071' not in ancestors(g,'DESK-001'),'desktop_phase0_parallel')
    req(not any(n.startswith('DESK') for n in ancestors(g,'EXT-078') if n!='DESK-001'),'desktop_producer_no_consumer_cycle')
    req('EXT-016' in ancestors(g,'EXT-046') and 'EXT-016' in ancestors(g,'EXT-044') and 'EXT-016' in ancestors(g,'DESK-005'),'desktop_requires_client_history_sse')
    for cid in {f'DESK-{n:03}' for n in range(1,6)}|{'EXT-044','EXT-078','EXT-075','EXT-040','CORE-047'}:
        v=c.get(cid,{})
        req(v.get('integration_pin_id')==l.get('pin_id') and v.get('desktop_source_pin')==desktop and v.get('contract_client_revision')==15 and v.get('connector_target_version')=='0.10.1' and v.get('integration_lock_ref')=='audit/desktop-integration-lock.json','desktop_card_pin_sync',cid)
        if cid.startswith('DESK'):
            req(v.get('runtime_role')=='desktop_client_and_build_tooling' and v.get('typescript_scope')=='desktop_client','desktop_client_not_backend',cid)
            req(bool(v.get('command_steps')) and bool(v.get('planned_paths')),'desktop_concrete_steps',cid)
    tail=m['desktop_tail']; rows=m['commits']; ix=next((i for i,r in enumerate(rows) if r['sha']==oracle),None)
    req(ix is not None and tail.get('commits')==rows[ix+1:] and tail.get('count')==10,'desktop_upstream_tail')
    req(o.get('local_user_report',{}).get('verified_in_this_runtime') is False and o.get('release_metadata',{}).get('binary_downloaded') is False,'desktop_observation_boundary')
    req(o.get('release_metadata',{}).get('immutable') is False,'desktop_release_tag_not_immutable')
    return errors


def check(m: dict, check_sources: bool=True) -> tuple[list[str], dict]:
    errors=[]
    def req(c,code,detail=''):
        if not c: errors.append(code + (': '+str(detail) if detail else ''))
    names=m['mapping']['documents']; docs=m['docs']; cards=m['cards']; reg=m['registry']
    req(len(names)==6, 'document_count')
    for name in names:
        text=docs.get(name,'')
        req(len(text)>1000, 'document_nonempty',name)
        req('<!--' not in text and '\u2014' not in text, 'document_template_or_dash',name)
        req('016 strand' not in text, 'migration_typo',name)
        for target in re.findall(r'\]\(([^)]+)\)',text):
            if target.startswith(('http:','https:','#')): continue
            rel=target.split('#')[0]
            req(not rel or (ROOT/rel).is_file(), 'local_link',name+':'+rel)
    req('v4.0 → v4.1 修訂核對表' in docs[names[0]][:2500], 'revision_checklist_at_front')
    commits=m['commits']; original={c['sha']:c for c in m['original_commits']}
    req(len(commits)==159, 'commit_count')
    req(len({c['sha'] for c in commits})==159, 'commit_unique')
    req({c['sha'] for c in commits}==set(original), 'commit_set')
    for c in commits:
        o=original.get(c['sha'],{})
        req(bool(re.fullmatch('[0-9a-f]{40}',c['sha'])), 'full_commit_sha',c['sha'])
        req((c['title'],c['date'])==(o.get('title'),o.get('date')), 'commit_metadata',c['sha'])
        req(bool(c.get('decision')) and bool(c.get('cards')) and all(k in cards for k in c['cards']), 'commit_owner',c['sha'])
        req(c['sha'] in docs[names[1]], 'commit_rendered',c['sha'])
    migrations=m['migrations']
    req(len(migrations)==15 and {x['version'] for x in migrations}=={f'{i:04}' for i in range(157,172)}, 'migration_set')
    for x in migrations:
        req(x['filename'] in m['original_structure'] and x['filename'] in docs[names[1]], 'migration_filename',x['filename'])
        req(bool(x['rollback']) and all(k in cards for k in x['cards']), 'migration_owner',x['filename'])
    old=[r for r in reg if r['origin']=='v3.2']; new=[r for r in reg if r['origin']=='v4.0']
    expected_old={f'CORE-{i:03}' for i in range(1,59)}|{f'EXT-{i:03}' for i in list(range(1,63))+[64]+list(range(66,71))}
    req(len(reg)==161 and len({r['id'] for r in reg})==161, 'registry_unique')
    req(len(old)==126 and {r['id'] for r in old}==expected_old, 'old_card_set')
    req(len(new)==30, 'inherited_new_card_count')
    req({r['id'] for r in reg if r['origin']=='v4.1-desktop'}=={f'DESK-{n:03}' for n in range(1,6)}, 'desktop_new_card_set')
    counts=Counter(r['status'] for r in old)
    req(counts=={'DONE':65,'UPDATED':21,'RETIRED':5,'REASSIGNED-LANG':34,'SUPERSEDED':1}, 'old_status_counts')
    req(sum(r['historically_completed'] for r in old if r['id'].startswith('CORE'))==51, 'historical_core_51')
    req(sum(r['historically_completed'] for r in old if r['id'].startswith('EXT'))==16, 'historical_ext_unique_16')
    retired={r['id'] for r in old if r['status']=='RETIRED'}
    req(retired=={'CORE-034','EXT-023','EXT-024','EXT-029','EXT-064'}, 'retired_exact')
    req(len(cards)==90 and sum(k.startswith('CORE') for k in cards)==25 and sum(k.startswith('EXT') for k in cards)==60 and sum(k.startswith('DESK') for k in cards)==5, 'execution_count')
    req({r['id'] for r in reg if r['executable']}==set(cards), 'registry_execution_set')
    rr={r['id']:r for r in reg}; superseded=rr.get('EXT-067',{})
    req(superseded.get('status')=='SUPERSEDED' and superseded.get('merged_into')=='EXT-082' and not superseded.get('executable') and 'EXT-067' not in cards, 'superseded_not_scheduled')
    req(len(m['superseded'])==1 and m['superseded'][0].get('id')=='EXT-067', 'superseded_history_retained')
    # Rendered old table must match the live registry, not the obsolete TS decisions.
    old_table={}
    for line in docs[names[1]].splitlines():
        if re.match(r'^\| (?:CORE|EXT)-\d{3} \|',line):
            cols=[s.strip() for s in line.strip().strip('|').split(' | ')]
            if len(cols)==7: old_table[cols[0]]=cols
    req(set(old_table)==expected_old, 'old_table_complete')
    for r in old:
        row=old_table.get(r['id'],[])
        req(len(row)==7 and row[2]==r['status'] and row[4]==r['language'], 'old_table_status_language',r['id'])
    fields=m['mapping']['fields']; rendered={}; field_count=0
    for name in names[2:5]:
        text=docs[name]
        req('## 2. 共用執行與 K16 規約' in text, 'shared_section',name)
        hs=list(re.finditer(r'^## ((?:CORE|EXT|DESK)-\d{3}) [^\n]+$',text,re.M))
        for i,h in enumerate(hs):
            cid=h[1]; body=text[h.end():hs[i+1].start() if i+1<len(hs) else len(text)].strip()
            req(cid not in rendered,'rendered_card_duplicate',cid);rendered[cid]=body
            for f in fields:
                n=len(re.findall(r'^\*\*'+re.escape(f)+r'\*\*$',body,re.M));field_count+=n
                req(n==1,'card_field_once',cid+'/'+f)
            if cid not in cards: continue
            c=cards[cid]
            expected={fields[0]:f'{cid} {c["title"]}（{c["status"]}；W{c["wave"]}）',
                fields[1]:{'CORE':'yuki-core','EXT':'yuki-extensions','DESK':'Yuki-Desktop'}[cid.split('-')[0]]+'；'+c['language'],
                fields[2]:', '.join(c['deps']) or '無',fields[3]:c['surface']+'\n來源：'+c['source_ref'],
                fields[4]:c['fail'],fields[5]:c['impl']+'\n分支：`'+c['branch']+'`。',
                fields[6]:c['budget'],fields[7]:'`'+c['command']+'`',fields[8]:c['evidence'],fields[9]:c['rollback']}
            if c.get('command_steps'):
                expected[fields[7]]+='\n本卡展開步驟：\n'+'\n'.join(f'{i}. `{step}`' for i,step in enumerate(c['command_steps'],1))
            marks=list(re.finditer(r'^\*\*('+ '|'.join(re.escape(f) for f in fields)+r')\*\*$',body,re.M))
            for j,mark in enumerate(marks):
                value=body[mark.end():marks[j+1].start() if j+1<len(marks) else len(body)].strip()
                req(value==expected[mark[1]], 'rendered_field_sync',cid+'/'+mark[1])
            runner='node build-tools/check-v41.mjs' if cid.startswith('DESK') else 'python ci/check.py'
            req(c['command']==f'{runner} {cid} --out artifacts/{cid}/v4.1-01', 'card_command',cid)
            req(c['branch']==f'codex/v4.1-{cid.lower()}', 'card_branch',cid)
            req(bool(c['evidence'].strip()), 'card_specific_evidence',cid)
    req(set(rendered)==set(cards), 'rendered_card_set')
    req(len(fields)==10 and field_count==900, 'fixed_field_count')
    req(len({c['budget'] for c in cards.values()})==len(cards), 'card_budget_specific')
    graph=m['dag']['edges']
    req(set(graph)==set(cards), 'dag_execution_set')
    for cid,c in cards.items():
        req(graph.get(cid)==c['deps'] and rr.get(cid,{}).get('deps')==c['deps'], 'dag_card_registry_sync',cid)
        req(len(c['deps'])==len(set(c['deps'])), 'dag_duplicate_edge',cid)
        req(all(d in cards and d not in retired and d!='EXT-067' for d in c['deps']), 'prerequisite_active',cid)
        req(cid not in c['deps'], 'dag_self_edge',cid)
        req(rr.get(cid,{}).get('language')==c['language'] and rr.get(cid,{}).get('status')==c['status'], 'registry_card_role',cid)
    waves,remaining=topology(graph)
    req(not remaining,'dag_cycle_or_missing',sorted(remaining))
    req(waves==m['dag']['waves'],'dag_waves')
    for i,wave in enumerate(waves):
        for cid in wave: req(cards.get(cid,{}).get('wave')==i and rr.get(cid,{}).get('wave')==i,'card_wave',cid)
    redundant=redundant_edges(graph)
    req(not redundant,'redundant_transitive_edges',redundant[:5])
    req(graph.get('CORE-062')==['CORE-059'] and cards['CORE-062']['wave']==1, 'oracle_early_w1')
    req('CORE-040' not in ancestors(graph,'CORE-041'), 'import_independent_of_performance')
    req({f'CORE-{i:03}' for i in range(63,68)}|{'CORE-070','CORE-071','CORE-075'} <= ancestors(graph,'CORE-040'), 'performance_after_features')
    req('CORE-040' in ancestors(graph,'CORE-046'), 'performance_consumed_final')
    req(all('CORE-061' in ancestors(graph,cid) for cid in ['CORE-063','CORE-074']), 'build_after_cleanup')
    reduction=m['reduction']; before=reduction['before_reduction']
    req(set(before)==set(graph) and all(ancestors(before,n)==ancestors(graph,n) for n in graph), 'reduction_reachability')
    req(set(map(tuple,redundant_edges(m['original_dag']['edges'])))==set(map(tuple,reduction['original_v40_redundant_edges'])), 'reduction_original_recomputed')
    req(reduction['v40_edges']==271 and reduction['v40_redundant_transitive_edges']==111 and len(reduction['original_v40_redundant_edges'])==111, 'reduction_v40_baseline')
    req(reduction['v41_before_reduction_edges']==sum(map(len,before.values()))==193 and reduction['v41_after_reduction_edges']==sum(map(len,graph.values()))==188, 'reduction_counts')
    removed={(n,d) for n,ds in before.items() for d in ds}-{(n,d) for n,ds in graph.items() for d in ds}
    req(removed=={(p['card'],p['prerequisite']) for p in reduction['removed_transitive_edges']} and len(removed)==5, 'reduction_removed_edges')
    req(reduction['redundant_transitive_edges']==len(redundant)==0, 'reduction_report_zero')
    # Matrix index, card-book indexes and final schedule are independently checked.
    matrix=docs[names[5]]
    for cid,c in cards.items():
        req(f'| {cid} | {c["status"]} / {c["language"]} | {", ".join(c["deps"]) or "無"} | W{c["wave"]} |' in matrix,'matrix_card_sync',cid)
        book=docs[m['mapping']['card_books'][cid.split('-')[0]]]
        req(f'| {cid} | {c["status"]} | {c["language"]} | {", ".join(c["deps"]) or "無"} | {c["wave"]} |' in book,'book_index_sync',cid)
    for i,wave in enumerate(waves):
        req(any(line.startswith(f'| W{i} |') and all(k in line for k in wave) for line in matrix.splitlines()),'matrix_wave_sync',i)
    reassigned=[c for c in cards.values() if c['status']=='REASSIGNED-LANG']
    req(len(reassigned)==34,'reassigned_count')
    for c in reassigned:
        surface=c['surface']; planned=c.get('planned_paths',[]);legacy=c.get('legacy_paths',[])
        req('退役／替代原原型：' in surface and '\nv4.1 規劃新路徑：' in surface,'reassigned_surface_split',c['id'])
        req(bool(legacy) and all(p in surface for p in legacy),'reassigned_legacy_retained',c['id'])
        req(bool(planned) and all(p in surface for p in planned) and any(p.startswith('plugins/') and p.endswith('/pyproject.toml') for p in planned) and any(re.search(r'^plugins/[^/]+/src/yuki_plugin_[^/]+/.+\.py$',p) for p in planned),'reassigned_new_language_paths',c['id'])
    for cid,c in cards.items():
        if cid in BACKENDS:
            req(c.get('backend_runtime')=='Python 3.12' and c['language'].startswith('Python 3.12'),'backend_runtime',cid)
            req(c.get('typescript_scope') in {'none','static_frontend','desktop_contract'},'backend_ts_scope',cid)
        req(not re.search(r'Node(?:\.js)?|TypeScript／Web 薄 API',c['language']), 'no_node_language',cid)
        if 'TypeScript' in c['language']: req(cid in TS_ALLOWED, 'ts_scope_whitelist',cid)
        # Runtime metadata is authoritative; catch explicit affirmative prose regressions too.
        req(not re.search(r'(?:服務端|後端|server)\s*(?:採用|使用|改用|運行|runtime\s*=)\s*Node(?:\.js)?|Node(?:\.js)?\s*(?:常駐伺服器|backend runtime)',c['impl'],re.I),'no_node_backend_implementation',cid)
        req(not re.search(r'薄\s*TS\s*router|TS\s*thin\s*API|TS\s*client新裝',c['impl'],re.I),'no_stale_ts_backend_prose',cid)
        req('016 strand' not in c['impl'],'migration_typo',cid)
    for row in m['paths']:
        p=row['location']
        req('{' not in p and '}' not in p,'path_brace_unexpanded',row['card']+':'+p)
        req(not PurePosixPath(p).is_absolute() and '..' not in PurePosixPath(p).parts,'path_relative',p)
    try: req(m['paths']==build_review(cards,AUDIT/'source'),'path_snapshot_review_sync')
    except ValueError as exc: req(False,'path_expression_invalid',str(exc))
    expanded=[p for row in m['path_delta'] for p in row['expanded_and_checked']]
    req(len(m['path_delta'])==4 and len(expanded)==16 and all(p['status']=='present_in_supplied_snapshot' for p in expanded),'path_four_bugs_resolved')
    req(all(any(x['card']==p['card'] and x['location']==p['location'] and x['status']==p['status'] for x in m['paths']) for p in expanded),'path_delta_review_sync')
    errors.extend(policy_errors(m['budget']))
    req({e['id'] for e in m['e2e']}=={f'E{i:02}' for i in range(1,25)} and len(m['e2e'])==24,'e2e_set')
    for e in m['e2e']:
        req(all(k in cards for k in e['cards'].split()),'e2e_owner',e['id'])
        req(e.get('status')=='planned_not_run','e2e_not_falsely_run',e['id'])
        req(f'| {e["id"]} | {e["scenario"]}' in matrix,'e2e_rendered',e['id'])
    errors.extend(desktop_errors(m))
    req([t['name'] for t in m['baseline']['adversarial_self_tests']]==ORIGINAL_TESTS and all(t['invalid_fixture_rejected'] for t in m['baseline']['adversarial_self_tests']), 'original_12_selftests_preserved')
    source_checks=[]; unchanged_checks=[]
    if check_sources:
        sm=m['source_manifest']
        req(sm['file_count']==35 and len(sm['files'])==35, 'source_count')
        for item in sm['files']:
            p=AUDIT/'source'/item['path'];raw=p.read_bytes() if p.is_file() else b''
            ok=p.is_file() and len(raw)==item['bytes'] and hashlib.sha256(raw).hexdigest()==item['sha256']
            req(ok,'source_hash',item['path']);source_checks.append({'path':item['path'],'pass':ok})
        req(sum(i['bytes'] for i in sm['files'])==sm['total_uncompressed_bytes'],'source_total_bytes')
        for row in m['preservation']['unchanged_files']:
            p=ROOT/row['path'];actual=hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
            ok=actual==row['v40_sha256']==row['v41_sha256'] and row['unchanged'] is True
            req(ok,'preserved_file_hash',row['path']);unchanged_checks.append({'path':row['path'],'pass':ok})
    summary={'primary_documents':len(names),'commit_rows':len(commits),'migration_rows':len(migrations),
        'old_cards':len(old),'inherited_v40_new_cards':len(new),'execution_cards':len(cards),
        'core_execution_cards':sum(k.startswith('CORE') for k in cards),'extension_execution_cards':sum(k.startswith('EXT') for k in cards),
        'desktop_execution_cards':sum(k.startswith('DESK') for k in cards),
        'desktop_source_commit':m['desktop_lock']['repositories']['desktop'].get('baseline_commit'),
        'desktop_aligned_pin':m['desktop_lock']['repositories']['desktop']['commit'],
        'desktop_contract_oracle':m['desktop_lock']['oracle']['desktop_contract_commit'],
        'desktop_handoffs_and_pins':'PASS' if not desktop_errors(m) else 'FAIL',
        'e2e_scenarios_planned_not_run':len(m['e2e']),
        'dependency_waves':len(waves),'dependency_edges':sum(map(len,graph.values())),
        'redundant_transitive_edges':len(redundant),'reduction_reachability_preserved':not any(ancestors(before,n)!=ancestors(graph,n) for n in graph),
        'retired_cards':sorted(retired),'old_status_counts':dict(counts),'historical_completions':{'core':51,'extensions_unique':16},
        'required_fields_per_execution_card':len(fields),'field_occurrences_checked':field_count,
        'reassigned_cards_with_new_paths':len(reassigned),'python_backend_service_cards':len(BACKENDS),
        'path_review_rows':len(m['paths']),'brace_bug_expanded_paths':len(expanded),
        'budget_hard_limit_bytes':m['budget']['hard_limit_bytes'],'budget_warning_bytes':m['budget']['warning_bytes'],
        'soft_guidance_sum_bytes_not_a_quota':sum(v['soft_guidance_bytes'] for v in m['budget']['categories'].values()),
        'cold_build_measurements':'pending; not run by this document validator',
        'source_file_checks':source_checks,'unchanged_v40_file_checks':unchanged_checks}
    return errors,summary


def self_tests(base: dict) -> list[dict]:
    def dep(m,cid,dependencies):
        m['cards'][cid]['deps']=dependencies;m['dag']['edges'][cid]=dependencies
        next(r for r in m['registry'] if r['id']==cid)['deps']=dependencies
    def title(m):m['commits'][0]['title']+=' ALTERED'
    def field(m):
        n=m['mapping']['documents'][2];m['docs'][n]=m['docs'][n].replace('**先設失敗驗收（K00）**','**REMOVED**',1)
    def body(m):
        n=m['mapping']['documents'][3];m['docs'][n]=re.sub(r'^## EXT-082[^\n]+$','## Removed body heading',m['docs'][n],flags=re.M)
    def badpath(m,s):m['paths'][0]['location']=s
    def oldonly(m):
        m['cards']['EXT-015']['surface']='退役／替代原原型：plugins/client/src/auth.rs\nv4.1 規劃新路徑：plugins/client/src/auth.rs'
        m['cards']['EXT-015']['planned_paths']=['plugins/client/src/auth.rs']
    def testonly(m):
        m['cards']['EXT-015']['surface']+='\nv4.1 規劃新路徑：tests/cases/EXT-015.py'
        m['cards']['EXT-015']['planned_paths']=['tests/cases/EXT-015.py']
    def node(m):m['cards']['EXT-015']['backend_runtime']='Node.js'
    def node_impl(m):m['cards']['EXT-018']['impl']+='\n服務端採用 Node.js 常駐伺服器。'
    def resurrect(m):
        m['cards']['EXT-067']=copy.deepcopy(m['cards']['EXT-082']);m['cards']['EXT-067']['id']='EXT-067'
    def doc_dep(m):
        n=m['mapping']['documents'][2];m['docs'][n]=m['docs'][n].replace('**前置依賴（僅列未完成先決）**\nCORE-067, CORE-070, CORE-071, CORE-075','**前置依賴（僅列未完成先決）**\nCORE-061',1)
    tests=[
        ('duplicate_commit',lambda m:m['commits'].__setitem__(-1,copy.deepcopy(m['commits'][0])),'commit_unique'),
        ('missing_commit',lambda m:m['commits'].pop(),'commit_count'),
        ('altered_original_title',title,'commit_metadata'),
        ('missing_migration',lambda m:m['migrations'].pop(),'migration_set'),
        ('missing_old_card',lambda m:m.__setitem__('registry',[r for r in m['registry'] if r['id']!='EXT-004']),'old_card_set'),
        ('duplicate_EXT028',lambda m:m['registry'].append(copy.deepcopy(next(r for r in m['registry'] if r['id']=='EXT-028'))),'registry_unique'),
        ('missing_K00_field',field,'card_field_once'),
        ('retired_prerequisite',lambda m:dep(m,'CORE-059',['CORE-034']),'prerequisite_active'),
        ('dependency_cycle',lambda m:dep(m,'CORE-059',['CORE-060']),'dag_cycle_or_missing'),
        ('quota_plus_one_byte',lambda m:m['budget'].__setitem__('hard_limit_bytes',H+1),'budget_hard_limit'),
        ('wrong_wave',lambda m:m['dag']['waves'].__setitem__(0,['CORE-060']),'dag_waves'),
        ('missing_full_card',body,'rendered_card_set'),
        ('redundant_transitive_edge',lambda m:dep(m,'CORE-063',m['cards']['CORE-063']['deps']+['CORE-059']),'redundant_transitive_edges'),
        ('unmatched_open_brace_path',lambda m:badpath(m,'src/memory/{facts'),'path_brace_unexpanded'),
        ('unmatched_close_brace_path',lambda m:badpath(m,'src/memory/facts}.rs'),'path_brace_unexpanded'),
        ('unexpanded_balanced_brace_path',lambda m:badpath(m,'src/memory/{facts,evidence}.rs'),'path_brace_unexpanded'),
        ('reassigned_rs_only',oldonly,'reassigned_new_language_paths'),
        ('reassigned_test_path_only',testonly,'reassigned_new_language_paths'),
        ('node_backend_runtime',node,'backend_runtime'),
        ('node_backend_implementation',node_impl,'no_node_backend_implementation'),
        ('mandatory_os_quota',lambda m:m['budget']['gate'].__setitem__('requires_os_quota',True),'budget_optional_os_quota'),
        ('cross_machine_lease',lambda m:m['budget']['gate'].__setitem__('requires_cross_machine_lease',True),'budget_no_cross_machine_lease'),
        ('hard_category_quota',lambda m:m['budget']['categories']['core_target'].__setitem__('quota_bytes',H),'budget_category_soft'),
        ('desktop_excluded_from_aggregate',lambda m:m['budget']['desktop'].__setitem__('included_in_aggregate',False),'budget_desktop_included'),
        ('missing_env_whitelist',lambda m:m['budget']['gate']['required_controlled_env'].remove('TMPDIR'),'budget_env_whitelist'),
        ('missing_stage_measurement',lambda m:m['budget']['gate']['required_measurements'].remove('post_stage'),'budget_measurements'),
        ('restored_core041_performance_dependency',lambda m:dep(m,'CORE-041',m['cards']['CORE-041']['deps']+['CORE-040']),'import_independent_of_performance'),
        ('delayed_core062',lambda m:dep(m,'CORE-062',['CORE-061']),'oracle_early_w1'),
        ('superseded_card_rescheduled',resurrect,'superseded_not_scheduled'),
        ('document_dependency_drift',doc_dep,'rendered_field_sync'),
        ('core064_migration_typo',lambda m:m['cards']['CORE-064'].__setitem__('impl',m['cards']['CORE-064']['impl']+' 016 strand'),'migration_typo')]
    tests += [
        ('desktop_source_pin_mismatch',lambda m:m['desktop_lock']['repositories']['desktop'].__setitem__('commit','0'*40),'desktop_repository_pin'),
        ('desktop_card_pin_drift',lambda m:m['cards']['DESK-003'].__setitem__('desktop_source_pin','0'*40),'desktop_card_pin_sync'),
        ('desktop_api_rev14',lambda m:m['desktop_lock']['baseline_contracts']['client'].__setitem__('apiRevision',14),'desktop_api_revision'),
        ('invented_admin_api_revision',lambda m:m['desktop_lock']['baseline_contracts']['admin'].__setitem__('apiRevision',15),'desktop_api_revision'),
        ('desktop_contract_hash_tampered',lambda m:m['desktop_lock']['baseline_contracts']['admin'].__setitem__('sha256','0'*64),'desktop_contract_pin'),
        ('desktop_contract_missing',lambda m:m['desktop_lock']['contract_handoff']['files'].pop(),'desktop_dual_contract_handoff'),
        ('desktop_legacy_exporter_required',lambda m:m['desktop_lock']['contract_handoff'].__setitem__('requires_legacy_python_import',True),'desktop_no_monolith_exporter_required'),
        ('desktop_connector_wrong_wire',lambda m:m['desktop_lock']['connector'].__setitem__('wire_revision',10),'desktop_connector_version'),
        ('desktop_deploy_wrong_producer',lambda m:m['desktop_lock']['deploy_handoff'].__setitem__('producer','EXT-078'),'desktop_deploy_handoff'),
        ('desktop_missing_EXT078_dependency',lambda m:dep(m,'DESK-002',['CORE-059']),'desktop_cross_repo_dependency'),
        ('desktop_missing_EXT075_dependency',lambda m:dep(m,'DESK-003',['CORE-059']),'desktop_cross_repo_dependency'),
        ('desktop_missing_EXT040_dependency',lambda m:dep(m,'DESK-004',['CORE-059']),'desktop_cross_repo_dependency'),
        ('desktop_missing_EXT044_dependency',lambda m:dep(m,'DESK-005',['DESK-004']),'desktop_cross_repo_dependency'),
        ('desktop_final_release_bypasses_witness',lambda m:dep(m,'CORE-046',['CORE-040','EXT-045']),'desktop_cross_repo_dependency'),
        ('desktop_phase0_waits_all_extensions',lambda m:dep(m,'DESK-001',['EXT-071']),'desktop_phase0_parallel'),
        ('desktop_fake_success_candidate',lambda m:m['desktop_lock']['candidate'].__setitem__('status','PASS'),'desktop_candidate_not_fabricated'),
        ('desktop_mock_e2e_accepted',lambda m:m['desktop_lock']['e2e_handoff'].__setitem__('requires_real_electron',False),'desktop_real_e2e_required'),
        ('desktop_required_skip_accepted',lambda m:m['desktop_lock']['e2e_handoff'].__setitem__('required_missing_is_skip_pass',True),'desktop_real_e2e_required'),
        ('desktop_node_server_role',lambda m:m['cards']['DESK-002'].__setitem__('runtime_role','node_backend'),'desktop_client_not_backend'),
        ('desktop_second_build_slot',lambda m:m['budget']['active_target_policy'].__setitem__('max_active_build_slots',2),'budget_single_active_slot'),
        ('desktop_multiple_os_targets',lambda m:m['budget']['active_target_policy'].__setitem__('desktop_target_os_arch_per_stage',3),'budget_single_desktop_target'),
        ('desktop_npm_cache_escape_unchecked',lambda m:m['budget']['gate']['required_controlled_env'].remove('npm_config_cache'),'budget_env_whitelist'),
        ('desktop_installed_copy_omitted',lambda m:m['budget']['desktop'].__setitem__('package_staging_and_installed_test_copy_counted',False),'budget_desktop_copies_counted'),
        ('desktop_sparseimage_after_only_cleanup',lambda m:m['budget']['active_target_policy'].__setitem__('forbid_known_oversized_sparseimage_creation',False),'budget_sparseimage_preflight'),
        ('desktop_calibration_owner_omitted',lambda m:m['budget']['calibration']['owners'].remove('DESK-001'),'budget_calibration_owners'),
        ('desktop_release_tag_treated_immutable',lambda m:m['desktop_observations']['release_metadata'].__setitem__('immutable',True),'desktop_release_tag_not_immutable'),
        ('desktop_local_scan_fabricated',lambda m:m['desktop_observations']['local_user_report'].__setitem__('verified_in_this_runtime',True),'desktop_observation_boundary'),
        ('desktop_missing_EXT016_dependency',lambda m:dep(m,'EXT-046',['EXT-048','EXT-049','EXT-050']),'desktop_requires_client_history_sse'),
        ('stale_ts_backend_prose',lambda m:m['cards']['EXT-046'].__setitem__('impl',m['cards']['EXT-046']['impl']+' 薄TS router'),'no_stale_ts_backend_prose')]
    def desk(m):return m['desktop_lock']['repositories']['desktop']
    tests += [
        ('desktop_pin_advanced_without_drift',lambda m:desk(m)['drift'].clear(),'desktop_repository_pin'),
        ('desktop_drift_chain_broken',lambda m:desk(m)['drift'][0].__setitem__('parent','0'*40),'desktop_drift_chain'),
        ('desktop_drift_entry_missing_field',lambda m:desk(m)['drift'][0].pop('cards'),'desktop_drift_shape'),
        ('desktop_pin_not_at_drift_end',lambda m:desk(m).__setitem__('commit',desk(m)['baseline_commit']),'desktop_repository_pin'),
        ('desktop_baseline_moved',lambda m:desk(m).__setitem__('baseline_commit',desk(m)['commit']),'desktop_baseline_pin')]
    # Calibration claims, each an edit of measured_fixture(): the negatives hold whatever the taskbook's own status.
    def fixture(edit):
        def mutation(m):
            m['budget']=measured_fixture(m['budget']);edit(m['budget'])
        return mutation
    def refs(b):return b['calibration']['measurement_refs']
    def ref(b,owner='CORE-061'):return next(r for r in refs(b) if r['owner']==owner)
    def elsewhere(b):  # a ref copied under another host, its platform and evidence as they were
        r=copy.deepcopy(ref(b));other=next(h for h in b['calibration']['hosts'] if h!=r['host_id'])
        r['host_id']=other;refs(b).append(r);c=b['categories'][r['category']]
        c['measured_hosts'].append(other);c['pending_hosts'].pop(other,None)
    def relabelled(copied):  # the Mac's ref named mac-linux on linux-aarch64, its evidence as it was
        def edit(b):
            r=ref(b);c=b['categories'][r['category']]
            if copied:  # a copy beside the Mac's, its readings rewritten to state Linux: its evidence is the Mac's
                r=copy.deepcopy(r);refs(b).append(r);c['measured_hosts'].append('mac-linux');c['pending_hosts'].pop('mac-linux',None)
                [x.__setitem__('value','Linux-fixture-aarch64') for x in r['platform_readings'] if x['states']=='platform']
            else:  # moved, its readings as they were
                c['measured_hosts']=['mac-linux'];c['pending_hosts']={'mac':'fixture'}
            r.update(host_id='mac-linux',os_arch='linux-aarch64')
        return edit
    tests += [
        ('calibration_refs_without_evidence_or_stages',fixture(lambda b:[r.update(evidence=[],cold_warm_stage_receipts=[]) for r in refs(b)]),'budget_measurement_evidence'),
        ('calibration_owner_without_ref',fixture(lambda b:b['calibration'].__setitem__('measurement_refs',[r for r in refs(b) if r['owner']!='EXT-072'])),'budget_measurement_owners'),
        ('calibration_evidence_digest_invalid',fixture(lambda b:ref(b)['evidence'][0].__setitem__('sha256','1a01193e')),'budget_measurement_evidence'),
        ('calibration_reading_outside_evidence',fixture(lambda b:ref(b)['readings'][0].__setitem__('file','{operator}/elsewhere.json')),'budget_measurement_evidence'),
        ('calibration_stage_not_passed',fixture(lambda b:ref(b)['cold_warm_stage_receipts'][0].__setitem__('status','fail')),'budget_measurement_evidence'),
        ('calibration_stage_without_post_stage',fixture(lambda b:ref(b)['cold_warm_stage_receipts'][0].pop('post_stage')),'budget_measurement_evidence'),
        ('calibration_host_without_ref',fixture(lambda b:b['categories']['ext_target']['measured_hosts'].append('hjw-linux')),'budget_measurement_hosts'),
        ('calibration_host_measured_and_pending',fixture(lambda b:b['categories']['core_target']['pending_hosts'].__setitem__('mac','both')),'budget_measurement_hosts'),
        ('calibration_host_neither_measured_nor_pending',fixture(lambda b:b['categories']['core_target']['pending_hosts'].clear()),'budget_measurement_hosts'),
        ('calibration_ref_on_another_hosts_platform',fixture(elsewhere),'budget_measurement_platform'),
        ('calibration_category_of_another_owner',fixture(lambda b:ref(b,'EXT-072').__setitem__('category','core_target')),'budget_measurement_owner_category'),
        ('calibration_owner_categories_rewritten',fixture(lambda b:b['calibration']['owner_categories']['EXT-072'].append('core_target')),'budget_measurement_owner_category'),
        ('calibration_pending_on_an_unknown_host',fixture(lambda b:b['categories']['core_target']['pending_hosts'].__setitem__('nowhere','fixture')),'budget_measurement_hosts'),
        ('calibration_no_required_host',fixture(lambda b:b['calibration'].__setitem__('required_hosts',[])),'budget_measurement_platform'),
        ('calibration_ref_moved_to_a_platform_its_evidence_does_not_record',fixture(relabelled(False)),'budget_measurement_platform'),
        ('calibration_ref_copied_to_another_host_with_its_evidence',fixture(relabelled(True)),'budget_measurement_platform'),
        ('calibration_ref_without_platform_readings',fixture(lambda b:ref(b).pop('platform_readings')),'budget_measurement_platform')]
    results=[]
    for name,mutation,code in tests:
        m=copy.deepcopy(base);mutation(m)
        errors,_=check(m,check_sources=False)
        expected=next((e for e in errors if e.split(':',1)[0]==code),None)
        results.append({'name':name,'retained_from_v40':name in ORIGINAL_TESTS,
            'invalid_fixture_rejected':bool(errors),'expected_check':code,'expected_check_triggered':expected is not None,
            'detected_error_count':len(errors),'sample_error':expected or (errors[0] if errors else None)})
    receipt_cases=[]
    r=synthetic_receipt();r['peak_observed']=H+1
    receipt_cases.append(('observed_total_H_plus_one_even_after_cleanup',r,'receipt_observed_over_hard_limit'))
    r=synthetic_receipt();del r['stages'][0]['post_stage']
    receipt_cases.append(('missing_observed_post_stage',r,'receipt_missing_measurement'))
    r=synthetic_receipt();r['peak_observed']=1
    receipt_cases.append(('understated_observed_peak',r,'receipt_understated_peak'))
    r=synthetic_receipt();r['environment_controlled']=False
    receipt_cases.append(('effective_environment_escape',r,'receipt_environment_controlled'))
    r=synthetic_receipt();r['worktrees_clean']=False
    receipt_cases.append(('residual_worktree_receipt',r,'receipt_worktrees_clean'))
    r=synthetic_receipt();r['sparseimages_clean']=False
    receipt_cases.append(('residual_sparseimage_receipt',r,'receipt_sparseimages_clean'))
    r=synthetic_receipt();r['desktop_accounted']=False
    receipt_cases.append(('desktop_bytes_omitted_receipt',r,'receipt_desktop_accounted'))
    r=synthetic_receipt();r['single_active_slot']=False
    receipt_cases.append(('concurrent_build_slots_receipt',r,'receipt_single_active_slot'))
    for name,r,code in receipt_cases:
        errors=receipt_contract_errors(r,base['budget'])
        results.append({'name':name,'retained_from_v40':False,'invalid_fixture_rejected':bool(errors),
            'expected_check':code,'expected_check_triggered':code in errors,'detected_error_count':len(errors),
            'sample_error':code if code in errors else None,'scope':'synthetic receipt; no filesystem measurement'})
    return results


def positive_tests(base: dict) -> list[dict]:
    results=[]
    def add(name,ok,scope='validator specification fixture, not product execution'):
        results.append({'name':name,'pass':bool(ok),'scope':scope})
    b=copy.deepcopy(base['budget']);b['categories']['core_target']['soft_guidance_bytes']=2*1024**3
    b['categories']['shared_cache_and_temp']['soft_guidance_bytes']=768*1024**2
    add('soft_guidance_not_hard_quota_or_fixed_sum',not policy_errors(b))
    add('valid_local_receipt_without_os_quota',not receipt_contract_errors(synthetic_receipt(),b))
    r=synthetic_receipt();r['stages'][0]['post_stage']=1700*1024**2;r['peak_observed']=1700*1024**2
    add('observed_core_above_1536MiB_guidance_below_total_H_passes',not receipt_contract_errors(r,base['budget']))
    add('ordinary_local_mode_without_os_quota',not policy_errors(base['budget']) and base['budget']['gate']['requires_os_quota'] is False)
    add('independent_hosts_no_cross_machine_lease',base['budget']['gate']['requires_cross_machine_lease'] is False and base['budget']['scope']=='per_host_three_repository_active_builds')
    add('desktop_in_same_per_host_budget',base['budget']['desktop']['included_in_aggregate'] is True)
    add('brace_nested_and_successive_expansion',expand_braces('p/{a,{b,c}}/{x,y}.py')==['p/a/x.py','p/a/y.py','p/b/x.py','p/b/y.py','p/c/x.py','p/c/y.py'])
    add('top_level_comma_split_preserves_braces',split_top_level('src/{a,b}.rs,src/c.rs')==['src/{a,b}.rs','src/c.rs'])
    rejected=[]
    for p in ['src/{a','src/a}','src/{a,b','src/{a,}.py']:
        try:expand_braces(p);rejected.append(False)
        except ValueError:rejected.append(True)
    add('brace_parser_rejects_malformed_expressions',all(rejected))
    add('transitive_reduction_preserves_edited_graph_reachability',all(ancestors(base['reduction']['before_reduction'],n)==ancestors(base['dag']['edges'],n) for n in base['cards']))
    add('trirepo_handoffs_and_pins',not desktop_errors(base))
    m=copy.deepcopy(base);d=m['desktop_lock']['repositories']['desktop']
    d['drift'].append(dict(d['drift'][-1],sha='1'*40,parent=d['commit'],pr=None,cards=[]));d['commit']='1'*40
    add('desktop_pin_moved_again_with_drift',not desktop_errors(m))
    add('electron_client_allowed_without_node_backend',all(base['cards'][f'DESK-{n:03}']['runtime_role']=='desktop_client_and_build_tooling' for n in range(1,6)))
    add('desktop_phase0_does_not_wait_consumer_packaging',base['dag']['edges']['DESK-001']==['CORE-060'] and base['budget']['calibration']['packaging_revalidation_owner']=='DESK-005')
    add('admin_revision_not_invented','apiRevision' not in base['desktop_lock']['baseline_contracts']['admin'])
    p=copy.deepcopy(base['budget']);p['calibration'].update(status='pending',measured_at=None,measurement_refs=[])
    for v in p['categories'].values():
        v['measurement_status']='pending';v.pop('measured_hosts',None);v.pop('pending_hosts',None)
    add('phase0_rule_still_accepts_a_pending_policy',not policy_errors(p))
    add('phase0_measured_fixture_accepted',not policy_errors(measured_fixture(base['budget'])))
    return results


def main() -> int:
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--self-test',action='store_true');p.add_argument('--out')
    args=p.parse_args()
    try:
        m=model();errors,summary=check(m)
        negatives=self_tests(m) if args.self_test else []
        positives=positive_tests(m) if args.self_test else []
        if any(not t['invalid_fixture_rejected'] or not t['expected_check_triggered'] for t in negatives):errors.append('negative_selftest_failed')
        if any(not t['pass'] for t in positives):errors.append('positive_selftest_failed')
        summary.update({'negative_self_tests':len(negatives),'retained_v40_negative_tests':sum(t['retained_from_v40'] for t in negatives),'positive_self_tests':len(positives)})
        report={'scope':'offline_document_coverage_dag_path_policy_and_validator_tests_only; no_product_builds_or_live_tests',
            'edition':'v4.1-three-repository-2026-12-05',
            'status':'PASS' if not errors else 'FAIL','generated_at':datetime.now(timezone.utc).isoformat(),
            'summary':summary,'errors':errors,'adversarial_self_tests':negatives,'positive_self_tests':positives}
    except (OSError,ValueError,KeyError,TypeError,IndexError) as exc:
        report={'scope':'document_validation_only','status':'FAIL','errors':[f'{type(exc).__name__}: {exc}']}
    payload=json.dumps(report,ensure_ascii=False,indent=2)+'\n'
    if args.out:
        dest=Path(args.out);dest=dest if dest.is_absolute() else ROOT/dest
        dest.parent.mkdir(parents=True,exist_ok=True);dest.write_text(payload,encoding='utf-8')
    print(payload,end='')
    return 0 if report['status']=='PASS' else 1

if __name__=='__main__':sys.exit(main())
