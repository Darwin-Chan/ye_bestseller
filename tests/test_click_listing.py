"""点击式列表的遍历规则：脚本化 adapter，不碰页面对象。

遍历只看页面 adapter 的四件事（准备 / 滚动取卡片 / 拿第 i 张卡 / 推进），
所以这里用 helpers 里的 ScriptedListing 与 FakeCard 就能把「这家店有哪几页、
每页有哪些卡、每张卡读到什么」摆出来，断言 offers、页数、事件与库里的行。
"""
import ast
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

from playwright.sync_api import Error as PlaywrightError

from bestseller_monitor import (browser_pw, click_listing, dedupe, detail, detail_visit,
                                listing, rounds, stop_request, waiting)
from bestseller_monitor.config import Shop
from bestseller_monitor.db import (Database, DayBoundaryReached, DetailBudgetExhausted,
                                   connect, utcnow)
from bestseller_monitor import guard
from bestseller_monitor.guard import InterventionTimeout
from bestseller_monitor.listing import ListingLoadFailed
from frozen_clock import frozen_clock
from helpers import FillingCardsPage, GuardClock, crawler_cfg, FakeCard, ScriptedListing, new_round


class ClickListingTestCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(frozen_clock())
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.conn = connect(Path(tmp.name) / "click.db")
        self.addCleanup(self.conn.close)
        self.db = Database(self.conn)
        # 「今天已经采过」落在更早那一轮（库存行仍是今天的），本轮是今天这一轮。
        self.past_round = new_round(self.db, "A01", run_date="2026-01-01")
        self.round_id = new_round(self.db, "A01")
        self.shop = Shop("A01", "店铺A", "https://A01.example/")
        self.human = MagicMock()
        self.events: list[tuple[str, dict]] = []

    # ---------- 夹具 ----------
    def walk(self, listing_page, cfg=None, **kwargs):
        return click_listing.ShopWalk(
            listing_page, self.shop, cfg or crawler_cfg(), self.human,
            db=self.db, round_id=self.round_id, emit=self.emit, **kwargs)

    def emit(self, event: str, **kw: object) -> None:
        self.events.append((event, kw))
        # 与生产同形：事件面同时落库，失败率/点击口径的用例才看得到同一份事实。
        self.db.event_logger(self.round_id)(event, **kw)

    def event_names(self) -> list[str]:
        return [event for event, _ in self.events]

    def notes(self, event: str) -> list[str]:
        """某个事件的全部备注，按发出顺序。"""
        return [kw.get("note") for name, kw in self.events if name == event]

    def crawl(self, pages, cfg=None, deny_tracker=None):
        page = ScriptedListing(pages)
        offers, pages_read = self.walk(page, cfg, deny_tracker=deny_tracker).run()
        return page, offers, pages_read

    def offer_rows(self):
        return self.conn.execute(
            "SELECT offer_id, rank, list_title FROM shop_offers WHERE round_id=? "
            "ORDER BY rank", (self.round_id,)).fetchall()

    def snapshots(self, page_status):
        return self.conn.execute(
            "SELECT * FROM snapshots WHERE round_id=? AND page_status=?",
            (self.round_id, page_status)).fetchall()

    def collected_today(self, offer_id: str, title: str):
        """把某商品记成「今天已采过」：落在更早那一轮，库存行是今天的。"""
        self.db.submit_inventory_snapshot(
            round_id=self.past_round, shop_key="A01", shop_url="https://A01.example/",
            shop_name="店铺A",
            offer_id=offer_id,
            product_url=f"https://detail.1688.com/offer/{offer_id}.html",
            list_title=title, detail_title=title, main_image_url="",
            sku_rows=[{"sku_name": "默认(单规格)", "sku_stock": 1}],
            collected_at=utcnow(), attempt=1)


