import subprocess
import sys
import tempfile
import unittest
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from bestseller_monitor.matching import digest
from bestseller_monitor.sku_grouping import identity
from bestseller_monitor.sku_matching import evidence_version
from tools import sku_pair_ledger as ledger
from tools import run_sku_baseline as runner
from tools import sku_annotation_tool as annotation_tool
from tests.test_run_sku_baseline import BaselineFixtures


class PairLedgerCliTests(unittest.TestCase):
    def test_existing_output_directory_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'existing'
            output.mkdir()
            marker = output / 'marker'
            marker.write_text('keep', encoding='utf-8')
            result = subprocess.run(
                [sys.executable, '-m', 'tools.sku_pair_ledger', '--output', str(output)],
                capture_output=True, text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('output directory already exists', result.stderr)
            self.assertEqual(marker.read_text(encoding='utf-8'), 'keep')

    def test_nested_output_is_rejected_before_inputs_are_read(self):
        output = ledger.OUT_ROOT / 'existing-historical-evidence' / 'nested-output-rejected'
        result = subprocess.run([sys.executable, '-m', 'tools.sku_pair_ledger', '--output', str(output)],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('direct child', result.stderr)


class CacheEvidenceTests(BaselineFixtures, unittest.TestCase):
    def test_matching_key_requires_valid_unambiguous_result(self):
        db = self.root / 'cache.sqlite'
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute('CREATE TABLE sku_judgments(pair TEXT, signature TEXT, result TEXT)')
            conn.executemany('INSERT INTO sku_judgments VALUES (?,?,?)', [
                ('valid', 'sig', json.dumps({'same': True, 'confidence': .9})),
                ('invalid', 'sig', 'not json'),
                ('duplicate', 'sig', json.dumps({'same': True, 'confidence': .9})),
                ('duplicate', 'sig', json.dumps({'same': False, 'confidence': .9})),
            ])
        before = db.read_bytes()
        cache = ledger.cache_rows(db)
        self.assertEqual(cache[('valid', 'sig')]['state'], 'valid')
        self.assertEqual(cache[('invalid', 'sig')]['state'], 'invalid')
        self.assertEqual(cache[('duplicate', 'sig')]['state'], 'duplicate')
        self.assertEqual(before, db.read_bytes())

    def test_window_and_evidence_mismatch_never_validate_cache(self):
        members = [self.member('1'), self.member('2')]
        window = ['2026-10-01', '2026-10-02']
        pair = digest({'evidence': sorted(evidence_version(m) for m in members), 'analysis': window})
        cache = {(pair, 'sig'): {'state': 'valid', 'result': {'same': True, 'confidence': .9}}}
        result = {'complete': False, 'snapshot': {'members': members, 'start': window[0],
                  'end': window[1], 'model_tasks': {}, 'groups': []}}
        self.assertEqual(ledger.run_context(result, members, window, cache, 'sig')['cache_state'], 'compatible_valid_result')
        self.assertEqual(ledger.run_context(result, members, ['other', window[1]], cache, 'sig')['cache_state'], 'unverifiable')
        altered = [dict(members[0], raw_sku_name='different'), members[1]]
        self.assertEqual(ledger.run_context(result, altered, window, cache, 'sig')['cache_state'], 'unverifiable')
        self.assertEqual(ledger.run_context(result, members, window, cache, 'other')['cache_state'], 'signature_mismatch')
        self.assertEqual(ledger.run_context(result, members, window, {}, 'sig')['task_state'], 'no_pair_task_recorded')

    def test_task_and_cache_are_independent_and_inconclusive_is_preserved(self):
        members = [self.member('1'), self.member('2')]
        window = ['2026-10-01', '2026-10-02']
        pair = digest({'evidence': sorted(evidence_version(m) for m in members), 'analysis': window})
        task = dict(branch='judgment', members=[identity(m) for m in members], state='inconclusive',
                    cached=False, signature='sig', context={'pair': pair}, result=None)
        result = dict(complete=False, snapshot=dict(members=members, start=window[0], end=window[1],
                      groups=[], model_tasks={'t': task}))
        cache = {(pair, 'sig'): {'state': 'valid', 'result': {'same': True, 'confidence': .9}}}
        context = ledger.run_context(result, members, window, cache, 'sig')
        self.assertEqual(context['task_state'], 'recorded')
        self.assertEqual(context['tasks'][0]['state'], 'inconclusive')
        self.assertTrue(context['tasks'][0]['compatible'])
        self.assertEqual(context['cache_state'], 'compatible_valid_result')
        task['signature'] = 'other'
        self.assertFalse(ledger.run_context(result, members, window, cache, 'sig')['tasks'][0]['compatible'])
        self.assertEqual(ledger.run_context(None, members, window, cache, 'sig')['cache_state'], 'unverifiable')


class SyntheticEndToEndTests(BaselineFixtures, unittest.TestCase):
    def test_cli_reconciles_verified_synthetic_inputs_without_network_or_writes(self):
        from PIL import Image
        self.config.write_text('[analysis]\ndatabase="synthetic.sqlite"\n' +
                               self.config.read_text(encoding='utf-8'), encoding='utf-8')
        members = [self.member(str(i), name) for i, name in enumerate(('#A#', '#A#', '#B#', '#C#'))]
        for i, member in enumerate(members):
            image = self.root / f'{i}.png'
            Image.new('RGB', (12, 12), (i * 50, 0, 0)).save(image)
            member.update(asset_path=image.name, image_hash=ledger.sha(image), image_source='sku', image_error='')
            member['evidence_version'] = evidence_version(member)
        source = self.manifest(members[:3])
        manifest = json.loads(source.read_text(encoding='utf-8'))
        manifest['sets'][0]['id'] = 'SET-003'
        manifest['sets'].append(dict(id='SET-NEW', stratum='1-10', candidate_source='synthetic',
                                     members=members[3:]))
        source.write_text(json.dumps(manifest), encoding='utf-8')
        fixtures = self.root / 'responses.json'
        level = dict(relation='different', confidence=.95, reason='synthetic difference')
        judgment = dict(value=dict(child=level, parent=level))
        fixtures.write_text(json.dumps({'responses': {'judgment': [judgment] * 3, 'recommendation': []}}), encoding='utf-8')
        runs = [self.root / 'fourth', self.root / 'seventh']
        with patch('bestseller_monitor.matching.urlopen', side_effect=AssertionError('network forbidden')):
            for run in runs:
                runner.run(source, self.config, run, mode='offline', fixtures=fixtures)
            _, baseline_id = ledger.historical_run(runs[0], manifest)
            progress = annotation_tool.migrate_progress(
                manifest, baseline_id, annotation_tool.empty_progress(manifest, baseline_id))
            rows = [row for state in progress['sets'] for row in state['members']]
            for row, group in zip(rows, ['a', 'a', 'b', 'c']):
                row.update(status='grouped', group_id=group)
            boundary = dict(left=rows[0]['identity'], right=rows[2]['identity'], relation='different',
                            reason='synthetic visual difference', annotator='tester', annotated_at='2026-11-08')
            progress['sets'][0]['boundaries'].append(boundary)
            audit = dict(program=True, candidate_source=True, merchant_code=True, program_group=True)
            for group in ('a', 'b', 'c'):
                group_members = sorted(row['identity'] for row in rows if row['group_id'] == group)
                relevant = [boundary] if group in ('a', 'b') else []
                progress['confirmations'][group] = dict(members=group_members, annotator='tester',
                    annotated_at='2026-11-08', display_audit=audit, boundary_snapshot=relevant)
            annotation = self.root / 'annotation.json'
            annotation.write_text(json.dumps(progress), encoding='utf-8')
            inputs = [source, self.config, fixtures, annotation]
            inputs += [p for run in runs for p in run.rglob('*') if p.is_file()]
            before = {p: p.read_bytes() for p in inputs}
            output = self.root / 'outputs' / 'result'
            argv = ['sku_pair_ledger', '--output', str(output), '--manifest', str(source),
                    '--annotation', str(annotation), '--fourth', str(runs[0]), '--seventh', str(runs[1]),
                    '--config', str(self.config)]
            with patch.object(ledger, 'OUT_ROOT', output.parent), patch.object(sys, 'argv', argv), \
                    patch.dict(os.environ, {'PYTHONHASHSEED': '0'}):
                ledger.main()
            self.assertEqual(before, {p: p.read_bytes() for p in inputs})
        entries = [json.loads(line) for line in (output / 'pairs.jsonl').read_text(encoding='utf-8').splitlines()]
        by_pair = {frozenset((entry['left'], entry['right'])): entry for entry in entries}
        def pair(a, b):
            return by_pair[frozenset((rows[a]['identity'], rows[b]['identity']))]
        self.assertEqual(pair(0, 1)['human_label'], 'same')
        self.assertEqual(pair(0, 2)['human_label'], 'different')
        self.assertEqual(pair(1, 2)['human_label'], 'unknown')
        self.assertTrue(pair(0, 1)['regression'])
        self.assertIsNone(pair(0, 1)['production_eligible'])
        self.assertNotIn(frozenset((rows[0]['identity'], rows[3]['identity'])), by_pair)
        self.assertEqual(pair(0, 1)['runs']['fourth']['task_state'], 'recorded')
        summary = json.loads((output / 'summary.json').read_text(encoding='utf-8'))
        self.assertEqual(summary['model_requests'], 0)
        self.assertEqual(summary['pairs'], 3)

        missing = runs[1] / 'sets' / 'SET-003' / 'result.json'
        missing.unlink()
        partial_output = self.root / 'outputs' / 'partial'
        argv[2] = str(partial_output)
        with patch.object(ledger, 'OUT_ROOT', partial_output.parent), patch.object(sys, 'argv', argv), \
                patch.dict(os.environ, {'PYTHONHASHSEED': '0'}), \
                patch('bestseller_monitor.matching.urlopen', side_effect=AssertionError('network forbidden')):
            ledger.main()
        partial = [json.loads(line) for line in (partial_output / 'pairs.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertTrue(all(row['runs']['seventh']['run_state'] == 'result_missing' for row in partial))
        self.assertTrue(all(row['runs']['seventh']['cache_state'] == 'unverifiable' for row in partial))
        partial_summary = json.loads((partial_output / 'summary.json').read_text(encoding='utf-8'))
        self.assertEqual(partial_summary['historical_validation']['seventh']['missing_sets'], ['SET-003'])
        frozen_path = runs[1] / 'frozen.json'
        frozen_original = frozen_path.read_bytes()
        frozen = json.loads(frozen_original)
        frozen['input']['sets'][0]['members'][0]['image_data'] = 'data:image/png;base64,YQ=='
        frozen_path.write_text(json.dumps(frozen), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'frozen image mismatch'):
            ledger.historical_run(runs[1], manifest, allow_missing=True)
        frozen_path.write_bytes(frozen_original)
        present = runs[1] / 'sets' / 'SET-NEW' / 'result.json'
        present_original = present.read_bytes()
        altered = json.loads(present_original)
        altered['set_id'] = 'SET-003'
        present.write_text(json.dumps(altered), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'result set mismatch'):
            ledger.historical_run(runs[1], manifest, allow_missing=True)
        present.write_bytes(present_original)
        (runs[0] / 'sets' / 'SET-003' / 'result.json').unlink()
        argv[2] = str(self.root / 'outputs' / 'invalid')
        with patch.object(ledger, 'OUT_ROOT', partial_output.parent), patch.object(sys, 'argv', argv), \
                patch.dict(os.environ, {'PYTHONHASHSEED': '0'}):
            with self.assertRaises(FileNotFoundError):
                ledger.main()


if __name__ == '__main__':
    unittest.main()
