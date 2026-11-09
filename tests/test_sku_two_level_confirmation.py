"""Public service contracts for SKU two-level confirmation."""
import unittest
import copy

import test_sku_drafts
from bestseller_monitor.analysis import AnalysisService
from bestseller_monitor.sku_grouping import identity
from bestseller_monitor.sku_confirmation import ensure_parent_groups, record_program_results


class ParentEvidenceTests(unittest.TestCase):
    def test_unknown_candidate_cannot_be_recorded_as_zero_matches(self):
        members = [dict(shop_key='s', offer_id='o', sku_id=str(i), product_name='p',
                        raw_sku_name='', matching_input={}, matching_state='judged') for i in range(3)]
        members[0]['dual_judgments'] = [
            dict(member=identity(members[1]), child=dict(relation='different', confidence=.9)),
            dict(member=identity(members[2]), child=dict(relation='uncertain', confidence=.9)),
        ]
        snapshot = dict(members=members, groups=[dict(id=str(i), members=[m]) for i, m in enumerate(members)])
        record_program_results(snapshot)
        self.assertNotIn('program_match', members[0])

    def test_conflicts_missing_pairs_and_overlaps_are_conservative_and_stable(self):
        refs = [dict(shop_key='shop', offer_id='offer', sku_id=str(i)) for i in range(4)]
        evidence = [(identity(refs[a]), identity(refs[b]), same) for a, b, same in
                    [(0, 1, True), (0, 2, True), (1, 2, True), (1, 2, False), (2, 3, True)]]
        def run():
            snapshot = dict(groups=[dict(id=str(i), members=[ref]) for i, ref in enumerate(refs)])
            ensure_parent_groups(snapshot, evidence)
            return [p['children'] for p in snapshot['parent_groups']]
        self.assertEqual([['0', '1'], ['2', '3']], run())
        self.assertEqual(run(), run())

    def test_existing_assignments_are_not_rearranged(self):
        refs = [dict(shop_key='s', offer_id='o', sku_id=str(i)) for i in range(2)]
        snapshot = dict(groups=[dict(id=str(i), members=[ref]) for i, ref in enumerate(refs)],
                        parent_groups=[dict(id='manual', children=['0'], confirmed=True)])
        ensure_parent_groups(snapshot, [(identity(refs[0]), identity(refs[1]), True)])
        self.assertEqual(['0'], snapshot['parent_groups'][0]['children'])
        self.assertTrue(snapshot['parent_groups'][0]['confirmed'])
        self.assertEqual([['0'], ['1']], [p['children'] for p in snapshot['parent_groups']])


class RemovalOfExclusionTests(unittest.TestCase):
    setUp = test_sku_drafts.SkuDraftTests.setUp
    observe = test_sku_drafts.SkuDraftTests.observe
    def test_manual_exclusion_actions_are_rejected_without_changing_draft(self):
        self.observe('2026-09-07', [dict(sku_id='s', sku_name='红色', sku_stock=100)])
        self.observe('2026-09-14', [dict(sku_id='s', sku_name='红色', sku_stock=80)])
        draft = self.service.start('2026-09-07', '2026-09-14')
        group = draft['groups'][0]
        member = group['members'][0]
        for action in ('exclude', 'undo_exclude'):
            with self.subTest(action=action):
                with self.assertRaisesRegex(ValueError, '不支持'):
                    self.service.edit_group(draft['id'], action, group['id'], member)
                self.assertEqual(draft, self.service.get(draft['id']))

    def test_opening_old_exclusion_restores_pending_without_rewriting_saved_draft(self):
        self.observe('2026-09-07', [dict(sku_id='s', sku_name='红色', sku_stock=100)])
        self.observe('2026-09-14', [dict(sku_id='s', sku_name='红色', sku_stock=80)])
        draft = self.service.start('2026-09-07', '2026-09-14')
        self.service.save_draft(draft['id'])
        old = copy.deepcopy(self.service.store.read(draft['id']).payload)
        old['groups'][0].update(excluded_group=True, manual_reason='人工排除', confirmed=False)
        old['excluded_skus'] = [identity(old['members'][0])]
        self.service.store.write_sku(old)

        restored = AnalysisService(self.service.config, running=lambda: False).get(draft['id'])
        self.assertFalse(restored['groups'][0]['excluded_group'])
        self.assertFalse(restored['groups'][0]['confirmed'])
        self.assertEqual(1, restored['restored_exclusion_count'])
        self.assertEqual(old, self.service.store.read(draft['id']).payload)

    def test_new_analysis_ignores_old_shared_exclusion(self):
        self.observe('2026-09-07', [dict(sku_id='s', sku_name='红色', sku_stock=100)])
        self.observe('2026-09-14', [dict(sku_id='s', sku_name='红色', sku_stock=80)])
        first = self.service.start('2026-09-07', '2026-09-14')
        key = identity(first['members'][0])
        ledger = {'groups': [], 'excluded_skus': [[key, 'old-machine']], 'excluded_pairs': []}
        self.service.store.write_sku(dict(first, saved_at='2026-11-01T00:00:00Z'), decisions=ledger)
        before = self.service.store.sku_ledger()
        second = self.service.start('2026-09-07', '2026-09-14')
        self.assertFalse(second['groups'][0]['excluded_group'])
        self.service.save_draft(second['id'])
        self.assertEqual(before['excluded_skus'], self.service.store.sku_ledger()['excluded_skus'])


