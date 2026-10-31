"""Offline validation for the SKU research annotation preparation."""
from __future__ import annotations

import base64
import binascii
import json
from collections import Counter
from hashlib import sha256
from itertools import combinations

from bestseller_monitor.sku_grouping import identity


def _members(candidate):
    members = candidate.get('members')
    if not isinstance(members, list) or not members:
        raise ValueError('候选集成员缺失')
    try:
        result = {identity(member): member for member in members}
    except (KeyError, TypeError) as exc:
        raise ValueError('成员身份缺失') from exc
    if len(result) != len(members):
        raise ValueError('成员身份重复')
    return result


def _sets(manifest):
    sets = manifest.get('sets')
    if not isinstance(sets, list) or not sets:
        raise ValueError('候选集缺失')
    try:
        result = {candidate['id']: candidate for candidate in sets}
    except (KeyError, TypeError) as exc:
        raise ValueError('候选集身份缺失') from exc
    if len(result) != len(sets):
        raise ValueError('候选集身份重复')
    return result


def validate_baseline(manifest, frozen, report, results):
    """Validate a finished runner output against its original manifest.

    Returns the original results only after all sets have passed. Offline mode
    is restricted to synthetic manifests and cannot unlock a real sample.
    """
    expected = _sets(manifest)
    source = frozen.get('input', {})
    synthetic = manifest.get('synthetic')
    mode = 'offline' if synthetic is True else 'live'
    if type(synthetic) is not bool or frozen.get('mode') != mode or report.get('mode') != mode:
        raise ValueError('结果运行模式不匹配')
    if report.get('synthetic') is not synthetic or source.get('synthetic') is not synthetic:
        raise ValueError('合成与真实样本不匹配')
    for key in ('schema', 'sample_version', 'analysis', 'provenance'):
        if source.get(key) != manifest.get(key):
            raise ValueError('样本版本或分析日期不匹配')
    frozen_sets = _sets(source)
    if set(expected) != set(frozen_sets):
        raise ValueError('冻结候选集不匹配')
    if not isinstance(results, list):
        raise ValueError('逐集结果缺失')
    by_id = {result.get('set_id'): result for result in results}
    if len(by_id) != len(results) or set(by_id) != set(expected):
        raise ValueError('逐集结果缺失或重复')
    total = sum(len(_members(candidate)) for candidate in expected.values())
    if (report.get('sets') != len(expected) or report.get('reported_sets') != len(expected)
            or report.get('members') != total or report.get('reported_members') != total):
        raise ValueError('结果总数不匹配')
    if report.get('complete_sets') != sum(result.get('complete') is True for result in results):
        raise ValueError('完成数量与逐集结果不一致')
    for set_id, candidate in expected.items():
        result = by_id[set_id]
        reasons = result.get('reasons')
        if not isinstance(reasons, list) or type(result.get('complete')) is not bool:
            raise ValueError('第四步完成状态无效：' + set_id)
        if result['complete'] != (not reasons):
            raise ValueError('第四步完成状态与原因不一致：' + set_id)
        if any(not isinstance(reason, dict) or reason.get('kind') != 'inconclusive'
               or not reason.get('reason') for reason in reasons):
            raise ValueError('第四步存在不可进入标注的未完成原因：' + set_id)
        original = _members(candidate)
        frozen_candidate = frozen_sets[set_id]
        frozen_members = _members(frozen_candidate)
        snapshot = result.get('snapshot', {})
        observed = _members(snapshot)
        if set(original) != set(frozen_members) or set(original) != set(observed):
            raise ValueError('候选集成员不匹配：' + set_id)
        if snapshot.get('id') != set_id or snapshot.get('start') != manifest['analysis']['start'] or snapshot.get('end') != manifest['analysis']['end']:
            raise ValueError('分析日期不匹配：' + set_id)
        if result.get('denominator') != len(original):
            raise ValueError('候选集分母不匹配：' + set_id)
        for field, value in candidate.items():
            if field != 'members' and frozen_candidate.get(field) != value:
                raise ValueError('冻结候选集不匹配：' + set_id)
        for field in ('stratum', 'candidate_source'):
            if candidate.get(field) != frozen_candidate.get(field) or candidate.get(field) != result.get(field):
                raise ValueError('候选集来源不匹配：' + set_id)
        for key, member in original.items():
            if any(frozen_members[key].get(field) != value for field, value in member.items()):
                raise ValueError('冻结输入不匹配：' + set_id)
            data = frozen_members[key].get('image_data')
            try:
                header, encoded = data.split(',', 1)
                if header not in ('data:image/png;base64', 'data:image/jpeg;base64',
                                  'data:image/webp;base64', 'data:image/gif;base64'):
                    raise ValueError('图片格式无效')
                raw = base64.b64decode(encoded, validate=True)
                if sha256(raw).hexdigest() != member.get('image_hash'):
                    raise ValueError('图片哈希不匹配')
            except (AttributeError, ValueError, binascii.Error) as exc:
                raise ValueError('冻结图片证据不匹配：' + set_id) from exc
            if (not member.get('evidence_version') or not member.get('image_hash') or
                    any(observed[key].get(field) != value for field, value in member.items())):
                raise ValueError('成员证据不匹配：' + set_id)
        tasks = snapshot.get('model_tasks', {})
        if not isinstance(tasks, dict) or any(
                not isinstance(task, dict) or type(task.get('completed')) is not bool or
                (not task['completed'] and (task.get('state') != 'inconclusive' or not task.get('reason')))
                for task in tasks.values()):
            raise ValueError('第四步存在不可进入标注的未完成任务：' + set_id)
        unfinished = [task for task in tasks.values() if not task['completed']]
        def unresolved_key(item):
            members = item.get('members')
            if (not isinstance(members, list) or not members or
                    any(not isinstance(member, str) or member not in original for member in members)):
                raise ValueError('未完成任务成员无效：' + set_id)
            return tuple(sorted(members)), item['reason']
        if Counter(map(unresolved_key, unfinished)) != Counter(map(unresolved_key, reasons)):
            raise ValueError('第四步未完成任务与原因不一致：' + set_id)
        groups = snapshot.get('groups')
        if not isinstance(groups, list):
            raise ValueError('程序分组缺失：' + set_id)
        try:
            refs = [identity(ref) for group in groups for ref in group['members']]
            ids = [group['id'] for group in groups]
        except (KeyError, TypeError) as exc:
            raise ValueError('程序分组无效：' + set_id) from exc
        if (Counter(refs) != Counter(original.keys()) or len(set(ids)) != len(ids)
                or any(not group.get('members') or not isinstance(group.get('id'), str)
                       or not group['id'] for group in groups)):
            raise ValueError('程序分组成员缺失或重复：' + set_id)
    return by_id