class WalkTests(ClickListingTestCase):
    def test_a_shop_with_no_cards_is_a_listing_failure(self):
        with self.assertRaises(ListingLoadFailed):
            self.crawl([[]])

    def test_each_page_is_read_once_and_the_walk_stops_when_there_is_no_next_batch(self):
        page, offers, pages_read = self.crawl([[FakeCard("商品1", offer_id="11")]])

        self.assertEqual((len(offers), pages_read), (1, 1))
        self.assertEqual(page.advanced, [], "没有下一页就不再推进")
        self.assertEqual([row["offer_id"] for row in self.offer_rows()], ["11"])

    def test_the_page_limit_from_the_config_stops_the_walk(self):
        page, offers, pages_read = self.crawl(
            [[FakeCard("商品1", offer_id="11")], [FakeCard("商品2", offer_id="22")]],
            cfg=crawler_cfg(max_pages_per_shop=1))

        self.assertEqual((len(offers), pages_read), (1, 1))
        self.assertEqual(page.scrolled, ["滚动加载新卡片"])

    def test_a_discovered_offer_is_written_to_the_listing_immediately(self):
        self.crawl([[FakeCard("商品1", offer_id="11")]])

        rows = self.offer_rows()
        self.assertEqual([(row["offer_id"], row["list_title"]) for row in rows],
                         [("11", "商品1")])

    def test_the_event_sequence_of_a_successful_card(self):
        self.crawl([[FakeCard("商品1", offer_id="11")]])

        self.assertEqual(self.event_names(), [
            "list_page", "list_cards", "product_open", "popup_open", "detail_parse",
            "click_ok", "popup_close"])

    def test_a_slow_detail_page_is_waited_for_before_the_existing_events_are_emitted(self):
        card = FakeCard(
            "商品1", offer_id="11",
            content_values=[
                "<html>仍在渲染</html>",
                '<script>{"skuInfoMap":{"A":{"skuId":1,"canBookCount":3}}}</script>',
            ],
        )

        with patch.object(waiting.time, "sleep"):
            self.crawl([[card]])

        self.assertEqual(self.event_names(), [
            "list_page", "list_cards", "product_open", "popup_open", "detail_parse",
            "click_ok", "popup_close"])
        self.assertEqual(card.closes, 1)

    def test_a_popup_that_is_still_rendering_settles_instead_of_pausing_the_round(self):
        """票 01（回归）：弹窗刚打开、头几轮判读还读不到可靠文档（本机试采第一张卡即整轮暂停
        的形状）——就绪窗口把它等出来，整轮不被停止异常打断。

        改前红：初次判读读到「尚未可靠加载」即抛 PageEvidenceUnavailable（轮级停止异常），
        遍历在 product_open 之后当场中断。
        """
        card = FakeCard("商品1", offer_id="11", not_ready_reads=2)

        with patch.object(waiting.time, "sleep"):
            self.crawl([[card]])

        self.assertEqual(self.event_names(), [
            "list_page", "list_cards", "product_open", "popup_open", "detail_parse",
            "click_ok", "popup_close"])
        self.assertEqual(card.closes, 1)

    def test_the_event_sequence_of_a_parse_failure(self):
        card = FakeCard("商品1", offer_id="11", observation=detail.Observation.parse_failed(
            RuntimeError("页面结构变了"), "<html></html>"))

        self.crawl([[card]])

        self.assertEqual(self.event_names(), [
            "list_page", "list_cards", "product_open", "popup_open", "click_parse_error",
            "detail_parse", "popup_close"])
        self.assertEqual(len(self.snapshots("失败")), 1)

    def test_the_event_sequence_of_a_read_failure(self):
        """读不到页面只发 click_parse_error（没有 sku_count=0 那条）。"""
        card = FakeCard("商品1", offer_id="11",
                        observation=detail.Observation.read_failed(RuntimeError("页面没了")))

        self.crawl([[card]])

        self.assertEqual(self.event_names(), [
            "list_page", "list_cards", "product_open", "popup_open", "click_parse_error",
            "popup_close"])

    def test_a_card_without_an_offer_id_is_recorded_as_no_popup(self):
        card = FakeCard("商品1", offer_id=None, opened=False)

        result = self.walk(ScriptedListing([[card]])).capture(card, "商品1")

        self.assertIsNone(result)
        self.assertIn("click_no_popup", self.event_names())
        self.assertEqual(self.snapshots("失败"), [])

    def test_a_guard_read_failure_closes_the_opened_detail(self):
        card = FakeCard("商品1", offer_id="11")
        error = PlaywrightError("guard 读取失败")

        with patch.object(detail_visit, "ready_detail_page", side_effect=error):
            with self.assertRaises(PlaywrightError) as raised:
                self.walk(ScriptedListing([[card]])).capture(card, "商品1")

        self.assertIs(raised.exception, error)
        self.assertEqual(card.closes, 1)
        self.assertEqual(self.snapshots("失败"), [])


