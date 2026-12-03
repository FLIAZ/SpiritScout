"""研究效率的审计投影；机械计量与独立标注分开，不根据正文猜解题成效。"""
from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any


def summarize(events: Iterable[dict], *, reviews: dict[str, dict] | None = None) -> dict:
    reviews = reviews or {}
    start = end = None
    first_model = first_claim = valid_model = reliable_capability = None
    models: dict[str, dict] = {}
    seen: set[str] = set()
    experiment_ids: set[str] = set()
    reviewed_experiments: set[str] = set()
    wrong_exclusions: set[str] = set()
    redundant: set[str] = set()
    solved: set[str] = set()
    model_ms = 0.0
    model_calls = 0
    manifests = {}
    for event in events:
        stamp = event.get('ts')
        if not isinstance(stamp, (str, int, float)):
            continue
        when = datetime.fromisoformat(stamp).timestamp() if isinstance(stamp, str) else float(stamp)
        start = min(start, when) if start is not None else when
        end = max(end, when) if end is not None else when
        detail = event.get('detail') or {}
        if not isinstance(detail, dict):
            raise ValueError('审计 detail 不是对象')
        if event.get('type') == 'runtime.manifest' and detail.get('manifest_id'):
            manifests[detail['manifest_id']] = detail
        if event.get('type') == 'model.call':
            if isinstance(detail.get('latency_ms'), (int, float)):
                model_ms += detail['latency_ms']
                model_calls += 1
        if event.get('type') != 'research.change':
            continue
        key = f"topology:{detail['record_id']}@{detail['version']}"
        if key in seen:
            continue
        seen.add(key)
        review = reviews.get(key, {})
        if detail.get('mechanism'):
            models[detail['record_id']] = detail
            first_model = min(first_model, when) if first_model is not None else when
            if review.get('valid_mechanism') is True:
                valid_model = min(valid_model, when) if valid_model is not None else when
        if detail.get('node_type') == 'attempt':
            experiment_ids.add(key)
            if review:
                reviewed_experiments.add(key)
            if review.get('wrong_exclusion') is True:
                wrong_exclusions.add(key)
            if review.get('redundant_experiment') is True:
                redundant.add(key)
            if (detail.get('state') == 'supported' and detail.get('criteria', {}).get('validity') == 'valid'
                    and detail.get('evidence_refs')):
                first_claim = min(first_claim, when) if first_claim is not None else when
            if review.get('reliable_capability') is True:
                reliable_capability = min(reliable_capability, when) if reliable_capability is not None else when
        solved.update(str(gap) for gap in review.get('resolved_gaps', []))
    def elapsed(value):
        return round(value - start, 3) if value is not None and start is not None else None

    covered = len(reviewed_experiments)
    return {'available': True, 'schema': 'research_efficiency_v1', 'scope': 'session_audit', 'runtime_manifest_status': 'recorded' if manifests else 'unknown', 'runtime_manifests': list(manifests.values()), 'observed': {
        'first_mechanism_report_seconds': elapsed(first_model),
        'first_capability_claim_seconds': elapsed(first_claim),
        'elapsed_seconds': elapsed(end), 'model_wall_seconds_sum': round(model_ms / 1000, 3) if model_calls else None,
        'experiment_revisions': len(experiment_ids),
        'remaining_unknowns': {key: row['mechanism'].get('remaining_unknowns', [])
                               for key, row in models.items() if row.get('state') != 'closed'}},
        'reviewed': {'first_effective_mechanism_seconds': elapsed(valid_model),
                     'first_reliable_capability_seconds': elapsed(reliable_capability),
                     'wrong_exclusions': len(wrong_exclusions) if covered else None,
                     'redundant_experiment_ratio': len(redundant) / covered if covered else None,
                     'resolved_gaps': sorted(solved) if reviews else None},
        'review_coverage': {'experiment_revisions': covered, 'total_experiment_revisions': len(experiment_ids)},
        'notice': 'reported/claim 为执行者声明；有效机制、可靠能力、错误排除和冗余实验需独立标注。'
                  '缺失标注为 null；并行耗时之和不等于端到端耗时。'}


