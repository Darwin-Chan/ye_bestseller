"""Public boundaries of the local SKU research annotation tool."""
import copy
import json
import io
import sqlite3
import tempfile
from contextlib import closing
import unittest
from pathlib import Path

from tools import sku_annotation_tool as tool
from tools.sku_baseline_io import load_input, snapshot_for
from tools.sku_annotation_server import App, observation_prices, workbook_bytes
from bestseller_monitor.sku_grouping import identity
from openpyxl import load_workbook


class ObservationPriceTests(unittest.TestCase):
    def test_price_requires_matching_observation_and_unique_sku(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'observations.db'
            with closing(sqlite3.connect(path)) as conn:
                conn.execute('CREATE TABLE sku_observation_batches (id INTEGER, shop_key TEXT, offer_id TEXT, '
                             'observed_at TEXT, source_machine_id TEXT, source_id INTEGER, skus_json TEXT)')
                conn.execute('INSERT INTO sku_observation_batches VALUES (?, ?, ?, ?, ?, ?, ?)',
                             (1, 'shop', 'offer', 'time', 'machine', 3,
                              json.dumps([{'sku_id': 'a', 'sku_price': 0}, {'sku_id': 'b', 'sku_price': 12.5}])))
                conn.commit()
            member = {'shop_key': 'shop', 'offer_id': 'offer', 'sku_id': 'a', 'observed_at': 'time',
                      'provenance': {'local_batch_id': 1, 'source_machine_id': 'machine', 'source_id': 3}}
            manifest = {'sets': [{'members': [member]}]}
            self.assertEqual(observation_prices(manifest, path), {identity(member): 0})
            member['provenance']['source_id'] = 4
            self.assertEqual(observation_prices(manifest, path), {})
            member['provenance']['source_id'] = 3
            member['sku_id'] = 'missing'
            self.assertEqual(observation_prices(manifest, path), {})
            self.assertEqual(observation_prices(manifest, path.with_name('missing.db')), {})


class BaselineImportTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / 'tools/examples/sku_baseline/manifest.json'
        self.manifest = json.loads(path.read_text(encoding='utf-8'))
        data, _ = load_input(path)
        self.frozen = {'mode': 'offline', 'input': data}
        snapshot = snapshot_for(data, data['sets'][0])
        self.result = {'set_id': data['sets'][0]['id'], 'stratum': '1-10',
                       'candidate_source': 'same_offer', 'denominator': 2,
                       'complete': True, 'reasons': [], 'snapshot': snapshot}
        self.report = {'mode': 'offline', 'synthetic': True, 'sets': 1, 'members': 2,
                       'reported_sets': 1, 'reported_members': 2, 'complete_sets': 1}

    def validate(self):
        return tool.validate_baseline(self.manifest, self.frozen, self.report, [self.result])

    def test_failed_reimport_locks_previous_baseline(self):
        app = object.__new__(App)
        app.baseline, app.baseline_id = {'old': {}}, 'old'
        with self.assertRaises(ValueError):
            app.load_baseline(str(Path(__file__).resolve().parent))
        self.assertIsNone(app.baseline)
        self.assertIsNone(app.baseline_id)

    def test_accepts_runner_shaped_synthetic_data(self):
        self.assertEqual(set(self.validate()), {'synthetic-1'})

    def test_rejects_mismatched_frozen_and_snapshot_evidence(self):
        for target, field, value in (
            ('frozen', 'raw_sku_name', 'other'),
            ('snapshot', 'image_hash', 'other'),
            ('snapshot', 'raw_sku_name', 'other'),
            ('snapshot', 'evidence_version', 'other'),
        ):
            with self.subTest(target=target, field=field):
                self.setUp()
                member = (self.frozen['input']['sets'][0]['members'][0] if target == 'frozen'
                          else self.result['snapshot']['members'][0])
                member[field] = value
                with self.assertRaises(ValueError):
                    self.validate()

    def test_rejects_missing_or_duplicate_group_members(self):
        for duplicate in (False, True):
            with self.subTest(duplicate=duplicate):
                self.setUp()
                groups = self.result['snapshot']['groups']
                if duplicate:
                    groups[0]['members'].append(copy.deepcopy(groups[0]['members'][0]))
                else:
                    groups[0]['members'].pop()
                with self.assertRaises(ValueError):
                    self.validate()

    def test_rejects_incomplete_tasks_even_if_result_claims_complete(self):
        self.result['snapshot']['model_tasks'] = {'task': {'completed': False}}
        with self.assertRaisesRegex(ValueError, '未完成'):
            self.validate()

    def test_inconclusive_is_accepted_but_other_unfinished_work_is_not(self):
        refs = [identity(m) for m in self.result['snapshot']['members']]
        task = {'members': refs, 'completed': False, 'state': 'inconclusive', 'reason': '无法判断'}
        self.result['snapshot']['model_tasks'] = {'task': task}
        self.result.update(complete=False, reasons=[{'members': refs, 'kind': 'inconclusive', 'reason': '无法判断'}])
        self.report['complete_sets'] = 0
        self.validate()
        task['state'] = 'failed'
        with self.assertRaises(ValueError):
            self.validate()

    def test_excel_preserves_unfinished_without_false_judgment(self):
        refs = [identity(m) for m in self.result['snapshot']['members']]
        self.result['snapshot']['model_tasks'] = {'task': {'members': refs, 'completed': False,
            'state': 'inconclusive', 'reason': '无法判断', 'result': None}}
        self.result.update(complete=False, reasons=[{'members': refs, 'kind': 'inconclusive', 'reason': '无法判断'}])
        self.report['complete_sets'] = 0
        baseline = self.validate()
        app = type('TestApp', (), {'manifest': self.manifest, 'baseline': baseline, 'baseline_id': 'test'})()
        progress = tool.empty_progress(self.manifest, 'test')
        book = load_workbook(io.BytesIO(workbook_bytes(app, progress, False)))
        sheet = book['annotation_boundaries']
        row = dict(zip([c.value for c in sheet[1]], [c.value for c in sheet[2]]))
        self.assertEqual(row['program_task_state'], 'inconclusive')
        self.assertEqual(row['program_task_completed'], 'False')
        self.assertIsNone(row['program_same'])
        self.assertEqual(row['program_reason'], '无法判断')
        with self.assertRaises(ValueError):
            workbook_bytes(app, progress, True)

    def test_group_excel_has_separate_audit_sheets(self):
        app = type('TestApp', (), {'manifest': self.manifest, 'baseline': self.validate(),
                                    'baseline_id': 'test'})()
        progress = tool.migrate_progress(self.manifest, 'test', tool.empty_progress(self.manifest, 'test'))
        book = load_workbook(io.BytesIO(workbook_bytes(app, progress, False)))
        self.assertIn('annotation_cross_boundaries', book.sheetnames)
        self.assertIn('annotation_group_audit', book.sheetnames)

    def test_final_group_excel_records_group_and_undetermined_audit(self):
        app = type('TestApp', (), {'manifest': self.manifest, 'baseline': self.validate(),
                                    'baseline_id': 'test'})()
        progress = tool.migrate_progress(self.manifest, 'test', tool.empty_progress(self.manifest, 'test'))
        rows = progress['sets'][0]['members']
        audit = {'program': True, 'candidate_source': True, 'merchant_code': True, 'program_group': True}
        rows[0].update(status='grouped', group_id='human-1')
        rows[1].update(status='undetermined', reason='insufficient', annotator='tester',
                       annotated_at='2026-10-31', display_audit=audit)
        progress['confirmations']['human-1'] = {'members': [rows[0]['identity']], 'annotator': 'tester',
            'annotated_at': '2026-10-31', 'display_audit': audit, 'boundary_snapshot': []}
        book = load_workbook(io.BytesIO(workbook_bytes(app, progress, True)))
        sheet = book['annotation_group_audit']
        values = dict(zip([c.value for c in sheet[1]], [c.value for c in sheet[2]]))
        self.assertEqual(values['reference_group_id'], 'human-1')
        self.assertEqual(values['annotator'], 'tester')
        sheet = book['annotation_audit']
        values = dict(zip([c.value for c in sheet[1]], [c.value for c in sheet[2]]))
        self.assertEqual(values['complete_group_confirmation'], 'True')
        del rows[1]['display_audit']
        with self.assertRaisesRegex(ValueError, '未判断项'):
            workbook_bytes(app, progress, True)

    def test_rejects_missing_or_tampered_frozen_image(self):
        for data in (None, 'data:image/png;base64,YWJj', 'data:text/html;base64,YWJj'):
            with self.subTest(data=data):
                self.setUp()
                self.frozen['input']['sets'][0]['members'][0]['image_data'] = data
                with self.assertRaisesRegex(ValueError, '图片证据'):
                    self.validate()

    def test_rejects_sample_date_mode_and_membership_changes(self):
        for change in ('sample', 'date', 'mode', 'identity', 'set'):
            with self.subTest(change=change):
                self.setUp()
                if change == 'sample':
                    self.frozen['input']['sample_version'] = 'different'
                elif change == 'date':
                    self.result['snapshot']['end'] = '2026-10-03'
                elif change == 'mode':
                    self.report['mode'] = 'live'
                elif change == 'identity':
                    self.result['snapshot']['members'][0]['sku_id'] = 'other'
                else:
                    self.result['set_id'] = 'other'
                with self.assertRaises(ValueError):
                    self.validate()

    def test_rejects_incomplete_result_without_unlocking(self):
        manifest = {'schema': 1, 'synthetic': True, 'sample_version': 'test',
                    'analysis': {'start': '2026-10-01', 'end': '2026-10-01'},
                    'sets': [{'id': 's1', 'members': [{'shop_key': 'a', 'offer_id': 'b',
                              'sku_id': 'c', 'evidence_version': 'v', 'image_hash': 'h'}]}]}
        frozen = {'mode': 'offline', 'input': copy.deepcopy(manifest)}
        report = {'mode': 'offline', 'synthetic': True, 'sets': 1, 'members': 1,
                  'reported_sets': 1, 'reported_members': 1, 'complete_sets': 0}
        result = {'set_id': 's1', 'complete': False, 'reasons': [{'reason': 'unfinished'}],
                  'snapshot': {'start': '2026-10-01', 'end': '2026-10-01',
                               'members': manifest['sets'][0]['members'], 'groups': []}}
        with self.assertRaises(ValueError):
            tool.validate_baseline(manifest, frozen, report, [result])


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.manifest = {'synthetic': True, 'sample_version': 'test', 'sets': [
            {'id': 's1', 'members': [
                {'shop_key': 'a', 'offer_id': 'b', 'sku_id': '1', 'evidence_version': 'v1', 'merchant_code': 'x'},
                {'shop_key': 'a', 'offer_id': 'b', 'sku_id': '2', 'evidence_version': 'v2', 'merchant_code': 'x'},
                {'shop_key': 'a', 'offer_id': 'b', 'sku_id': '3', 'evidence_version': 'v3', 'merchant_code': 'y'},
            ]}]}
        self.progress = tool.empty_progress(self.manifest, 'baseline')

    def check(self, **kwargs):
        return tool.validate_progress(self.manifest, 'baseline', self.progress, **kwargs)

    def test_empty_draft_is_valid_but_not_final(self):
        self.check()
        with self.assertRaisesRegex(ValueError, '全部候选集'):
            self.check(require_final=True)

    def test_rejects_missing_duplicate_or_changed_member_and_baseline(self):
        for change in ('missing', 'duplicate', 'evidence', 'baseline'):
            with self.subTest(change=change):
                self.setUp()
                rows = self.progress['sets'][0]['members']
                if change == 'missing': rows.pop()
                elif change == 'duplicate': rows.append(copy.deepcopy(rows[0]))
                elif change == 'evidence': rows[0]['evidence_version'] = 'wrong'
                else: self.progress['baseline_fingerprint'] = 'other'
                with self.assertRaises(ValueError): self.check()

    def test_confirm_requires_complete_members_and_code_exceptions(self):
        state = self.progress['sets'][0]
        state.update(confirmed=True, annotator='业务', annotated_at='2026-10-31',
                     display_audit={'program': True, 'candidate_source': True,
                                    'merchant_code': True, 'program_group': True})
        rows = state['members']
        for row, group in zip(rows, ('1', '2', '1')):
            row.update(status='grouped', group_id=group)
        with self.assertRaisesRegex(ValueError, '依据'): self.check()
        for i, j, relation in ((0, 1, 'different'), (0, 2, 'same')):
            state['boundaries'].append({'left': rows[i]['identity'], 'right': rows[j]['identity'],
                                        'relation': relation, 'reason': '人工核对'})
        self.check(require_final=True)

    def test_legacy_confirm_allows_different_codes_in_same_group_without_boundary(self):
        state = self.progress['sets'][0]
        state.update(confirmed=True, annotator='业务', annotated_at='2026-10-31',
                     display_audit={'program': True, 'candidate_source': True,
                                    'merchant_code': True, 'program_group': True})
        for row in state['members']:
            row.update(status='grouped', group_id='1')
        self.check(require_final=True)

    def test_cross_set_different_codes_same_group_needs_no_boundary(self):
        other = copy.deepcopy(self.manifest['sets'][0])
        other['id'] = 's2'
        for member in other['members']:
            member['shop_key'] = 'other'
        self.manifest['sets'].append(other)
        progress = tool.migrate_progress(self.manifest, 'baseline', tool.empty_progress(self.manifest, 'baseline'))
        a, b = progress['sets'][0]['members'][0], progress['sets'][1]['members'][2]
        for row in (a, b):
            row.update(status='grouped', group_id='a')
        progress['confirmations']['a'] = {'members': sorted([a['identity'], b['identity']]),
            'annotator': '业务', 'annotated_at': '2026-10-31', 'boundary_snapshot': [],
            'display_audit': {'program': True, 'candidate_source': True,
                              'merchant_code': True, 'program_group': True}}
        tool.validate_progress(self.manifest, 'baseline', progress)

    def test_undetermined_requires_reason_and_no_group(self):
        row = self.progress['sets'][0]['members'][0]
        row['status'] = 'undetermined'
        with self.assertRaises(ValueError): self.check()
        row['reason'] = '证据不足'
        self.check()

    def test_legacy_groups_are_namespaced_per_set(self):
        other = copy.deepcopy(self.manifest['sets'][0])
        other['id'] = 's2'
        for member in other['members']:
            member['shop_key'] = 'other'
        self.manifest['sets'].append(other)
        progress = tool.empty_progress(self.manifest, 'baseline')
        for state in progress['sets']:
            state['members'][0].update(status='grouped', group_id='1')
        migrated = tool.migrate_progress(self.manifest, 'baseline', progress)
        self.assertNotEqual(migrated['sets'][0]['members'][0]['group_id'],
                            migrated['sets'][1]['members'][0]['group_id'])
        tool.validate_progress(self.manifest, 'baseline', migrated)

    def test_cross_set_code_split_requires_boundary(self):
        other = copy.deepcopy(self.manifest['sets'][0])
        other['id'] = 's2'
        for member in other['members']:
            member['shop_key'] = 'other'
        self.manifest['sets'].append(other)
        progress = tool.migrate_progress(self.manifest, 'baseline', tool.empty_progress(self.manifest, 'baseline'))
        a, b = (state['members'][0] for state in progress['sets'])
        a.update(status='grouped', group_id='a')
        b.update(status='grouped', group_id='b')
        audit = {'program': True, 'candidate_source': True, 'merchant_code': True, 'program_group': True}
        for group, row in (('a', a), ('b', b)):
            progress['confirmations'][group] = {'members': [row['identity']], 'annotator': '业务',
                'annotated_at': '2026-10-31', 'display_audit': audit, 'boundary_snapshot': []}
        with self.assertRaisesRegex(ValueError, '依据'):
            tool.validate_progress(self.manifest, 'baseline', progress)
        progress['cross_boundaries'].append({'left': a['identity'], 'right': b['identity'],
                                             'relation': 'different', 'reason': '人工核对',
                                             'annotator': '业务', 'annotated_at': '2026-10-31'})
        for confirmation in progress['confirmations'].values():
            confirmation['boundary_snapshot'] = copy.deepcopy(progress['cross_boundaries'])
        tool.validate_progress(self.manifest, 'baseline', progress)
        progress['cross_boundaries'][0]['reason'] = '修改过的依据'
        with self.assertRaisesRegex(ValueError, '边界依据已变更'):
            tool.validate_progress(self.manifest, 'baseline', progress)

    def test_group_progress_rejects_legacy_confirmation_and_non_text_audit(self):
        progress = tool.migrate_progress(self.manifest, 'baseline', self.progress)
        progress['sets'][0]['confirmed'] = True
        with self.assertRaisesRegex(ValueError, '候选集确认状态'):
            tool.validate_progress(self.manifest, 'baseline', progress)
        progress['sets'][0]['confirmed'] = False
        row = progress['sets'][0]['members'][0]
        row.update(status='grouped', group_id='a')
        progress['confirmations']['a'] = {
            'members': [row['identity']], 'annotator': 1, 'annotated_at': '2026-10-31',
            'display_audit': {'program': True, 'candidate_source': True,
                              'merchant_code': True, 'program_group': True}}
        with self.assertRaisesRegex(ValueError, '确认与成员'):
            tool.validate_progress(self.manifest, 'baseline', progress)

    def test_group_confirmation_rejects_changed_members(self):
        progress = tool.migrate_progress(self.manifest, 'baseline', self.progress)
        rows = progress['sets'][0]['members']
        rows[0].update(status='grouped', group_id='a')
        progress['confirmations']['a'] = {
            'members': [rows[0]['identity']], 'annotator': '业务', 'annotated_at': '2026-10-31',
            'display_audit': {'program': True, 'candidate_source': True,
                              'merchant_code': True, 'program_group': True}}
        rows[1].update(status='grouped', group_id='a')
        with self.assertRaisesRegex(ValueError, '确认与成员'):
            tool.validate_progress(self.manifest, 'baseline', progress)


if __name__ == '__main__':
    unittest.main()