class ShortPageTests(ClickListingTestCase):
    """issue 14 票 02：一页实际读到多少张卡要留下可判据的事实。

    「短页」＝这一页读到的卡片数少于每页卡片数、**且这一页后面确实翻到了下一页**——
    末页天然可以短，所以判据落在翻页成功之后，而不是「页号还没到本轮的页数预算」。
    """

    def test_every_page_records_how_many_cards_it_read(self):
        self.crawl([[FakeCard("商品1", offer_id="11")], [FakeCard("商品2", offer_id="12")]])

        self.assertEqual(self.notes("list_cards"), ["page=1;count=1", "page=2;count=1"])

    def test_the_rescue_pass_records_its_own_card_counts(self):
        """同名商品补抓那遍与主页同规：每页一条，页号键分开（它今天连数都不记）。"""
        first, second = FakeCard("商品1", offer_id="11"), FakeCard("商品1", offer_id="12")

        self.crawl([[first, second]])

        self.assertEqual(self.notes("list_cards"), ["page=1;count=2", "rescue_page=1;count=2"])

    def test_a_short_page_before_another_one_is_a_warning(self):
        """第 1 页只读到 2 张、后面还有下一页——这一页少读了，必须是一条 WARNING。

        文案**不带「图片总数」这个关键词**：那行 INFO 原样保留，按该关键词做正则聚合的
        巡检脚本不会把同一页重复计一条。
        """
        cards = [FakeCard("商品1", offer_id="11"), FakeCard("商品2", offer_id="12")]

        with self.assertLogs("bestseller_monitor.click_listing", level="WARNING") as logs:
            self.crawl([cards, [FakeCard("商品3", offer_id="13")]])

        short = [line for line in logs.output if "第 1 页只读到 2 张卡" in line]
        self.assertEqual(len(short), 1, f"短页要有一条 WARNING：{logs.output}")
        self.assertIn("后面还有下一页", short[0])
        self.assertIn("少了 28 张", short[0])

    def test_a_short_last_page_is_not_a_warning(self):
        """末页天然可以短（店铺就这么多商品）：后面没有下一页就不是短页，不报。"""
        cards = [FakeCard("商品1", offer_id="11"), FakeCard("商品2", offer_id="12")]

        with self.assertNoLogs("bestseller_monitor.click_listing", level="WARNING"):
            self.crawl([cards])

    def test_the_rescue_pass_reports_its_own_short_page(self):
        """补抓那遍同判据：第 1 页只读到 1 张、后面还有第 2 页 → 一条补抓的 WARNING。"""
        first, second = FakeCard("商品1", offer_id="11"), FakeCard("商品1", offer_id="12")

        with self.assertLogs("bestseller_monitor.click_listing", level="WARNING") as logs:
            self.crawl([[first], [second]])

        self.assertTrue([line for line in logs.output if "补抓第 1 页只读到 1 张卡" in line],
                        f"补抓的短页也要报：{logs.output}")


class SameNameTests(ClickListingTestCase):
    def test_a_same_named_product_is_deferred_without_opening_the_detail(self):
        self.collected_today("11", "商品1")
        card = FakeCard("商品1", offer_id="11")

        self.crawl([[card]])

        self.assertEqual(card.opens, 0, "同名暂缓不该打开详情")
        self.assertIn("defer_samename", self.event_names())
        self.assertEqual([row["offer_id"] for row in self.snapshots("跳过")], ["11"])

    def test_a_repeated_name_triggers_a_second_pass_that_reads_only_that_name(self):
        first, second = FakeCard("商品1", offer_id="11"), FakeCard("商品1", offer_id="12")
        other = FakeCard("别的商品", offer_id="99")

        page, offers, pages_read = self.crawl([[first, second, other]])

        self.assertEqual(page.prepared, ["店铺 A01 首屏", "店铺 A01 补抓首屏"],
                         "同名商品出现后回头补抓一遍")
        self.assertEqual(other.opens, 1, "补抓只读同名的那几张卡")
        self.assertEqual((first.opens, second.opens), (2, 2), "同名的两张都被补抓读过")
        self.assertEqual(len(offers), 3, "补抓不重复计入已发现的商品")

    def test_the_same_offer_seen_twice_keeps_one_listing_row(self):
        first, second = FakeCard("商品1", offer_id="11"), FakeCard("商品1", offer_id="11")

        self.crawl([[first, second]])

        self.assertEqual(len(self.offer_rows()), 1, "同一个商品只有一条榜单行")
        self.assertEqual(len(self.snapshots("成功")), 1, "重复看到不再提交")

    def test_a_deferred_name_still_gets_its_listing_row(self):
        """同名暂缓的商品也要落榜单行，否则它的跳过快照会成为孤儿。"""
        self.collected_today("11", "商品1")

        self.crawl([[FakeCard("商品1", offer_id="11")]])

        self.assertEqual([row["offer_id"] for row in self.offer_rows()], ["11"])
        self.human.before_detail.assert_not_called()

    def test_the_rescue_pass_claims_before_opening_the_card(self):
        """补抓那遍同样先申请机会：预算用尽时那张卡根本不该被点开。

        第一张同名卡在主遍历里被按名暂缓（没占机会），第二张进了详情（占掉唯一的机会）；
        补抓那遍回头读第一张时必须先申请、拿不到就报预算耗尽。
        """
        self.collected_today("11", "商品1")
        deferred = FakeCard("商品1", offer_id="11")
        second = FakeCard("商品1", offer_id="12")

        with self.assertRaises(DetailBudgetExhausted):
            self.crawl([[deferred, second]], cfg=crawler_cfg(max_detail_opportunities_per_round=1))

        self.assertEqual(deferred.opens, 0, "预算用尽时补抓也不该点开卡片")
        self.assertEqual(second.opens, 1)

    def test_the_rescue_pass_stops_when_the_next_page_never_loads(self):
        """补抓翻页也走同一道推进：没有下一批就收工，不再读第二页。"""
        first, second = FakeCard("商品1", offer_id="11"), FakeCard("商品1", offer_id="12")
        page, offers, pages_read = self.crawl([[first, second]])

        self.assertEqual(page.prepared, ["店铺 A01 首屏", "店铺 A01 补抓首屏"])
        self.assertEqual(page.advanced, [], "单页的店没有可推进的下一批")

    def test_the_rescue_pass_advances_with_its_own_describe(self):
        """同名商品分布在两页时，补抓那遍自己翻页（推进的文案与主页那遍分开）。"""
        first, second = FakeCard("商品1", offer_id="11"), FakeCard("商品1", offer_id="12")
        page, offers, pages_read = self.crawl([[first], [second]])

        self.assertEqual(pages_read, 2)
        self.assertEqual(page.advanced,
                         ["店铺 A01 第 1 页",              # 主遍历：第 1 页之后
                          "店铺 A01 补抓第 1 页"],         # 补抓：第 1 页之后
                         "补抓翻页走同一道推进，但文案是自己的")


