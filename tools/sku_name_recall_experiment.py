"""Compare SKU-name candidate recall against the existing product/image recall.

This tool only builds candidate edges. It never opens the production cache or
calls a model. Historical labels come from the step-six pair-records export.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from collections import Counter, defaultdict
from pathlib import Path

from bestseller_monitor.matching import scored_pairs
from tools.sku_baseline_io import load_input, snapshot_for


REPO = Path(__file__).resolve().parents[1]
DEFAULT_ANNOTATION = REPO / '.scratch/tool-output/sku-step6-annotation-analysis-20261101/pair-records.jsonl'
DEFAULT_OUTPUT = REPO / '.scratch/tool-output/sku-name-recall-20261102'


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding='utf-8').splitlines() if line.strip()]


def pair_key(left, right):
    return tuple(sorted((left, right)))


def sku_identity(member):
    """Match the step-six relation key: shop, offer and platform SKU."""
    return json.dumps([member['shop_key'], member['offer_id'], member['sku_id']], ensure_ascii=False)


def percentile(values, fraction):
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(len(ordered) * fraction) - 1))]


def relation_index(records):
    result = defaultdict(dict)
    for row in records:
        left, right = pair_key(row['left'], row['right'])
        result[row['set_id']][(left, right)] = row['manual_relation']
    return result


def candidate_snapshot(data, candidate, limit, enabled):
    snapshot = snapshot_for(data, candidate)
    eligible = sorted((m for m in snapshot['members'] if m.get('image_data')), key=sku_identity)
    scores = scored_pairs(eligible, limit, sku_name_recall=enabled)
    edges = {pair_key(sku_identity(eligible[i]), sku_identity(eligible[j])): score
             for (i, j), score in scores.items()}
    adjacency = Counter()
    ranked = defaultdict(list)
    for (i, j), score in scores.items():
        left, right = sku_identity(eligible[i]), sku_identity(eligible[j])
        adjacency[left] += 1
        adjacency[right] += 1
        ranked[left].append((score, right))
        ranked[right].append((score, left))
    for key in ranked:
        ranked[key].sort(key=lambda row: (-row[0], row[1]))
    return dict(edges=edges, adjacency=adjacency, ranked=ranked, members=eligible)


def summarize_setting(candidates, data, relations, limit, enabled, baseline=None, min_score=4):
    per_set = []
    all_edges = {}
    total_members = 0
    displaced = 0
    ranking_changes = 0
    all_degrees = []
    for candidate in data['sets']:
        current = candidate_snapshot(data, candidate, limit, enabled)
        sid = candidate['id']
        labels = relations.get(sid, {})
        same_total = sum(value == 'same' for value in labels.values())
        same_recalled = sum(labels.get(edge) == 'same' for edge in current['edges'])
        different_recalled = sum(labels.get(edge) == 'different' for edge in current['edges'])
        baseline_edges = set(baseline[sid]['edges']) if baseline else None
        current_edges = set(current['edges'])
        added = current_edges - baseline_edges if baseline_edges is not None else set()
        removed = baseline_edges - current_edges if baseline_edges is not None else set()
        added_same = sum(labels.get(edge) == 'same' for edge in added)
        added_different = sum(labels.get(edge) == 'different' for edge in added)
        removed_same = sum(labels.get(edge) == 'same' for edge in removed)
        removed_different = sum(labels.get(edge) == 'different' for edge in removed)
        qualified_edges = {edge for edge, score in current['edges'].items() if score >= min_score}
        added_qualified = {edge for edge in added if current['edges'].get(edge, 0) >= min_score}
        if baseline:
            for key, rows in current['ranked'].items():
                if rows != baseline[sid]['ranked'].get(key, []):
                    ranking_changes += 1
            displaced += len(removed)
        degrees = [current['adjacency'][sku_identity(member)] for member in current['members']]
        all_degrees.extend(degrees)
        total_members += len(current['members'])
        for edge, score in current['edges'].items():
            all_edges[(sid, edge)] = score
        per_set.append(dict(
            set_id=sid,
            members=len(current['members']),
            candidate_edges=len(current_edges),
            added_edges=len(added),
            removed_edges=len(removed),
            added_same=added_same,
            added_different=added_different,
            removed_same=removed_same,
            removed_different=removed_different,
            score_qualified_edges=len(qualified_edges),
            added_score_qualified=len(added_qualified),
            same_total=same_total,
            same_recalled=same_recalled,
            different_recalled=different_recalled,
            average_candidates=round(sum(degrees) / len(current['members']), 4) if current['members'] else 0,
            p95_candidates=percentile(degrees, .95),
            max_candidates=max(degrees, default=0),
        ))
    same_total = sum(row['same_total'] for row in per_set)
    same_recalled = sum(row['same_recalled'] for row in per_set)
    return dict(
        candidates=limit,
        sku_name_recall=enabled,
        total_candidate_edges=len(all_edges),
        total_members=total_members,
        same_relation_edges=same_total,
        same_relation_recalled=same_recalled,
        same_relation_recall=(same_recalled / same_total if same_total else None),
        potential_non_same_edges=sum(row['different_recalled'] for row in per_set),
        added_edges=sum(row['added_edges'] for row in per_set),
        added_same=sum(row['added_same'] for row in per_set),
        added_different=sum(row['added_different'] for row in per_set),
        removed_same=sum(row['removed_same'] for row in per_set),
        removed_different=sum(row['removed_different'] for row in per_set),
        score_qualified_edges=sum(row['score_qualified_edges'] for row in per_set),
        added_score_qualified=sum(row['added_score_qualified'] for row in per_set),
        displaced_baseline_edges=displaced,
        ranking_changed_member_lists=ranking_changes,
        average_candidates=(sum(row['average_candidates'] * row['members'] for row in per_set) /
                            total_members if total_members else 0),
        p95_candidates=percentile(all_degrees, .95),
        max_candidates=max((row['max_candidates'] for row in per_set), default=0),
        per_set=per_set,
    )


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--pack', type=Path, required=True)
    parser.add_argument('--annotation', type=Path, default=DEFAULT_ANNOTATION)
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--candidates', type=int, nargs='+', default=[4, 6, 8, 12])
    args = parser.parse_args(argv)

    data, inputs = load_input(args.manifest, pack=args.pack)
    relations = relation_index(read_jsonl(args.annotation))
    args.output.mkdir(parents=True, exist_ok=False)
    save = lambda name, value: (args.output / name).write_text(
        json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')

    reports = {}
    all_rows = []
    for limit in args.candidates:
        baseline_cache = {}
        for candidate in data['sets']:
            current = candidate_snapshot(data, candidate, limit, False)
            baseline_cache[candidate['id']] = current
        baseline = summarize_setting(args.candidates, data, relations, limit, False)
        enabled = summarize_setting(args.candidates, data, relations, limit, True, baseline=baseline_cache)
        key = str(limit)
        reports[key] = dict(baseline=baseline, sku_name_enabled=enabled)
        all_rows.extend((dict(candidates=limit, mode='baseline', **row) for row in baseline['per_set']))
        all_rows.extend((dict(candidates=limit, mode='sku_name_enabled', **row) for row in enabled['per_set']))

    save('summary.json', dict(schema=1, source=dict(manifest=str(args.manifest), pack=str(args.pack),
                                                     annotation=str(args.annotation)),
                              reports=reports))
    with (args.output / 'per-set.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        fields = ['candidates', 'mode', 'set_id', 'members', 'candidate_edges', 'added_edges',
                  'removed_edges', 'added_same', 'added_different', 'removed_same', 'removed_different',
                  'score_qualified_edges', 'added_score_qualified', 'same_total', 'same_recalled',
                  'different_recalled', 'average_candidates', 'p95_candidates', 'max_candidates']
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows({key: row.get(key) for key in fields} for row in all_rows)

    set003 = {}
    target_pairs = [
        ('["A07", "965813853784", "default"]', '["A08", "965153982691", "default"]'),
        ('["A07", "965813853784", "default"]', '["A11", "964670663706", "default"]'),
        ('["A08", "965153982691", "default"]', '["A11", "964670663706", "default"]'),
    ]
    for limit in args.candidates:
        for mode, enabled in (('baseline', False), ('sku_name_enabled', True)):
            current = candidate_snapshot(data, next(s for s in data['sets'] if s['id'] == 'SET-003'), limit, enabled)
            set003.setdefault(str(limit), {})[mode] = [dict(left=left, right=right,
                recalled=pair_key(left, right) in current['edges'],
                score=current['edges'].get(pair_key(left, right))) for left, right in target_pairs]
    save('set003.json', set003)
    print(json.dumps(dict(output=str(args.output), settings=list(reports)), ensure_ascii=False))


if __name__ == '__main__':
    main()
