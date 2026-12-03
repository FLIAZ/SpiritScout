"""API 实验覆盖的只读摘要；模型选择测试方向与收口，不生成固定扫描矩阵。"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

from spiritscout.blackboard.provenance import resolve_source
from spiritscout.core.storage_codec import unpack_json

LIMIT = 5000


def summarize(conn, records: dict[str, dict], *, workspace: Path | None = None,
              truncated: bool = False) -> dict[str, Any]:
    endpoints = {key: row for key, row in records.items()
                 if row['layer'] == 'asset' and row['data'].get('asset_type') == 'endpoint'}
    scripts = {key: row for key, row in records.items()
               if row['layer'] == 'asset' and row['data'].get('asset_type') == 'script'}
    if not endpoints and not scripts:
        return {}
    counts: Counter = Counter(endpoints=len(endpoints), attempts=0, valid_attempts=0,
                              identity_bound_attempts=0, endpoints_with_valid_attempts=0,
                              without_attempts=0, blocked=0, invalid=0, inconclusive=0,
                              missing_evidence=0, identity_mismatch=0, partial_scripts=0)
    attempts, valid_assets, touched = [], set(), set()
    gaps, revisions, sources = [], [], {}
    for key, row in sorted(records.items()):
        data = row['data']
        if data.get('kind') != 'exploration' or data.get('node_type') != 'attempt':
            continue
        assets = sorted({ref.split('@')[0] for ref in data.get('asset_refs', [])
                         if isinstance(ref, str)} & endpoints.keys())
        if not assets:
            continue
        touched.update(assets)
        counts['attempts'] += 1
        evidence = []
        for ref in data.get('evidence_refs', []):
            if not isinstance(ref, str):
                continue
            if ref not in sources:
                source = resolve_source(conn, ref, workspace=workspace)
                if source.get('kind') == 'blackboard' and source.get('resolved'):
                    current = records.get(f"{source['layer']}:{source['record_id']}")
                    if current is None:
                        current = conn.execute('SELECT version FROM bb_records WHERE layer=? AND record_id=?',
                                               (source['layer'], source['record_id'])).fetchone()
                    source['resolved'] = bool(current and current['version'] == source['version']
                                              and ('@' not in ref or ref.rsplit('@', 1)[1].isdigit()))
                sources[ref] = source
            evidence.append(sources[ref])
        criteria = data.get('criteria') or {}
        identity = str(data.get('identity') or '')
        observed_ids = {e['identity_id'] for e in evidence if e.get('identity_id')}
        mismatch = bool(identity and observed_ids and identity not in observed_ids)
        missing = not evidence or any(not e.get('resolved') for e in evidence)
        executed = any(e.get('resolved') and e.get('execution_status') == 'succeeded'
                       and (e.get('kind') != 'traffic' or e.get('response_complete')) for e in evidence)
        incomplete = any(e.get('resolved') and e.get('kind') in {'traffic', 'execution'}
                         and (e.get('execution_status') != 'succeeded'
                              or e.get('kind') == 'traffic' and not e.get('response_complete'))
                         for e in evidence)
        valid = (criteria.get('validity') == 'valid' and executed and not missing
                 and not incomplete and not mismatch
                 and data.get('state') not in {'open', 'running', 'blocked'})
        reason = ''
        if data.get('state') == 'blocked':
            reason = 'blocked'
        elif missing:
            reason = 'missing_evidence'
        elif mismatch:
            reason = 'identity_mismatch'
        elif criteria.get('validity') == 'invalid':
            reason = 'invalid'
        elif not valid or criteria.get('outcome') not in {'supporting', 'refuting'}:
            reason = 'inconclusive'
        if valid:
            counts['valid_attempts'] += 1
            valid_assets.update(assets)
            if identity and identity in observed_ids:
                counts['identity_bound_attempts'] += 1
        ref = key + '@' + str(row['version'])
        item = {'ref': ref, 'asset_refs': assets, 'identity': identity,
                'observed_identities': sorted(observed_ids),
                'test_type': str(data.get('test_type') or ''), 'state': data.get('state', ''),
                'validity': criteria.get('validity', 'unknown'),
                'outcome': criteria.get('outcome', 'inconclusive')}
        if reason:
            counts[reason] += 1
            gaps.append({'ref': ref, 'kind': reason, 'asset_refs': assets})
        attempts.append(item)
        revisions.append([ref, sorted((e['ref'], e.get('resolved'), e.get('execution_status'),
                                      e.get('identity_id'), e.get('response_complete')) for e in evidence)])
    for key, row in sorted(endpoints.items()):
        revisions.append([key, row['version']])
        if key not in touched:
            counts['without_attempts'] += 1
            gaps.append({'ref': key + '@' + str(row['version']), 'kind': 'without_attempts',
                         'method': str((row['data'].get('attrs') or {}).get('method') or 'UNKNOWN')})
    for key, row in sorted(scripts.items()):
        info = (row['data'].get('attrs') or {}).get('static_analysis') or {}
        revisions.append([key, row['version']])
        if info.get('partial') or info.get('unresolved_calls'):
            counts['partial_scripts'] += 1
            gaps.append({'ref': key + '@' + str(row['version']), 'kind': 'partial_script',
                         'unresolved_calls': info.get('unresolved_calls', 0)})
    counts['endpoints_with_valid_attempts'] = len(valid_assets)
    revision = hashlib.sha256(json.dumps([truncated, revisions], sort_keys=True).encode()).hexdigest()[:24]
    return {'revision': revision, 'basis': '已发现接口与显式实验；不代表完整攻击面或安全结论',
            'counts': dict(counts), 'gaps': gaps[:6], 'gaps_total': len(gaps),
            'attempt_samples': attempts[:4], 'truncated': truncated}


def snapshot(blackboard) -> dict[str, Any]:
    with blackboard.transaction() as conn:
        if not conn.in_transaction:
            conn.execute('BEGIN')
        rows = conn.execute("SELECT layer,record_id,version,data FROM bb_records WHERE "
                            "(layer='asset' AND json_extract(data,'$.asset_type') IN ('endpoint','script')) "
                            "OR (layer='topology' AND json_extract(data,'$.kind')='exploration') "
                            "ORDER BY updated_at DESC,layer,record_id LIMIT ?", (LIMIT + 1,)).fetchall()
        records = {f"{r['layer']}:{r['record_id']}": {**dict(r), 'data': unpack_json(r['data'])}
                   for r in rows[:LIMIT]}
        return summarize(conn, records, workspace=blackboard.database_path.parent,
                         truncated=len(rows) > LIMIT)