class DenyTests(ClickListingTestCase):
    def test_late_deny_retries_the_known_product_instead_of_treating_it_as_duplicate(self):
        class LateDenyCard(FakeCard):
            def __init__(self):
                super().__init__("商品1", offer_id="11")
                self._acquires = 0

            def acquire(self):
                opened = super().acquire()
                self._acquires += 1
                if opened is not None and self._acquires == 1:
                    page = opened.page
                    reads = 0

                    def content():
                        nonlocal reads
                        reads += 1
                        if reads == 1:
                            page.url = self.DENY_URL
                            return "<html>仍在渲染</html>"
                        return "<html>deny</html>"

                    page.content = content
                return opened

        card = LateDenyCard()
        with patch.object(waiting.time, "sleep"):
            result = self.walk(ScriptedListing([[card]]),
                               deny_tracker=guard.DenyTracker(600)).capture(card, "商品1")

        self.assertEqual(result, "11")
        self.assertEqual(card.opens, 2)
        self.assertEqual(card.closes, 2, "晚到 deny 每次打开的页面只关闭一次")
        self.assertEqual(len(self.snapshots("成功")), 1)
        self.assertTrue(any("&n=1" in kw.get("note", "")
                            for event, kw in self.events if event == "click_deny"))

    def test_late_deny_does_not_skip_closing_a_newly_denied_retry(self):
        class LateThenDeniedCard(FakeCard):
            def __init__(self):
                super().__init__("商品1", offer_id="11")
                self._acquires = 0

            def acquire(self):
                self._acquires += 1
                if self._acquires == 1:
                    page = super().acquire().page
                    reads = 0

                    def content():
                        nonlocal reads
                        reads += 1
                        if reads == 1:
                            page.url = self.DENY_URL
                            return "<html>仍在渲染</html>"
                        return "<html>deny</html>"

                    page.content = content
                    return detail_visit.OpenedDetail(page)
                if self._acquires == 2:
                    self.opens += 1
                    return detail_visit.OpenedDetail(
                        SimpleNamespace(url=self.DENY_URL,
                                        content=lambda: "<html>deny</html>")
                    )
                return super().acquire()

        card = LateThenDeniedCard()
        with patch.object(waiting.time, "sleep"):
            result = self.walk(ScriptedListing([[card]]),
                               deny_tracker=guard.DenyTracker(600)).capture(card, "商品1")

        self.assertEqual(result, "11")
        self.assertEqual(card.opens, 3)
        self.assertEqual(card.closes, 3, "每个新打开的详情页都应只关闭一次")

    def test_the_third_deny_closes_the_card_and_skips_the_product(self):
        card = FakeCard("商品1", offer_id="11", denied=True)
        tracker = guard.DenyTracker(600)

        # 店铺阈值给到 7：这条用例考的是商品层阶梯（第 3 次跳过商品），
        # 别让店铺层（默认 3，见 ADR-0037）在这之前就把店先弃掉。
        result = self.walk(ScriptedListing([[card]]), cfg=crawler_cfg(deny_shop_limit=7),
                           deny_tracker=tracker).capture(card, "商品1")

        self.assertIsNone(result, "第 3 次 deny 跳过当前商品")
        self.assertEqual(card.opens, 3, "第 1/2 次退避之后还要再试一次")
        self.assertEqual((card.closes, self.human.sleep.call_count), (3, 2),
                         "每次 deny 关掉详情，前两次之间退避")
        self.assertTrue(any("&n=3&skip" in kw.get("note", "")
                            for event, kw in self.events if event == "click_deny"))
        self.assertIn("click_deny", self.event_names())
        self.assertEqual(self.snapshots("失败"), [], "deny 跳过不算失败")

    def test_the_shop_is_skipped_when_deny_hits_the_limit(self):
        card = FakeCard("商品1", offer_id="11", denied=True)
        walk = self.walk(ScriptedListing([[card]]), cfg=crawler_cfg(deny_shop_limit=1),
                         deny_tracker=guard.DenyTracker(600))

        with self.assertRaises(guard.ShopDenyExceeded):
            walk.capture(card, "商品1")


