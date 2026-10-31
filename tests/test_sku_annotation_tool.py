"""Public boundaries of the local SKU research annotation tool."""
import copy
import json
import io
import unittest
from pathlib import Path

from tools import sku_annotation_tool as tool
from tools.sku_baseline_io import load_input, snapshot_for
from tools.sku_annotation_server import App, workbook_bytes
from bestseller_monitor.sku_grouping import identity
from openpyxl import load_workbook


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

    def test_undetermined_requires_reason_and_no_group(self):
        row = self.progress['sets'][0]['members'][0]
        row['status'] = 'undetermined'
        with self.assertRaises(ValueError): self.check()
        row['reason'] = '证据不足'
        self.check()


if __name__ == '__main__':
    unittest.main()