def fingerprint(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return sha256(raw).hexdigest()


def empty_progress(manifest, baseline_id):
    return {
        'schema': 1, 'sample_version': manifest.get('sample_version'),
        'manifest_fingerprint': fingerprint(manifest), 'baseline_fingerprint': baseline_id,
        'synthetic': manifest['synthetic'], 'saved_at': '',
        'sets': [dict(id=candidate['id'], confirmed=False, annotator='', annotated_at='',
                      display_audit={}, boundaries=[],
                      members=[dict(identity=identity(member), evidence_version=member['evidence_version'],
                                    status='pending', group_id='', reason='')
                               for member in candidate['members']])
                 for candidate in manifest['sets']],
    }


def validate_progress(manifest, baseline_id, progress, *, require_final=False):
    """Reject drift and inconsistent decisions before restoring or exporting."""
    if not isinstance(progress, dict) or any((
        progress.get('schema') != 1,
        progress.get('manifest_fingerprint') != fingerprint(manifest),
        progress.get('baseline_fingerprint') != baseline_id,
        progress.get('sample_version') != manifest.get('sample_version'),
        progress.get('synthetic') is not manifest['synthetic'],
    )):
        raise ValueError('进度与样本或程序结果不匹配')
    expected = _sets(manifest)
    actual = _sets(progress)
    if set(expected) != set(actual):
        raise ValueError('进度候选集缺失或重复')
    for set_id, candidate in expected.items():
        state = actual[set_id]
        source = _members(candidate)
        rows = state.get('members')
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError('进度成员无效：' + set_id)
        by_key = {row.get('identity'): row for row in rows}
        if len(by_key) != len(rows) or set(by_key) != set(source):
            raise ValueError('进度成员缺失或重复：' + set_id)
        for key, row in by_key.items():
            if row.get('evidence_version') != source[key]['evidence_version']:
                raise ValueError('进度证据不匹配：' + set_id)
            status, group, reason = row.get('status'), row.get('group_id'), row.get('reason')
            if (status not in ('pending', 'grouped', 'undetermined') or
                    not isinstance(group, str) or not isinstance(reason, str) or
                    (status == 'grouped' and not group.strip()) or
                    (status != 'grouped' and group) or
                    (status == 'undetermined' and not reason.strip())):
                raise ValueError('人工成员状态无效：' + set_id)
        boundaries = state.get('boundaries')
        if not isinstance(boundaries, list):
            raise ValueError('人工边界无效：' + set_id)
        pairs = {}
        for boundary in boundaries:
            if not isinstance(boundary, dict):
                raise ValueError('人工边界无效：' + set_id)
            left, right = boundary.get('left'), boundary.get('right')
            if (left not in source or right not in source or left == right or
                    boundary.get('relation') not in ('same', 'different') or
                    not isinstance(boundary.get('reason'), str) or not boundary['reason'].strip()):
                raise ValueError('人工边界无效：' + set_id)
            pair = tuple(sorted((left, right)))
            if pair in pairs:
                raise ValueError('人工边界重复：' + set_id)
            pairs[pair] = boundary
        if type(state.get('confirmed')) is not bool:
            raise ValueError('人工确认状态无效：' + set_id)
        if state['confirmed']:
            if (any(row['status'] == 'pending' for row in rows) or
                    not str(state.get('annotator', '')).strip() or not state.get('annotated_at') or
                    state.get('display_audit') != {'program': True, 'candidate_source': True,
                                                   'merchant_code': True, 'program_group': True}):
                raise ValueError('确认前须完成成员、标注人和展示核对：' + set_id)
            for left, right in combinations(sorted(source), 2):
                a, b = by_key[left], by_key[right]
                if a['status'] != 'grouped' or b['status'] != 'grouped':
                    continue
                same = a['group_id'] == b['group_id']
                boundary = pairs.get((left, right))
                if boundary and (boundary['relation'] == 'same') != same:
                    raise ValueError('人工边界与分组不一致：' + set_id)
                code_a, code_b = source[left].get('merchant_code'), source[right].get('merchant_code')
                if code_a and code_b and ((code_a == code_b) != same) and not boundary:
                    raise ValueError('同码拆分或异码合并须记录依据：' + set_id)
        elif require_final:
            raise ValueError('全部候选集确认后才能导出最终参照')
    return progress