class StopAndBudgetTests(ClickListingTestCase):
    def test_a_same_day_skip_releases_the_slot_the_walk_reserved(self):
        """点击路径在打开卡片前就占了机会；发现今天采过时要把它退回去。"""
        self.collected_today("11", "旧标题")
        card = FakeCard("商品1", offer_id="11")

        self.crawl([[card]])

        self.assertEqual(self.db.detail_opportunity_total(self.round_id), 0,
                         "同日跳过不消耗详情预算")

    def test_the_card_slot_is_bound_to_the_offer_it_opened(self):
        card = FakeCard("商品1", offer_id="11")

        self.crawl([[card]])

        ledger = self.db.detail_opportunities(self.round_id, "A01")
        self.assertEqual([(row["identity"], row["offer_id"]) for row in ledger],
                         [(card.ref, "11")], "机会记在卡片位置上，再绑到它打开的商品")

    def test_a_stop_from_the_reading_path_closes_the_card_and_propagates(self):
        card = FakeCard("商品1", offer_id="11", read_error=DayBoundaryReached())

        with self.assertRaises(DayBoundaryReached):
            self.walk(ScriptedListing([[card]])).capture(card, "商品1")

        self.assertEqual(card.closes, 1, "上抛之前要把它开的详情关掉")
        self.assertIn("popup_close", self.event_names())

    def test_a_stale_round_stops_before_opening_a_card(self):
        stale = new_round(self.db, "A01", run_date="2026-01-01")
        card = FakeCard("商品1", offer_id="11")
        page = ScriptedListing([[card]])
        walk = click_listing.ShopWalk(page, self.shop, crawler_cfg(), self.human,
                                      db=self.db, round_id=stale, emit=self.emit)

        with self.assertRaises(DayBoundaryReached):
            walk.run()

        self.assertEqual(card.opens, 0, "该停就不该点开卡片")

    def test_a_pause_request_stops_at_the_next_card(self):
        started_at = self.db.record_crawler_process(pid=os.getpid(), round_id=self.round_id,
                                                    note="test")
        self.db.request_stop(round_id=self.round_id, kind=stop_request.PAUSE,
                             target_pid=os.getpid(), target_started_at=started_at)
        card = FakeCard("商品1", offer_id="11")
        page = ScriptedListing([[card]])

        with self.assertRaises(stop_request.StopRequested):
            self.walk(page).run()

        self.assertEqual(card.opens, 0)

    def test_the_detail_budget_stops_the_walk_before_opening_the_card(self):
        first, second = FakeCard("商品1", offer_id="11"), FakeCard("商品2", offer_id="22")

        with self.assertRaises(DetailBudgetExhausted):
            self.crawl([[first, second]],
                      cfg=crawler_cfg(max_detail_opportunities_per_round=1))

        self.assertEqual((first.opens, second.opens), (1, 0),
                         "预算用尽时第二张卡都不该点开")