def from_audit(audit: Any) -> dict:
    from spiritscout.core.audit import decode_record

    path = getattr(audit, '_path', None)
    try:
        if isinstance(path, (str, Path)):
            # 只冻结已完整写入的字节边界；解码过程不占写锁，也不把整场日志载入内存。
            with audit._lock:
                limit = Path(path).stat().st_size
            with Path(path).open('rb') as stream:
                def records():
                    while stream.tell() < limit:
                        line = stream.readline(limit - stream.tell())
                        if not line:
                            raise ValueError('审计日志在统计期间被截短')
                        if line.strip():
                            record = json.loads(line)
                            # 工具大输出只需要时间头；指标不重复解压它们的正文。
                            yield decode_record(record) if record.get('type') in {'research.change', 'model.call', 'runtime.manifest'} else {
                                'ts': record.get('ts'), 'type': record.get('type'), 'detail': {}}
                return summarize(records())
        reader = getattr(audit, 'read_all', None)
        if not callable(reader):
            return {'available': False, 'error': '当前审计源不支持读取，研究指标未知'}
        return summarize(reader())
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return {'available': False, 'error': f'研究指标未完成：{type(exc).__name__}: {exc}'}


def paired_comparison(runs: list[dict], *, varying: str = 'orchestration') -> list[dict]:
    """同模型、同机制变体和干净初态配对；保留失败，不拿不同条件冒充提升。"""
    groups: dict[tuple, dict[str, dict]] = {}
    if varying not in {'orchestration', 'model'}:
        raise ValueError('varying 须为 orchestration 或 model')
    for run in runs:
        required = ('manifest_id', 'config_digest', 'model_config_digest', 'orchestration_config_digest', 'goal_digest', 'reset_receipt')
        if any(not isinstance(run.get(field), str) or not run[field].strip() for field in required):
            raise ValueError('对照缺少运行指纹、配置、用户目标或重置凭据；旧记录只可作未知基线')
        fields = ('family', 'variant', 'model' if varying == 'orchestration' else 'framework_revision', 'seed', 'fixture_hash', 'goal_digest',
                  'model_config_digest' if varying == 'orchestration' else 'orchestration_config_digest')
        if (any(field not in run for field in fields) or run.get('reset_confirmed') is not True
                or any(not isinstance(run.get(field), str) or not run[field].strip()
                       for field in ('family', 'variant', 'model', 'fixture_hash', 'run_id'))
                or type(run.get('seed')) is not int):
            raise ValueError('对照缺少题族、变体、模型、种子、夹具哈希或干净重置凭据')
        if run.get('arm') not in {'baseline', 'candidate'}:
            raise ValueError('arm 须为 baseline 或 candidate')
        if varying == 'model' and (not isinstance(run.get('framework_revision'), str) or not run['framework_revision'].strip()):
            raise ValueError('模型对照须固定明确的 framework_revision')
        group = groups.setdefault(tuple(run[field] for field in fields), {})
        if run['arm'] in group:
            raise ValueError('同条件同组重复，应使用不同 seed 区分独立样本')
        group[run['arm']] = run
    result = []
    for key, group in groups.items():
        if (set(group) != {'baseline', 'candidate'} or group['baseline']['run_id'] == group['candidate']['run_id']
                or group['baseline']['reset_receipt'] == group['candidate']['reset_receipt']):
            raise ValueError('对照未配对或复用了同一执行现场')
        deltas = {}
        for section in ('observed', 'reviewed', 'execution'):
            before = (group['baseline'].get('metrics') or {}).get(section, {})
            after = (group['candidate'].get('metrics') or {}).get(section, {})
            for metric in before.keys() | after.keys():
                left, right = before.get(metric), after.get(metric)
                if (left is None or isinstance(left, (int, float))) and (right is None or isinstance(right, (int, float))):
                    deltas[f'{section}.{metric}'] = right - left if left is not None and right is not None else None
        result.append({'condition': key, 'varying': varying, 'baseline': group['baseline'],
                       'candidate': group['candidate'], 'candidate_minus_baseline': deltas})
    return result
