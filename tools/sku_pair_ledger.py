"""Reconcile frozen SKU evidence, annotations, candidate edges and historical runs.

All databases are opened read-only. No model or cache-writing code is invoked.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import copy
import hashlib
import itertools
import json
import math
import os
from collections import Counter
from pathlib import Path

from bestseller_monitor.matching import digest
from bestseller_monitor.sku_grouping import identity
from bestseller_monitor.sku_matching import evidence_version
from tools.replay_sku_baseline import _config_info, open_readonly
from tools.sku_annotation_tool import fingerprint, validate_baseline, validate_progress
from tools.sku_baseline_io import load_config, load_input, read_json, source_version
from tools.sku_name_recall_experiment import candidate_snapshot, pair_key


ROOT = Path(__file__).resolve().parents[1]
OUT_ROOT = ROOT / '.scratch/tool-output'
DEFAULT_MANIFEST = OUT_ROOT / 'sku-step3-input-20261030/manifest.json'
DEFAULT_PACK = OUT_ROOT / 'sku-step1-readiness-20261030-v2'
DEFAULT_ANNOTATION = OUT_ROOT / 'sku-annotation-backup-20261101/annotation/sku-annotation-final.json'
DEFAULT_FOURTH = OUT_ROOT / 'sku-step4-live-repaired-20261031/baseline-02-repaired-20261031'
DEFAULT_SEVENTH = OUT_ROOT / 'sku-step7-optimization-20261101-live-c4-s4/c4-s4-20261101'


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def historical_run(path, manifest, *, allow_missing=False):
    frozen = read_json(path / 'frozen.json')
    report = read_json(path / 'report.json')
    paths = [(s['id'], path / 'sets' / s['id'] / 'result.json') for s in manifest['sets']]
    missing = [sid for sid, result_path in paths if not result_path.exists()]
    if missing and allow_missing:
        source = frozen.get('input', {})
        mode = 'offline' if manifest.get('synthetic') is True else 'live'
        if (type(manifest.get('synthetic')) is not bool or frozen.get('mode') != mode or
                report.get('mode') != mode or report.get('synthetic') is not manifest['synthetic'] or
                source.get('synthetic') is not manifest['synthetic'] or
                any(source.get(k) != manifest.get(k) for k in ('schema', 'sample_version', 'analysis', 'provenance'))):
            raise ValueError('historical frozen metadata mismatch')
        original = {s['id']: s for s in manifest['sets']}
        frozen_sets = source.get('sets', [])
        frozen_by_id = {s['id']: s for s in frozen_sets}
        if len(frozen_by_id) != len(frozen_sets) or set(frozen_by_id) != set(original):
            raise ValueError('historical frozen set mismatch')
        total = sum(len(s['members']) for s in manifest['sets'])
        if (report.get('sets') != len(original) or report.get('reported_sets') != len(original) or
                report.get('members') != total or report.get('reported_members') != total):
            raise ValueError('historical report totals mismatch')
        for sid, candidate in original.items():
            saved = frozen_by_id[sid]
            if any(saved.get(k) != v for k, v in candidate.items() if k != 'members'):
                raise ValueError('historical frozen candidate mismatch')
            members = {identity(m): m for m in saved['members']}
            if len(members) != len(saved['members']) or set(members) != {identity(m) for m in candidate['members']}:
                raise ValueError('historical frozen members mismatch')
            for member in candidate['members']:
                stored = members[identity(member)]
                if any(stored.get(k) != v for k, v in member.items()):
                    raise ValueError('historical frozen evidence mismatch')
                try:
                    header, encoded = stored['image_data'].split(',', 1)
                    if header not in ('data:image/png;base64', 'data:image/jpeg;base64',
                                      'data:image/webp;base64', 'data:image/gif;base64'):
                        raise ValueError('invalid image header')
                    image = base64.b64decode(encoded, validate=True)
                    if not member.get('evidence_version') or hashlib.sha256(image).hexdigest() != member.get('image_hash'):
                        raise ValueError('invalid image hash')
                except (KeyError, AttributeError, ValueError, binascii.Error) as exc:
                    raise ValueError('historical frozen image mismatch') from exc
        results = []
        for sid, result_path in paths:
            if sid not in missing:
                result = read_json(result_path)
                if result.get('set_id') != sid:
                    raise ValueError('historical result set mismatch')
                results.append(result)
        completed = sum(r.get('complete') is True for r in results)
        reported_complete = report.get('complete_sets')
        if type(reported_complete) is not int or not completed <= reported_complete <= completed + len(missing):
            raise ValueError('historical completion total inconsistent')
        for result in results:
            sid = result.get('set_id')
            if sid not in original:
                raise ValueError('historical result set mismatch')
            sub_manifest = dict(manifest, sets=[original[sid]])
            sub_frozen = copy.deepcopy(frozen)
            sub_frozen['input']['sets'] = [frozen_by_id[sid]]
            count = len(original[sid]['members'])
            sub_report = dict(report, sets=1, reported_sets=1, members=count, reported_members=count,
                              complete_sets=int(result.get('complete') is True))
            validate_baseline(sub_manifest, sub_frozen, sub_report, [result])
        return {r['set_id']: r for r in results}, None
    results = [read_json(result_path) for _, result_path in paths]
    validate_baseline(manifest, frozen, report, results)
    baseline_id = fingerprint({'report': report, 'results': results,
                               'frozen_fingerprint': frozen.get('fingerprint')})
    return {r['set_id']: r for r in results}, baseline_id


def cache_rows(path):
    if not path.is_file():
        return None
    conn = open_readonly(path)
    try:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sku_judgments'").fetchone()
        if not exists:
            return None
        found = {}
        for pair, signature, raw in conn.execute('SELECT pair, signature, result FROM sku_judgments'):
            key = (pair, signature)
            if key in found:
                found[key] = {'state': 'duplicate'}
                continue
            try:
                result = json.loads(raw)
                confidence = result.get('confidence') if isinstance(result, dict) else None
                valid = (isinstance(result, dict) and isinstance(result.get('same'), bool)
                         and isinstance(confidence, (int, float)) and not isinstance(confidence, bool)
                         and math.isfinite(confidence) and .8 <= confidence <= 1)
            except (ValueError, TypeError):
                result, valid = None, False
            found[key] = {'state': 'valid' if valid else 'invalid', 'result': result}
        return found
    finally:
        conn.close()


def run_context(result, members, window, cache, signature):
    if result is None:
        return {'run_state': 'result_missing', 'task_state': 'unknown', 'cache_state': 'unverifiable'}
    snapshot = result['snapshot']
    historical = {identity(m): m for m in snapshot['members']}
    keys = [identity(m) for m in members]
    same_window = [snapshot.get('start'), snapshot.get('end')] == window
    evidence_ok = all(k in historical and evidence_version(historical[k]) == evidence_version(m)
                      for k, m in zip(keys, members))
    pair = digest({'evidence': sorted(evidence_version(m) for m in members), 'analysis': window})
    tasks = [t for t in snapshot.get('model_tasks', {}).values()
             if t.get('branch') == 'judgment' and len(t.get('members', [])) == 2
             and pair_key(*t['members']) == pair_key(*keys)]
    task_details = []
    for task in tasks:
        task_details.append({'state': task.get('state'), 'cached': task.get('cached'),
                             'signature': task.get('signature'), 'result': task.get('result'),
                             'compatible': bool(same_window and evidence_ok and
                                 task.get('signature') == signature and task.get('context', {}).get('pair') == pair)})
    if not same_window or not evidence_ok:
        cache_state = 'unverifiable'
    elif cache is None:
        cache_state = 'cache_unavailable'
    elif (pair, signature) in cache:
        cache_state = {'valid': 'compatible_valid_result', 'invalid': 'invalid_result',
                       'duplicate': 'duplicate_key'}[cache[(pair, signature)]['state']]
    elif any(key[0] == pair for key in cache):
        cache_state = 'signature_mismatch'
    else:
        cache_state = 'key_absent'
    groups = {identity(ref): g['id'] for g in snapshot.get('groups', []) for ref in g['members']}
    group_relation = None if any(k not in groups for k in keys) else groups[keys[0]] == groups[keys[1]]
    return {'run_state': 'complete' if result.get('complete') else 'incomplete',
            'task_state': 'recorded' if tasks else 'no_pair_task_recorded', 'tasks': task_details,
            'cache_state': cache_state, 'pair_key': pair, 'window_matches': same_window,
            'cache_result': cache[(pair, signature)]['result'] if cache_state == 'compatible_valid_result' else None,
            'evidence_matches': evidence_ok, 'historical_same_group': group_relation}


def build(args):
    raw = read_json(args.manifest)
    data, input_info = load_input(args.manifest, pack=args.pack)
    fourth, baseline_id = historical_run(args.fourth, raw)
    seventh, _ = historical_run(args.seventh, raw, allow_missing=True)
    annotation = read_json(args.annotation)
    validate_progress(raw, baseline_id, annotation, require_final=True)
    config = load_config(args.config)
    config_info, signature = _config_info(args.config)
    if not signature:
        raise ValueError('matching configuration has no judgment signature')
    members = {identity(m): m for s in data['sets'] for m in s['members']}
    rows = {m['identity']: m for s in annotation['sets'] for m in s['members']}
    confirmations = annotation['confirmations']
    boundaries = {pair_key(b['left'], b['right']): b for s in annotation['sets'] for b in s['boundaries']}
    boundaries.update({pair_key(b['left'], b['right']): b for b in annotation['cross_boundaries']})
    owners = {identity(m): s['id'] for s in data['sets'] for m in s['members']}
    caches = {name: {s['id']: cache_rows(path / 'sets' / s['id'] / 'cache.sqlite') for s in data['sets']}
              for name, path in [('fourth', args.fourth), ('seventh', args.seventh)]}
    candidates = {s['id']: candidate_snapshot(data, s, config['candidates'], config['sku_name_recall'])['edges']
                  for s in data['sets']}
    pairs = set(boundaries)
    for candidate in data['sets']:
        pairs.update(itertools.combinations(sorted(identity(m) for m in candidate['members']), 2))
    for group in confirmations.values():
        pairs.update(itertools.combinations(sorted(group['members']), 2))
    counts = Counter()
    ledger = []
    for left, right in sorted(pairs):
        a, b = rows[left], rows[right]
        ga, gb = a.get('group_id'), b.get('group_id')
        confirmed = ga in confirmations and gb in confirmations and a['status'] == b['status'] == 'grouped'
        boundary = boundaries.get((left, right))
        if confirmed and ga == gb:
            label, source = 'same', 'confirmed_group'
        elif confirmed and boundary and boundary['relation'] == 'different':
            label, source = 'different', 'explicit_boundary'
        else:
            label, source = 'unknown', None
        sid = owners[left] if owners[left] == owners[right] else None
        edge = (left, right)
        score = candidates[sid].get(edge) if sid else None
        codes = [members[k].get('merchant_code') for k in edge]
        code_relation = ('unavailable' if not all(codes) else 'same' if codes[0] == codes[1] else 'different')
        entry = {'sample_version': data.get('sample_version'), 'left': left, 'right': right,
                 'left_set': owners[left], 'right_set': owners[right], 'regression': sid == 'SET-003',
                 'human_label': label, 'human_source': source, 'human_groups': [ga, gb],
                 'human_confirmations': [confirmations.get(ga), confirmations.get(gb)],
                 'human_boundary': boundary, 'code_relation': code_relation,
                 'evidence_versions': [members[k]['evidence_version'] for k in edge],
                 'image_hashes': [members[k].get('image_hash') for k in edge],
                 'raw_candidate': (score is not None) if sid else None, 'raw_candidate_score': score,
                 'production_eligible': None, 'production_eligible_reason': 'not_replayed', 'runs': {}}
        for name, results in [('fourth', fourth), ('seventh', seventh)]:
            entry['runs'][name] = (run_context(results.get(sid), [members[left], members[right]],
                                   [data['analysis']['start'], data['analysis']['end']], caches[name].get(sid), signature)
                                   if sid else {'run_state': 'cross_set_not_evaluated', 'task_state': 'unknown',
                                                'cache_state': 'unverifiable'})
            counts[name + ':cache:' + entry['runs'][name]['cache_state']] += 1
        counts['human:' + label] += 1
        counts['candidate:' + str(entry['raw_candidate'])] += 1
        ledger.append(entry)
    history_files = {}
    for name, path in [('fourth', args.fourth), ('seventh', args.seventh)]:
        paths = [path / 'frozen.json', path / 'report.json']
        paths += [path / 'sets' / s['id'] / filename for s in data['sets']
                  for filename in ('result.json', 'cache.sqlite', 'cache.sqlite-wal')]
        history_files[name] = {str(p): sha(p) for p in paths if p.is_file()}
    summary = {'sample_version': data.get('sample_version'), 'input': input_info,
               'annotation_sha256': sha(args.annotation), 'config': config_info,
               'manifest_sha256': sha(args.manifest), 'pairs': len(ledger), 'counts': dict(counts),
               'source': source_version(), 'ledger_sha256': sha(__file__),
               'history_files_sha256': history_files, 'python_hash_seed': os.environ.get('PYTHONHASHSEED'),
               'historical_validation': {'fourth': {'scope': 'complete', 'missing_sets': []},
                   'seventh': {'scope': 'partial' if len(seventh) != len(raw['sets']) else 'complete',
                               'missing_sets': [s['id'] for s in raw['sets'] if s['id'] not in seventh]}},
               'judgment_signature': signature,
               'limitations': ['Raw candidates are not production eligibility.',
                               'Cache keys are not current-path coverage.',
                               'Different confirmed groups are not explicit negative boundaries.'],
               'model_requests': 0}
    return ledger, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--manifest', type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument('--pack', type=Path, default=DEFAULT_PACK)
    parser.add_argument('--annotation', type=Path, default=DEFAULT_ANNOTATION)
    parser.add_argument('--fourth', type=Path, default=DEFAULT_FOURTH)
    parser.add_argument('--seventh', type=Path, default=DEFAULT_SEVENTH)
    parser.add_argument('--config', type=Path, default=ROOT / 'config/analysis.toml')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('output directory already exists')
    if args.output.resolve().parent != OUT_ROOT.resolve():
        parser.error('output must be a new direct child of .scratch/tool-output')
    if not os.environ.get('PYTHONHASHSEED', '').isdigit():
        parser.error('set a fixed numeric PYTHONHASHSEED before starting the process')
    ledger, summary = build(args)
    args.output.mkdir(parents=True, exist_ok=False)
    with (args.output / 'pairs.jsonl').open('x', encoding='utf-8', newline='\n') as stream:
        for row in ledger:
            stream.write(json.dumps(row, ensure_ascii=False) + '\n')
    (args.output / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'output': str(args.output), 'pairs': len(ledger), 'model_requests': 0}))


if __name__ == '__main__':
    main()