class PlaywrightAdapterTests(ClickListingTestCase):
    """adapter 自己的翻译活儿：点卡片、读页面、滚动。

    「打开之后安顿页面」（滑块等人 / deny 记账）不在这儿了——它归 `guard.ready_detail_page()`，
    由遍历在点开卡片之后叫（候选 04），所以那条等待的用例移到 `test_guard`。
    """

    def test_opening_a_card_only_opens_the_page(self):
        """点卡片只负责把页面打开：诊断工具因此拿到的是原始状态，不被隐式等待挡住。"""
        page, popup = MagicMock(), MagicMock()
        page.expect_popup.return_value.__enter__.return_value = SimpleNamespace(value=popup)

        with patch.object(guard, "intervention_kind", return_value="滑块") as kind, \
             patch.object(guard, "wait_for_resolution",
                          side_effect=InterventionTimeout("超时")) as wait:
            detail_page, again = click_listing.click_card(
                page, MagicMock(), crawler_cfg())

        self.assertIs(detail_page, popup)
        self.assertIs(again, popup)
        popup.on.assert_not_called()      # 弹窗上也不挂响应监听（候选 02）
        kind.assert_not_called()
        wait.assert_not_called()
        self.assertEqual(page.expect_popup.call_args.kwargs["timeout"],
                         browser_pw._WAIT_POPUP_MS)

    def test_the_adapter_does_not_watch_the_response_stream(self):
        """响应流不是判据的证据来源：谁挂监听，谁就在暗示一条没人认的证据链（候选 02）。"""
        page = MagicMock()

        click_listing.PlaywrightListing(page, self.shop, crawler_cfg(), self.human)

        page.on.assert_not_called()

    def test_a_page_that_is_still_filling_gets_a_second_chance(self):
        """issue 14 票 01：窗口里只挂了 20 张、第二次滚动才补到 30——这一页必须读到 30。

        改前红：滚一次没等到新增就收工，这一页被记成 20，后面那 10 个商品整轮没进遍历
        （2026-10-10 A06 少采 10 个就是这一个形状）。
        """
        page = FillingCardsPage([20, 20, 30])

        with patch.object(waiting, "time", GuardClock(step=0.5)):
            count = click_listing.scroll_cards_until_stable(page)

        self.assertEqual(count, 30, "还在挂卡的一页不该被读成短页")
        self.assertGreater(len(page.wheels), 1, "第一次没等到新增时要再滚一次")

    def test_scrolling_stops_after_two_no_change_windows(self):
        """一次不成先再试一次；连续两个窗口都没新增才收工（改前只给一个窗口就收工）。"""
        page = MagicMock()
        page.locator.return_value.count.return_value = 31

        with patch.object(listing, "wait_until", return_value=False) as wait:
            self.assertEqual(click_listing.scroll_cards_until_stable(page), 31)

        self.assertEqual(wait.call_count, 2)
        self.assertEqual(page.mouse.wheel.call_args_list, [call(0, 6000), call(0, 6000)])

    def test_a_page_that_keeps_loading_is_followed_to_the_roll_limit(self):
        """页面一直在长就一直跟，跟到十二轮的滚动上限为止（上限不变、不越界）。"""
        page = FillingCardsPage(list(range(1, 14)))

        with patch.object(waiting, "time", GuardClock(step=0.5)):
            count = click_listing.scroll_cards_until_stable(page)

        self.assertEqual(len(page.wheels), 12, "滚动轮数仍是十二轮上限")
        self.assertEqual(count, 13, "交回的是停下来那一刻的卡片数")

    def test_a_page_is_read_into_an_observation_with_its_main_image(self):
        owner = click_listing.PlaywrightListing(MagicMock(), self.shop, crawler_cfg(), self.human)
        card = owner.card(0)
        detail_page = MagicMock()
        detail_page.url = "https://detail.1688.com/offer/11.html"
        detail_page.content.return_value = (
            '<script>{"skuInfoMap":{"A":{"skuId":1,"canBookCount":1}}}</script>')

        with patch.object(click_listing, "click_card", return_value=(detail_page, MagicMock())), \
             patch.object(detail_visit, "ready_detail_page", return_value=False), \
             patch.object(detail_visit, "intervention_kind", return_value=None), \
             patch.object(detail_visit, "is_deny_url", return_value=False):
            visit = detail_visit.begin_detail_visit(card.acquire, crawler_cfg())
            with patch.object(detail, "extract_main_image", return_value="https://img/1.png"):
                observation = visit.observe(card.url)

        self.assertEqual(card.offer_id, "11")
        self.assertIn("main_image_url", observation.payload)

    def test_a_main_image_failure_is_recorded_as_a_parse_crash(self):
        """主图字段异常在改前也算解析异常：记失败、留原始页。"""
        owner = click_listing.PlaywrightListing(MagicMock(), self.shop, crawler_cfg(), self.human)
        card = owner.card(0)
        detail_page = MagicMock()
        detail_page.url = "https://detail.1688.com/offer/11.html"
        detail_page.content.return_value = (
            '<script>{"skuInfoMap":{"A":{"skuId":1,"canBookCount":1}}}</script>')

        with patch.object(click_listing, "click_card", return_value=(detail_page, MagicMock())), \
             patch.object(detail_visit, "ready_detail_page", return_value=False), \
             patch.object(detail_visit, "intervention_kind", return_value=None), \
             patch.object(detail_visit, "is_deny_url", return_value=False):
            visit = detail_visit.begin_detail_visit(card.acquire, crawler_cfg())
            with patch.object(detail, "extract_main_image",
                              side_effect=ValueError("图片字段异常")):
                observation = visit.observe(card.url)

        self.assertEqual(observation.kind, detail.FailureKind.PARSE)
        self.assertIn("图片字段异常", observation.failure)
        self.assertTrue(observation.raw_html, "原始页要留着供校准")


class ClickListingDependencyTests(unittest.TestCase):
    """点这条路径不依赖编排层（2026-09-19 审查候选 03）。

    `capture()` 曾经为了拿一个停止分类常量，在**函数体里**延迟 import `pipeline`——注释自己
    写着「避免形成 import 环」。那个常量只喂给 `reraise=` 那个形参，形参撤了，这句 import
    与它引出的环（`pipeline` → `browser_pw` → `click_listing` → `pipeline`）一起消失。

    **这条只能查源码**：「没有这条依赖」是对导入图的断言，运行时观察不到——环今天靠写法绕开了。
    查的是**所有写法**：`import a.b.pipeline`、`from . import pipeline`、
    `from bestseller_monitor.pipeline import X` 都算（前两种的 `module` 分别是整串与 `None`，
    只认 `from .pipeline import X` 那一种会假绿）。
    """

    def test_the_click_path_does_not_import_the_orchestrator(self):
        source = Path(click_listing.__file__).read_text(encoding="utf-8")
        imported = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    imported.add(node.module)
                elif node.level:
                    # `from . import X`：X 是同级 module，名字在 alias 上
                    imported.update(alias.name for alias in node.names)

        imported = {name.split(".")[-1] for name in imported}
        self.assertNotIn("pipeline", imported, "点这条路径不该认识编排层")


