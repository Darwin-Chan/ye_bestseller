"""Acceptance through the formal local HTTP service and a real Edge browser."""
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright, expect
from bestseller_monitor.analysis_store import DraftStore
from bestseller_monitor.db import SKU_IMAGE_OWN
from helpers import product_picture
from test_analysis import serve
import test_sku_drafts


class TwoLevelBrowserTests(unittest.TestCase):
    observe = test_sku_drafts.SkuDraftTests.observe

    def setUp(self):
        test_sku_drafts.SkuDraftTests.setUp(self)
        self.server, thread = serve(self.service)
        def stop():
            self.server.shutdown()
            self.server.server_close()
            thread.join()
        self.addCleanup(stop)
        pw = sync_playwright().start()
        self.addCleanup(pw.stop)
        self.browser = pw.chromium.launch(channel="msedge", headless=True)
        self.addCleanup(self.browser.close)
        self.page = self.browser.new_page(viewport={"width": 1920, "height": 1080})
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.goto(f"http://127.0.0.1:{self.server.server_port}")

    def seed(self, rows, image=None):
        for day, stock in [("2026-09-07", 100), ("2026-09-14", 80)]:
            self.observe(day, [dict(row, sku_stock=stock) for row in rows],
                         title="长商品名称：家用餐具与包装规格核对 " * 3, image=image)

    def begin(self):
        self.page.locator("#start").fill("2026-09-07")
        self.page.locator("#end").fill("2026-09-14")
        self.page.locator("#begin").click()
        expect(self.page.locator("#reviewPage")).to_be_visible()
        expect(self.page.locator(".sku-evidence-card").first).to_be_visible()
        self.aid = self.page.evaluate("currentSnapshot.id")

    def retain(self, label):
        target = os.environ.get("SKU_TWO_LEVEL_ARTIFACTS")
        if target:
            folder = Path(target)
            folder.mkdir(parents=True, exist_ok=True)
            self.page.screenshot(path=str(folder / (label + ".png")), full_page=True)
        self.assertEqual([], self.errors)

    def execute(self):
        self.page.locator("#skuOperationApply").click()
        expect(self.page.locator("#skuOperationDialog")).not_to_be_visible()

    def button(self, text):
        return self.page.get_by_role("button", name=text, exact=True)

    def test_many_members_unified_edit_search_add_and_viewports(self):
        own = dict(product_picture("red"), source=SKU_IMAGE_OWN)
        self.seed([dict(sku_id=f"s{i:02}", sku_name=f"规格 {i:02} #A#", sku_price=5,
                        sku_image_evidence=own) for i in range(34)] +
                  [dict(sku_id="outside", sku_name="其他规格 #B#", sku_price=8)],
                  image=product_picture("blue"))
        self.begin()
        expect(self.page.locator(".sku-evidence-card")).to_have_count(34)
        expect(self.page.locator("#skuDensity")).to_have_value("detail")
        expect(self.page.locator("#groupDetail")).not_to_contain_text("组销量")
        for removed in ("匹配 SKU 名称", "区间销量", "观测时间", "完整观测", "库存："):
            expect(self.page.locator("#groupDetail")).not_to_contain_text(removed)
        self.assertTrue(self.page.locator("#groupDetail").evaluate("e=>e.scrollHeight>e.clientHeight"))
        self.assertEqual("contain", self.page.locator("#products img").first.evaluate("e=>getComputedStyle(e).objectFit"))
        self.retain("detail-1920x1080")
        self.page.locator("#skuDensity").select_option("compact")
        self.assertEqual(2, len(self.page.locator(".sku-members").evaluate("e=>getComputedStyle(e).gridTemplateColumns.split(' ')")))
        self.retain("compact-1920x1080")
        self.page.set_viewport_size({"width": 1024, "height": 768})
        self.assertEqual(1, len(self.page.locator(".sku-members").evaluate("e=>getComputedStyle(e).gridTemplateColumns.split(' ')")))
        self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 1024)
        self.page.get_by_role("checkbox", name="选择 SKU s00", exact=True).check()
        self.page.get_by_role("checkbox", name="选择 SKU s01", exact=True).check()
        before = self.service.get(self.aid)
        self.button("一起拆出").click()
        expect(self.page.locator("#skuOperationImpact")).to_contain_text("2 个 SKU")
        self.page.locator("#skuOperationDialog").get_by_role("button", name="取消", exact=True).click()
        self.assertEqual(before, self.service.get(self.aid))
        self.button("一起拆出").click()
        self.execute()
        draft = self.service.get(self.aid)
        split = next(g for g in draft["groups"] if {r["sku_id"] for r in g["members"]} == {"s00", "s01"})
        self.assertFalse(split["confirmed"])
        self.assertIsNone(split["parent_id"])
        self.page.locator("#skuQuery").fill(split["id"])
        expect(self.page.locator(".sku-evidence-card")).to_have_count(2)
        self.button("搜索添加 SKU").click()
        self.page.locator("#addQuery").fill("outside")
        self.page.get_by_role("checkbox", name="添加 SKU outside", exact=True).check()
        self.button("将所选 SKU 添加到当前子层").click()
        self.execute()
        expect(self.page.locator(".sku-evidence-card")).to_have_count(3)
        expect(self.page.locator('[data-sku="outside"]')).to_contain_text("同次商品主图代填，非 SKU 专图")
        self.assertEqual(35, sum(len(g["members"]) for g in self.service.get(self.aid)["groups"]))
        self.page.get_by_role("checkbox", name="选择 SKU s00", exact=True).check()
        self.button("移动所选 SKU").click()
        target = next(g for g in draft["groups"] if len(g["members"]) == 32)
        self.page.locator("#skuTargetQuery").fill(target["id"])
        self.page.locator(".target-choice").click()
        self.execute()
        self.assertEqual(2, len(self.service.get(self.aid)["groups"]))
        self.retain("unified-edit-1024x768")

    def test_hundreds_children_paging_selection_filters_and_navigation(self):
        self.seed([dict(sku_id=f"sku{i:03}", sku_name=f"规格 {i:03} #C{i:03}#") for i in range(215)])
        self.begin()
        self.page.locator("#parentTab").click()
        expect(self.page.locator("#parentRows tr")).to_have_count(50)
        expect(self.page.locator("#parentPageInfo")).to_contain_text("总数 215")
        self.button("选择当前页").click()
        expect(self.page.locator("#parentSelectionCount")).to_contain_text("已选 50")
        self.page.locator("#parentNext").click()
        self.page.locator("#parentRows input").first.check()
        expect(self.page.locator("#parentSelectionCount")).to_contain_text("已选 51")
        self.page.locator("#skuQuery").fill("sku000")
        expect(self.page.locator("#parentRows tr")).to_have_count(1)
        expect(self.page.locator("#parentSelectionCount")).to_contain_text("筛选范围外 50")
        self.page.locator("#selectionPolicy").select_option("clear")
        self.page.locator("#skuQuery").fill("sku001")
        expect(self.page.locator("#parentSelectionCount")).to_contain_text("已选 0")
        self.page.locator("#skuQuery").fill("")
        self.page.locator("#parentPageSize").select_option("100")
        expect(self.page.locator("#parentRows tr")).to_have_count(100)
        self.page.locator("#parentPageSize").select_option("20")
        self.page.locator("#parentJump").fill("11")
        self.button("跳转").click()
        expect(self.page.locator("#parentRows tr")).to_have_count(15)
        target = self.page.locator("#parentRows button[data-group]").last
        child_id = target.get_attribute("data-group")
        self.retain("parent-215-1920x1080")
        target.click()
        expect(self.page.locator("#groupDetail h3")).to_contain_text(child_id)
        self.page.locator("#parentTab").click()
        self.page.locator("#parentSort").select_option("sku")
        self.page.locator("#parentAssignment").select_option("unassigned")
        self.page.locator("#parentChildStatus").select_option("pending")
        self.page.locator("#parentIssue").select_option("abnormal")
        self.button("选择筛选结果").click()
        expect(self.page.locator("#parentSelectionCount")).to_contain_text("已选 215")
        self.button("用所选子层建立母层").click()
        self.execute()
        expect(self.page.locator("#parentList button")).to_have_count(1)
        self.page.locator("#parentAssignment").select_option("assigned")
        expect(self.page.locator("#parentPageInfo")).to_contain_text("筛选 215")
        self.page.locator("#parentMemberSearch").fill("sku214")
        expect(self.page.locator(".parent-member:visible")).to_have_count(1)
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 1280)
        self.retain("parent-215-1280x800")
        self.page.locator("#saveDraft").click()
        expect(self.page.locator("#saveStatus")).to_contain_text("已保存")
        self.page.reload()
        expect(self.page.locator("#reviewPage")).to_be_visible()
        self.page.locator("#parentTab").click()
        expect(self.page.locator("#parentList button")).to_have_count(1)

    def test_two_level_gate_results_edit_failure_restore_and_offline_export(self):
        self.seed([dict(sku_id="a", sku_name="红 #A#"), dict(sku_id="b", sku_name="蓝 #B#")])
        self.begin()
        expect(self.page.locator("#saveAndView")).to_be_disabled()
        self.page.locator("#parentTab").click()
        self.button("选择筛选结果").click()
        self.button("用所选子层建立母层").click()
        self.execute()
        self.button("确认母层").click()
        expect(self.page.locator("#error")).to_contain_text("子层")
        self.button("选择筛选结果").click()
        self.button("确认所选子层").click()
        expect(self.page.locator("#parentRows")).to_contain_text("已确认")
        self.button("确认母层").click()
        expect(self.page.locator("#saveAndView")).to_be_enabled()
        self.page.locator("#saveAndView").click()
        expect(self.page.locator("#results")).to_be_visible()
        expect(self.page.locator("#ranking > details")).to_have_count(2)
        self.page.locator("#backToReview").click()
        self.page.locator("#parentTab").click()
        for checkbox in self.page.locator("#parentRows input").all():
            checkbox.uncheck()
        self.page.locator("#parentRows input").first.check()
        self.button("移出母层").click()
        self.execute()
        expect(self.page.locator("#saveAndView")).to_be_disabled()
        expect(self.page.locator("#saveStatus")).to_contain_text("待归母层")
        disk_before = self.service.store.read(self.aid).payload
        with patch.object(DraftStore, "write_sku", side_effect=OSError("验收模拟：磁盘不可写")):
            self.page.locator("#saveDraft").click()
            expect(self.page.locator("#error")).to_contain_text("保存分析草稿失败，请重试")
        self.assertEqual(disk_before, self.service.store.read(self.aid).payload)
        self.assertTrue(self.service.get(self.aid)["dirty"])
        expect(self.page.locator("#dirtyStatus")).to_contain_text("未保存")
        self.retain("save-failure-keeps-memory")
        self.page.locator("#parentAssignment").select_option("unassigned")
        self.button("选择筛选结果").click()
        self.button("转移到母层").click()
        self.page.locator(".target-choice").click()
        self.execute()
        self.button("确认母层").click()
        expect(self.page.locator("#saveAndView")).to_be_enabled()
        self.page.locator("#saveAndView").click()
        expect(self.page.locator("#results")).to_be_visible()
        self.page.reload()
        expect(self.page.locator("#results")).to_be_visible()
        self.page.locator("#exportReport").click()
        expect(self.page.locator("#exportStatus")).to_contain_text("已导出")
        report = next(self.service.config.output.glob("*.html"))
        context = self.browser.new_context(offline=True)
        self.addCleanup(context.close)
        offline = context.new_page()
        offline.goto(report.as_uri())
        expect(offline.locator("details.rank")).to_have_count(2)
        self.retain("confirmed-results-child-statistics")


    def test_old_exclusion_restores_visibly_without_rewriting_history_on_open(self):
        from sku_confirmation_helpers import seed_legacy_exclusion
        self.seed([dict(sku_id="old", sku_name="旧排除 #OLD#"),
                   dict(sku_id="keep", sku_name="正常成员 #KEEP#")])
        self.begin()
        draft = self.service.get(self.aid)
        ref = next(g["members"][0] for g in draft["groups"] if g["members"][0]["sku_id"] == "old")
        restored = seed_legacy_exclusion(self.service, draft, ref)
        disk = self.service.store.read(self.aid).payload
        ledger = self.service.store.sku_ledger()
        self.page.reload()
        expect(self.page.locator("#snapshotInfo")).to_contain_text("已恢复 1 个原人工排除的 SKU，请重新确认")
        self.page.locator("#skuQuery").fill("old")
        expect(self.page.locator(".sku-evidence-card")).to_have_count(1)
        expect(self.page.locator(".group-status")).to_have_text("待确认")
        self.assertEqual(0, self.page.get_by_role("button", name="排除", exact=True).count())
        self.assertEqual(0, self.page.get_by_role("button", name="撤销排除", exact=True).count())
        self.assertEqual(disk, self.service.store.read(self.aid).payload)
        self.assertTrue(restored["dirty"])
        self.retain("legacy-exclusion-restored")
        self.page.locator("#saveDraft").click()
        expect(self.page.locator("#saveStatus")).to_contain_text("已保存")
        self.assertEqual(ledger, self.service.store.sku_ledger())
        self.page.reload()
        expect(self.page.locator("#snapshotInfo")).to_contain_text("已恢复 1 个")
