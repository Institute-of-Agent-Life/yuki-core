"""Offline brace expansion and snapshot path review. Never invent absent files."""
from __future__ import annotations
from pathlib import Path
import re
import json


def split_top_level(text: str) -> list[str]:
    """Split commas only outside balanced braces, preserving nested expressions."""
    depth = 0
    start = 0
    parts: list[str] = []
    for i, char in enumerate(text):
        if char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
            if depth < 0:
                raise ValueError(f'unmatched closing brace: {text}')
        elif char == ',' and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    if depth:
        raise ValueError(f'unmatched opening brace: {text}')
    parts.append(text[start:])
    return parts


def expand_braces(text: str) -> list[str]:
    """Expand {a,b,c}, nested groups and successive groups, with validation."""
    split_top_level(text)  # validate before any early return
    opening = text.find('{')
    if opening == -1:
        return [text]
    depth = 0
    closing = None
    for i in range(opening, len(text)):
        if text[i] == '{':
            depth += 1
        elif text[i] == '}':
            depth -= 1
            if depth == 0:
                closing = i
                break
    if closing is None:
        raise ValueError(f'unmatched brace: {text}')
    options = split_top_level(text[opening + 1:closing])
    if len(options) < 2 or any(not x for x in options):
        raise ValueError(f'invalid brace alternatives: {text}')
    result: list[str] = []
    for option in options:
        result.extend(expand_braces(text[:opening] + option + text[closing + 1:]))
    return result


PATH_EXPR = re.compile(r'(?:src|plugins|connector|ci|baseline|fixtures|protocol|sdk|release|compat|deploy|tests|tools|ops|bench|images|catalog)/[A-Za-z0-9_.{}/*,/-]+')

def expressions(surface: str) -> list[str]:
    candidates = re.findall(r'`([^`\n]+)`', surface)
    candidates += PATH_EXPR.findall(surface)
    result: list[str] = []
    for candidate in candidates:
        if '/' not in candidate and not re.fullmatch(r'[\w.-]+\.(?:toml|lock|json|md|py)', candidate):
            continue
        for expr in split_top_level(candidate):
            expr = expr.rstrip('.,;')
            if expr and expr not in result:
                result.append(expr)
    return result


def supplied_paths(source: Path) -> tuple[set[str], set[str]]:
    core = {line.split('\t', 1)[1] for line in (source / 'yuki-core-current/repo-tree-origin-main.txt').read_text(encoding='utf-8').splitlines() if '\t' in line}
    ext = set()
    for line in (source / 'yuki-extensions-current/units-and-cases.txt').read_text(encoding='utf-8').splitlines():
        match = re.match(r'\s*\d+\s+(\S+)', line)
        if match:
            ext.add(match[1])
    for line in (source / 'yuki-extensions-current/unit-manifests.txt').read_text(encoding='utf-8').splitlines():
        match = re.match(r'=== (.+) ===', line)
        if match:
            ext.add(match[1])
    return core, ext


def build_review(cards: dict, source: Path) -> list[dict]:
    core, ext = supplied_paths(source)
    desktop_ledger=json.loads((source.parent/'desktop-paths.json').read_text(encoding='utf-8'))
    desktop=set(desktop_ledger['paths'])
    rows: list[dict] = []
    for cid, card in sorted(cards.items()):
        is_desktop=cid.startswith('DESK')
        known = desktop if is_desktop else (core if cid.startswith('CORE') else ext)
        seen: set[str] = set()
        for expr in expressions(card['surface']):
            for location in expand_braces(expr):
                if location in seen:
                    continue
                seen.add(location)
                role = 'planned_new_path' if location in card.get('planned_paths', []) else ('legacy_prototype_or_fixture' if location in card.get('legacy_paths', []) else 'responsibility_locator')
                exact = location in known
                directory = any(p.startswith(location.rstrip('/') + '/') for p in known)
                status = ('present_in_pinned_remote_snapshot' if is_desktop else 'present_in_supplied_snapshot') if exact or directory else ('planned_not_claimed_present' if role == 'planned_new_path' else 'requires_checkout_verification')
                rows.append({'card': cid, 'expression': expr, 'location': location, 'role': role, 'status': status, 'match_kind': 'file' if exact else ('directory_prefix' if directory else None), 'evidence': ('desktop-remote-observations.json@'+desktop_ledger['commit']) if is_desktop else ('yuki-core-current/repo-tree-origin-main.txt' if cid.startswith('CORE') else 'yuki-extensions-current/units-and-cases.txt + unit-manifests.txt')})
    return rows