class DenyArchiveTests(ClickListingTestCase):
    """点击路径命中 deny 时留下原始页、事件回指它（ADR-0057 / issue 12 票 03）。

    点击路径过去把 `DeniedVisit.raw_html` 随 `_LateDenied` 一起丢掉（补采路径倒是有档）——
    这里钉住「同一条 deny 两条路径都有档」以及「事件能点到文件」。
    """

    def test_an_initial_deny_leaves_a_raw_page_and_the_event_points_at_it(self):
        cfg = crawler_cfg(deny_shop_limit=7)   # 别让店铺层在商品层阶梯走完前先弃店
        card = FakeCard("商品1", offer_id="11", denied=True)
        walk = self.walk(ScriptedListing([[card]]), cfg=cfg, deny_tracker=guard.DenyTracker(600))
        result = walk.capture(card, "商品1")

        self.assertIsNone(result, "第 3 次 deny 跳过当前商品")
        notes = self.notes("click_deny")
        self.assertTrue(notes, "命中了 deny 就该有 click_deny 事件")
        self.assertIn("&raw=", notes[0], "deny 事件回指证据文件")
        rel = notes[0].split("&raw=", 1)[1]
        path = cfg.raw_page_dir / rel
        self.assertTrue(path.exists(), rel)
        self.assertEqual(path.read_text(encoding="utf-8"), "<html>deny</html>")

    def test_a_late_deny_also_leaves_a_raw_page(self):
        class LateDenyCard(FakeCard):
            def acquire(self):
                opened = super().acquire()
                if opened is not None and not getattr(self, "_armed", False):
                    self._armed = True
                    page = opened.page
                    reads = 0

                    def content():
                        nonlocal reads
                        reads += 1
                        if reads == 1:
                            page.url = FakeCard.DENY_URL     # 读了一趟才变成 deny
                            return "<html>仍在渲染</html>"
                        return "<html>deny</html>"

                    page.content = content
                return opened

        cfg = crawler_cfg()
        card = LateDenyCard("商品1", offer_id="11")
        with patch.object(waiting.time, "sleep"):
            self.walk(ScriptedListing([[card]]), cfg).capture(card, "商品1")

        notes = self.notes("click_deny")
        self.assertTrue(notes, "晚到 deny 也该记 click_deny")
        self.assertIn("&raw=", notes[0])
        rel = notes[0].split("&raw=", 1)[1]
        self.assertEqual((cfg.raw_page_dir / rel).read_text(encoding="utf-8"), "<html>deny</html>")

    def test_the_listing_path_archives_under_the_shop_name(self):
        """榜单首屏没有商品身份，按店铺命名（`intervention_<safe_shop>.<vtype>.html`）。"""
        cfg = crawler_cfg()
        page = MagicMock()
        page.content.return_value = "<html>login</html>"
        owner = click_listing.PlaywrightListing(page, self.shop, cfg, self.human,
                                                round_id=self.round_id)

        rel = owner._archive_intervention(page, "login", "url:login")

        self.assertEqual(rel, f"round_{self.round_id}/intervention_A01.login.html")
        self.assertEqual((cfg.raw_page_dir / rel).read_text(encoding="utf-8"),
                         "<html>login</html>")

    def test_the_listing_archive_is_silent_without_a_round(self):
        """没有轮次身份就不落盘——采集照常，不留半个空目录。"""
        cfg = crawler_cfg()
        page = MagicMock()
        owner = click_listing.PlaywrightListing(page, self.shop, cfg, self.human)

        self.assertIsNone(owner._archive_intervention(page, "slider", None))
        self.assertFalse(cfg.raw_page_dir.exists())