class TwoLevelConfirmationTests(unittest.TestCase):
    setUp = test_sku_drafts.SkuDraftTests.setUp
    observe = test_sku_drafts.SkuDraftTests.observe

    def start(self):
        for day, stock in [('2026-09-07', 100), ('2026-09-14', 80)]:
            self.observe(day, [dict(sku_id='r', sku_name='红 #A#', sku_stock=stock),
                               dict(sku_id='b', sku_name='蓝 #A#', sku_stock=stock),
                               dict(sku_id='g', sku_name='绿 #B#', sku_stock=stock)])
        return self.service.start('2026-09-07', '2026-09-14')

    def start_with_manual_pair(self):
        draft = self.start()
        first, second = draft['groups'][:2]
        return self.service.edit_skus(draft['id'], 'move', second['members'], first['id'])

    def test_parent_confirmation_gate_save_restore_and_transfer(self):
        d = self.start(); aid = d['id']; ids = [g['id'] for g in d['groups']]
        self.service.confirm_groups(aid, ids)
        with self.assertRaisesRegex(ValueError, '母层'):
            self.service.save_and_view(aid)
        d = self.service.edit_parent_groups(aid, 'create', ids)
        parent = d['parent_groups'][0]['id']
        d = self.service.edit_parent_groups(aid, 'confirm', [parent])
        self.assertTrue(d['confirmation_gate']['ready'])
        saved = self.service.save_and_view(aid)
        restarted = AnalysisService(self.service.config, running=lambda: False)
        self.assertEqual(saved['parent_groups'], restarted.get(aid)['parent_groups'])
        d = self.service.edit_parent_groups(aid, 'remove', [ids[0]])
        self.assertTrue(all(g['confirmed'] for g in d['groups']))
        self.assertFalse(d['parent_groups'][0]['confirmed'])
        self.assertFalse(d['confirmation_gate']['ready'])

    def test_bulk_split_is_atomic_and_preserves_member_order(self):
        d = self.start_with_manual_pair(); aid = d['id']; group = next(g for g in d['groups'] if len(g['members']) == 2)
        refs = group['members']; before = self.service.get(aid)
        with self.assertRaises(ValueError):
            self.service.edit_skus(aid, 'move', refs + [dict(shop_key='missing', offer_id='x', sku_id='x')], d['groups'][0]['id'])
        self.assertEqual(before, self.service.get(aid))
        d = self.service.edit_skus(aid, 'split', refs[::-1])
        new = next(g for g in d['groups'] if g['members'] == refs[::-1])
        self.assertFalse(new['confirmed'])
        parent = next(p for p in d['parent_groups'] if p['id'] == new['parent_id'])
        self.assertEqual([new['id']], parent['children'])
        self.assertFalse(parent['confirmed'])
        first_member = next(m for m in d['members'] if identity(m) == identity(refs[-1]))
        self.assertIn(first_member['raw_sku_name'], new['name'])
        self.assertEqual(3, sum(len(g['members']) for g in d['groups']))

    def test_remove_children_from_multiple_parents_creates_one_parent_and_persists(self):
        d = self.start(); aid = d['id']; ids = [g['id'] for g in d['groups']]
        self.service.confirm_groups(aid, ids)
        d = self.service.edit_parent_groups(aid, 'create', [ids[0]])
        d = self.service.edit_parent_groups(aid, 'create', [ids[1]])
        old_parents = {p['id'] for p in d['parent_groups']}
        d = self.service.edit_parent_groups(aid, 'remove', ids[::-1])
        self.assertEqual(1, len(d['parent_groups']))
        parent = d['parent_groups'][0]
        self.assertNotIn(parent['id'], old_parents)
        self.assertEqual(ids[::-1], parent['children'])
        self.assertEqual(next(g['name'] for g in d['groups'] if g['id'] == ids[-1]), parent['name'])
        self.assertFalse(parent['confirmed'])
        self.assertTrue(all(g['confirmed'] for g in d['groups']))
        saved = self.service.save_draft(aid)
        restarted = AnalysisService(self.service.config, running=lambda: False)
        self.assertEqual(saved['parent_groups'], restarted.get(aid)['parent_groups'])

    def test_remove_child_invalidates_original_parent_and_preserves_child_confirmation(self):
        d = self.start(); aid = d['id']; ids = [g['id'] for g in d['groups']]
        self.service.confirm_groups(aid, ids)
        d = self.service.edit_parent_groups(aid, 'create', ids)
        original = d['parent_groups'][0]['id']
        self.service.edit_parent_groups(aid, 'confirm', [original])
        d = self.service.edit_parent_groups(aid, 'remove', [ids[0]])
        self.assertEqual(2, len(d['parent_groups']))
        by_id = {p['id']: p for p in d['parent_groups']}
        self.assertEqual(ids[1:], by_id[original]['children'])
        self.assertTrue(all(not p['confirmed'] for p in by_id.values()))
        self.assertTrue(all(g['confirmed'] for g in d['groups']))

    def test_new_group_display_codes_are_unique_retired_and_persisted(self):
        d = self.start(); aid = d['id']
        if not any(len(g['members']) == 2 for g in d['groups']):
            first, second = d['groups'][:2]
            d = self.service.edit_skus(aid, 'move', second['members'], first['id'])
        original = next(g for g in d['groups'] if len(g['members']) == 2)
        d = self.service.edit_skus(aid, 'split', [original['members'][0]])
        created = next(g for g in d['groups'] if g['id'].startswith('sku-manual-'))
        code = created['display_code']
        parent = next(p for p in d['parent_groups'] if p['id'] == created['parent_id'])
        self.assertRegex(code, r'^[A-Za-z0-9]{1,4}$')
        self.assertRegex(parent['display_code'], r'^[A-Za-z0-9]{1,4}$')
        self.assertNotEqual(code, parent['display_code'])
        d = self.service.edit_skus(aid, 'move', created['members'], original['id'])
        original = next(g for g in d['groups'] if g['id'] == original['id'])
        d = self.service.edit_skus(aid, 'split', [original['members'][0]])
        replacement = next(g for g in d['groups'] if g['id'].startswith('sku-manual-'))
        self.assertNotEqual(code, replacement['display_code'])
        saved = self.service.save_draft(aid)
        restarted = AnalysisService(self.service.config, running=lambda: False).get(aid)
        self.assertEqual(saved['groups'], restarted['groups'])
        self.assertEqual(saved['parent_groups'], restarted['parent_groups'])
        retried = self.service.retry_matching(aid)
        old_codes = {g['id']: g.get('display_code') for g in saved['groups'] + saved['parent_groups']}
        new_codes = {g['id']: g.get('display_code') for g in retried['groups'] + retried['parent_groups']}
        for group_id in old_codes.keys() & new_codes.keys():
            self.assertEqual(old_codes[group_id], new_codes[group_id])
        self.assertEqual(len([code for code in new_codes.values() if code]),
                         len({code for code in new_codes.values() if code}))

    def test_parent_atomicity_transfer_cleanup_and_withdraw(self):
        d = self.start(); aid = d['id']; ids = [g['id'] for g in d['groups']]
        for gid in ids:
            d = self.service.edit_parent_groups(aid, 'create', [gid])
        pids = [p['id'] for p in d['parent_groups']]
        before = self.service.get(aid)
        for action, refs, target in [('move', ids, pids[0]), ('remove', [ids[0], 'missing'], None),
                                     ('confirm', pids, None)]:
            with self.subTest(action=action):
                with self.assertRaises(ValueError):
                    self.service.edit_parent_groups(aid, action, refs, target)
                self.assertEqual(before, self.service.get(aid))
        self.service.confirm_groups(aid, ids)
        self.service.edit_parent_groups(aid, 'confirm', pids)
        d = self.service.edit_parent_groups(aid, 'move', [ids[0]], pids[1])
        self.assertEqual(len(ids) - 1, len(d['parent_groups']))
        moved_parent = next(p for p in d['parent_groups'] if p['id'] == pids[1])
        self.assertEqual([ids[1], ids[0]], moved_parent['children'])
        self.assertTrue(all(g['confirmed'] for g in d['groups']))
        self.assertFalse(moved_parent['confirmed'])
        self.service.edit_parent_groups(aid, 'confirm', [pids[1]])
        d = self.service.withdraw_groups(aid, [ids[0]])
        self.assertFalse(next(p for p in d['parent_groups'] if p['id'] == pids[1])['confirmed'])
        self.assertFalse(d['confirmation_gate']['ready'])

    def test_edit_invalidates_both_parents_and_names_follow_join_order(self):
        d = self.start_with_manual_pair(); aid = d['id']; ids = [g['id'] for g in d['groups']]
        for gid in ids:
            d = self.service.edit_parent_groups(aid, 'create', [gid])
        self.service.confirm_groups(aid, ids)
        d = self.service.edit_parent_groups(aid, 'confirm', [p['id'] for p in d['parent_groups']])
        source = next(g for g in d['groups'] if len(g['members']) == 2)
        target = next(g for g in d['groups'] if len(g['members']) == 1)
        first = source['members'][0]
        d = self.service.edit_skus(aid, 'move', [first], target['id'])
        self.assertTrue(all(not g['confirmed'] for g in d['groups']))
        self.assertTrue(all(not p['confirmed'] for p in d['parent_groups']))
        source_now = next(g for g in d['groups'] if g['id'] == source['id'])
        self.assertNotEqual(source['name'], source_now['name'])
        target_now = next(g for g in d['groups'] if g['id'] == target['id'])
        self.assertEqual(target['name'], target_now['name'])
        self.assertEqual(first, target_now['members'][-1])
        self.service.save_draft(aid)
        restored = AnalysisService(self.service.config, running=lambda:False).get(aid)
        self.assertEqual(d['groups'], restored['groups'])
        self.assertEqual(d['parent_groups'], restored['parent_groups'])

    def test_new_analysis_does_not_reuse_parents_and_failed_save_keeps_changes(self):
        from unittest.mock import patch
        d = self.start(); aid=d['id']; ids=[g['id'] for g in d['groups']]
        self.service.confirm_groups(aid, ids)
        d=self.service.edit_parent_groups(aid, 'create', ids)
        d=self.service.edit_parent_groups(aid, 'confirm', [d['parent_groups'][0]['id']])
        saved=self.service.save_and_view(aid)
        disk=copy.deepcopy(self.service.store.read(aid).payload)
        d=self.service.edit_parent_groups(aid, 'remove', [ids[0]])
        with patch('bestseller_monitor.analysis_store.DraftStore.write_sku', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):self.service.save_draft(aid)
        self.assertEqual(d, self.service.get(aid))
        self.assertEqual(disk, self.service.store.read(aid).payload)
        newer=self.service.start('2026-09-07','2026-09-14')
        self.assertEqual(len(newer['groups']), len(newer['parent_groups']))
        self.assertTrue(all(not p['confirmed'] for p in newer['parent_groups']))
        self.assertTrue(set(p['id'] for p in saved['parent_groups']).isdisjoint(
            p['id'] for p in newer['parent_groups']))
        self.assertTrue(all(g['confirmed'] for g in newer['groups']))
        self.assertEqual(0, newer['confirmation_gate']['unassigned'])
        self.assertEqual(saved['parent_groups'], AnalysisService(self.service.config,running=lambda:False).get(aid)['parent_groups'])

    def test_reliable_program_result_survives_manual_moves(self):
        d=self.start();aid=d['id']
        member=d['members'][0]
        self.assertNotIn('program_match', member)
        source, target = d['groups'][:2]
        d=self.service.edit_skus(aid,'move',source['members'],target['id'])
        after=next(m for m in d['members'] if identity(m)==identity(member))
        self.assertNotIn('program_match', after)

    def test_legacy_exclusion_group_collision_does_not_block_new_manual_shared_decision(self):
        d=self.start();aid=d['id'];g=next(g for g in d['groups'] if len(g['members'])==1)
        from bestseller_monitor.sku_matching import evidence_version
        m=next(m for m in d['members'] if identity(m)==identity(g['members'][0]))
        row=dict(members=[[identity(m),evidence_version(m)]],confirmed=False,excluded=True,
                 group_id=g['id'],machine_id='old-machine')
        from bestseller_monitor.analysis_store import DraftStore
        DraftStore(self.service.store.path, 'old-machine').write_sku(dict(d,saved_at='2026-11-01T00:00:00Z'),decisions=dict(
            groups=[row],excluded_skus=[],excluded_pairs=[]))
        self.service.confirm_groups(aid,[g['id']]);self.service.save_draft(aid)
        ledger=self.service.store.sku_ledger()
        active=[r for r in ledger['groups'] if r['members']==row['members'] and not r['excluded']]
        self.assertEqual(1,len(active),'历史排除不能占用新的非排除判断')
        self.assertTrue(active[0]['confirmed'])
        from contextlib import closing
        with closing(self.service.store._connect()) as conn:
            archived=[r[0] for r in conn.execute('SELECT payload FROM sku_legacy_exclusions')]
        self.assertTrue(any('old-machine' in r and g['id'] in r for r in archived))
        # Reverse delivery order: an incoming legacy row cannot be replaced in
        # history by the normal group already occupying its active-table key.
        incoming = dict(row, group_id='old-remote-group', machine_id='later-old-machine')
        before = self.service.store.sku_ledger()
        self.service.store.merge_incoming_sku(dict(groups=[incoming], excluded_skus=[], excluded_pairs=[]),
                                            source='later-old-machine', seen_at='2026-11-09T00:00:00Z')
        self.assertEqual(before, self.service.store.sku_ledger())
        import json
        with closing(self.service.store._connect()) as conn:
            history = [json.loads(r[0]) for r in conn.execute('SELECT payload FROM sku_legacy_exclusions')]
        self.assertTrue(any(r.get('excluded') and r.get('group_id') == 'old-remote-group'
                            and r.get('machine_id') == 'later-old-machine' for r in history))


    def test_retry_source_name_change_cascades_and_keeps_current_parents(self):
        d = self.start(); aid = d['id']
        ids = [g['id'] for g in d['groups']]
        self.service.confirm_groups(aid, ids)
        d = self.service.edit_parent_groups(aid, 'create', ids)
        pid = d['parent_groups'][0]['id']
        self.service.edit_parent_groups(aid, 'confirm', [pid])
        self.service.save_draft(aid)
        first = d['groups'][0]['members'][0]['sku_id']
        self.observe('2026-09-14', [dict(sku_id='r', sku_name='红新款 #A#', sku_stock=80),
            dict(sku_id='b', sku_name='蓝新款 #A#', sku_stock=80),
            dict(sku_id='g', sku_name='绿新款 #B#', sku_stock=80)], title='新商品名称')
        updated = self.service.retry_matching(aid)
        parent = updated['parent_groups'][0]
        self.assertEqual(pid, parent['id'])
        self.assertEqual(ids, parent['children'])
        self.assertIn('新商品名称', parent['name'])
        group = next(g for g in updated['groups'] if g['id'] == ids[0])
        self.assertEqual(first, group['members'][0]['sku_id'])
        self.assertEqual(group['name'], parent['name'])
        self.assertFalse(parent['confirmed'])
        self.assertFalse(updated['confirmation_gate']['ready'])

    def test_export_cannot_bypass_parent_gate_and_invalid_batches_are_atomic(self):
        d = self.start(); aid = d['id']
        self.service.confirm_groups(aid, [g['id'] for g in d['groups']])
        self.service.save_draft(aid)
        with self.assertRaises(ValueError):
            self.service.export(aid, '<!doctype html><html></html>')
        before = self.service.get(aid)
        ref = before['groups'][0]['members'][0]
        for refs in (None, [], [ref, ref], [ref, {}], ['invalid']):
            with self.subTest(refs=refs):
                with self.assertRaises(ValueError):
                    self.service.edit_skus(aid, 'split', refs)
                self.assertEqual(before, self.service.get(aid))

    def test_new_analysis_drops_stale_program_zero_after_new_candidate_arrives(self):
        self.observe('2026-09-14', [dict(sku_id='a', sku_name='#A#', sku_stock=80)])
        d = self.service.start('2026-09-07', '2026-09-14')
        self.assertNotIn('program_match', d['members'][0])
        self.service.confirm_groups(d['id'], [d['groups'][0]['id']])
        self.service.save_draft(d['id'])
        self.observe('2026-09-14', [dict(sku_id='a', sku_name='#A#', sku_stock=80),
                                  dict(sku_id='b', sku_name='#A#', sku_stock=80)])
        newer = self.service.start('2026-09-07', '2026-09-14')
        old = next(m for m in newer['members'] if m['sku_id'] == 'a')
        self.assertNotEqual(0, old.get('program_match', {}).get('count'))