class UnavailableCardTests(ClickListingTestCase):
    """详情页不可用（404/wrongpage）：按卡片失败继续，不停轮、不双计。"""

    WRONG = "https://page.1688.com/shtml/static/wrongpage.html"
    TARGET = "https://detail.1688.com/offer/404.html"

    def gone_card(self, title: str = "商品404", **kw):
        opts = dict(offer_id=None, target_url=self.TARGET, page_url=self.WRONG,
                    page_title="404-阿里巴巴", page_business=False,
                    page_html="<html><body>404</body></html>")
        opts.update(kw)
        return FakeCard(title, **opts)

    def test_a_404_card_is_a_failure_and_the_walk_continues(self):
        cfg = crawler_cfg()
        first = self.gone_card()
        page, offers, pages_read = self.crawl(
            [[first, FakeCard("商品2", offer_id="22")]], cfg=cfg)

        self.assertEqual([oid for _, oid, *_ in offers], ["404", "22"])
        self.assertEqual(first.closes, 1)
        rows = self.snapshots("失败")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["offer_id"], rows[0]["attempt"]), ("404", 1))
        note = rows[0]["detail_note"]
        for fragment in ("详情页不可用", "criterion=wrongpage-url",
                         f"url={self.WRONG}", "title=404-阿里巴巴", "原始页面："):
            self.assertIn(fragment, note)
        self.assertEqual(self.event_names(), [
            "list_page", "list_cards", "product_open", "popup_open", "click_404",
            "popup_close", "product_open", "popup_open", "detail_parse", "click_ok",
            "popup_close"])
        [click_note] = self.notes("click_404")
        self.assertIn("page=1&idx=0&offer_id=404&criterion=wrongpage-url&raw=", click_note)
        raw = click_note.split("&raw=", 1)[1]
        self.assertEqual((cfg.raw_page_dir / raw).read_text(encoding="utf-8"),
                         "<html><body>404</body></html>")
        pending = list(self.db.pending_offers(self.round_id, max_attempts=2))
        self.assertEqual([row["offer_id"] for row in pending], ["404"],
                         "详情阶段补采应接手一次重试")

    def test_a_404_card_is_not_double_counted_in_the_click_card_failures(self):
        self.crawl([[self.gone_card(), FakeCard("商品2", offer_id="22")]])

        tally = self.db.round_tally(self.round_id)
        self.assertEqual(tally.click_card_failures, 0)
        self.assertEqual(tally.total.discovered, 2)
        self.assertEqual(tally.total.handled, 1)
        self.assertEqual(tally.total.failed_offers, 1)

    def test_a_404_card_binds_its_opportunity_to_the_offer(self):
        """补采按 offer 再申请一次详情机会：复用卡片这一行，不占第二个名额。"""
        self.crawl([[self.gone_card(), FakeCard("商品2", offer_id="22")]])

        def ledger():
            return [tuple(row) for row in self.conn.execute(
                "SELECT identity, offer_id FROM detail_opportunities "
                "WHERE round_id=? AND shop_key=? ORDER BY identity",
                (self.round_id, "A01")).fetchall()]

        self.assertEqual(ledger(), [("card:p1:i0", "404"), ("card:p1:i1", "22")])
        dedupe.claim_slot(self.db, self.round_id, "A01", "404", 1000)
        self.assertEqual(ledger(), [("card:p1:i0", "404"), ("card:p1:i1", "22")])

    def test_a_404_without_a_target_url_is_a_click_failure(self):
        card = FakeCard("商品404", offer_id=None, page_url=self.WRONG,
                        page_title="404-阿里巴巴", page_business=False,
                        page_html="<html><body>404</body></html>")
        page, offers, _ = self.crawl([[card, FakeCard("商品2", offer_id="22")]])

        self.assertEqual([oid for _, oid, *_ in offers], ["22"])
        self.assertEqual(self.notes("click_url_notoffer"),
                         ["page=1&idx=0&why=wrongpage-url"])
        self.assertEqual(self.event_names(), [
            "list_page", "list_cards", "product_open", "click_url_notoffer",
            "popup_close", "product_open", "popup_open", "detail_parse", "click_ok",
            "popup_close"])
        self.assertEqual(self.db.click_card_failures(self.round_id), 1)
        self.assertEqual([row["offer_id"] for row in self.snapshots("失败")], [])
        self.assertEqual(card.closes, 1)

    def test_a_404_for_a_product_collected_today_is_a_same_day_skip(self):
        # 用不同的商品名避开「同名暂缓」；这里要测的是按商品编号的同日去重。
        self.collected_today("404", "旧商品名")
        card = self.gone_card()
        page, offers, _ = self.crawl([[card]])

        self.assertEqual([oid for _, oid, *_ in offers], ["404"])
        self.assertEqual(self.snapshots("失败"), [])
        self.assertEqual(self.notes("click_skipped"),
                         ["page=1&idx=0&offer_id=404"])
        self.assertEqual(self.db.detail_opportunities(self.round_id, "A01"), [])
        self.assertEqual(card.closes, 1)

    def test_a_duplicate_404_is_a_click_skip_not_a_second_failure(self):
        page, offers, _ = self.crawl(
            [[self.gone_card("商品404a"), self.gone_card("商品404b")]])

        self.assertEqual(len(self.snapshots("失败")), 1)
        self.assertEqual(len(self.notes("click_404")), 1)
        self.assertEqual(self.notes("click_skipped"),
                         ["page=1&idx=1&offer_id=404&dup=1"])

    def test_a_late_404_during_the_read_is_still_a_card_failure(self):
        states = [
            {"loaded": True, "business": True,
             "url": "https://detail.1688.com/offer/11.html",
             "title": "商品", "body": "正常商品详情", "html": "<html>detail</html>"},
            {"loaded": True, "business": False, "url": self.WRONG,
             "title": "404-阿里巴巴", "body": "页面不存在",
             "html": "<html><body>404</body></html>"},
        ]
        card = FakeCard("商品1", offer_id="11", page_states=states)
        page, offers, _ = self.crawl([[card]])

        self.assertEqual([oid for _, oid, *_ in offers], ["11"])
        rows = self.snapshots("失败")
        self.assertEqual((rows[0]["offer_id"], rows[0]["attempt"]), ("11", 1))
        self.assertIn("criterion=wrongpage-url", rows[0]["detail_note"])
        self.assertEqual(self.event_names(), [
            "list_page", "list_cards", "product_open", "popup_open", "click_404",
            "popup_close"])
        self.assertEqual(card.closes, 1)


if __name__ == "__main__":
    unittest.main()
