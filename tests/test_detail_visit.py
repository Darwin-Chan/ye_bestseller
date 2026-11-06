import dataclasses
import inspect
import threading
import unittest
from helpers import readable_mock_page
from unittest.mock import MagicMock, patch

from playwright.sync_api import Error as PlaywrightError

from bestseller_monitor import detail, detail_visit, guard, stop_request, waiting
from helpers import FakePage, GuardClock, crawler_cfg


DETAIL_HTML = ('<script>{"skuInfoMap":{"红色":{"skuId":"red","name":"红色",'
               '"price":10,"canBookCount":3}}}</script>')
PRODUCT_URL = "https://detail.1688.com/offer/11.html"


class ScriptedClock:
    """`waiting.time` 的替身：单调钟按剧本取值，`sleep` 不真等。

    同 seam 上另有两份替身：test_waiting 的 `FakeClock`（虚拟钟只在睡眠时前进）与
    helpers 的 `GuardClock`（读时即前进，`time`/`monotonic` 共用一份计数）。窗口重置要看的
    是「每个时刻钟走到哪」，前两份都表达不了，因此这里用剧本——每次读的值由用例写死，
    读超了剧本就报错（轮询的读表次数变了，用例该跟着改）。
    """

    def __init__(self, moments):
        self.moments = list(moments)
        self.reads: list[float] = []

    def monotonic(self) -> float:
        if not self.moments:
            raise AssertionError("钟的剧本走完了：轮询读表次数超出用例预期")
        self.reads.append(self.moments.pop(0))
        return self.reads[-1]

    def sleep(self, seconds: float) -> None:
        pass


class DetailVisitTests(unittest.TestCase):
    def setUp(self):
        self.cfg = crawler_cfg()

    def begin(self, page):
        return detail_visit.begin_detail_visit(
            lambda: detail_visit.OpenedDetail(page), self.cfg,
        )

    def test_verification_html_is_not_observed_before_the_page_becomes_readable(self):
        page = readable_mock_page()
        page.url = PRODUCT_URL
        page.content.side_effect = ["<html>登录墙</html>", DETAIL_HTML]

        with patch.object(detail_visit, "ready_detail_page", return_value=False), \
             patch.object(detail_visit, "intervention_kind", return_value=None), \
             patch.object(waiting.time, "sleep"):
            visit = self.begin(page)
            observation = visit.observe(PRODUCT_URL)

        self.assertIsInstance(visit, detail_visit.ReadyDetailVisit)
        self.assertTrue(observation.ok)
        self.assertEqual(observation.sku_count, 1)
        self.assertEqual(page.content.call_count, 2)

    def test_the_visit_capability_carries_only_the_page(self):
        """`OpenedDetail` 只交页面：判据的证据是页面上的地址、正文与可见验证容器（候选 02）。"""
        with self.assertRaises(TypeError):
            detail_visit.OpenedDetail(MagicMock(), punished=True)

    def test_a_popup_that_is_still_rendering_settles_within_the_readiness_window(self):
        """票 01：刚打开的弹窗头几轮判读读不到可靠文档——就绪窗口内等待重判，不算「无法验证」。"""
        page = FakePage(PRODUCT_URL, not_ready_reads=2)

        with patch.object(waiting.time, "sleep"):
            visit = self.begin(page)

        self.assertIsInstance(visit, detail_visit.ReadyDetailVisit)

    def test_a_popup_that_never_renders_still_pauses_when_the_window_is_exhausted(self):
        """票 01：持续不可判读照旧升级——整窗等满后才再判一次，原样抛出「页面尚未可靠加载」。

        钟按轮询步长走：窗口若被改小（如 10 秒缩成 1 秒），下面的 `clock.now` 断言即红，
        「整窗等满」不是不可否证的场面话。
        """
        page = FakePage(PRODUCT_URL, not_ready_reads=10 ** 9)
        clock = GuardClock(step=detail_visit.DETAIL_READY_POLL_SEC)

        with patch.object(waiting, "time", clock):
            with self.assertRaises(guard.PageEvidenceUnavailable):
                self.begin(page)

        self.assertGreaterEqual(clock.now, detail_visit.DETAIL_READY_TIMEOUT_SEC,
                                "整窗等满才升级为暂停")

    def test_a_deny_popup_is_decided_without_entering_the_readiness_wait(self):
        """票 01：deny 页即刻定论——第一判读先于就绪窗口，连等待原语都不进（零次读钟）。"""
        page = FakePage("https://s.1688.com/bsop-punish?x=1")
        clock = GuardClock(step=10.0)

        with patch.object(waiting, "time", clock):
            result = self.begin(page)

        self.assertIsInstance(result, detail_visit.DeniedVisit)
        self.assertEqual(clock.now, 0.0)

    def test_a_pending_stop_does_not_preempt_the_first_judgement(self):
        """票 01：第一判读先于就绪窗口——页面已就绪时，待处理的停止请求不抢在判读之前。

        窗口先行的写法会先跑等待原语的入口检查点、把 StopRequested 抛在判读之前
        （deny 记账与弹窗归属跟着被跳过）；第一判读先行时，就绪页根本不该碰检查点。
        """
        stop_request.install(lambda: (_ for _ in ()).throw(stop_request.StopRequested("停")))
        self.addCleanup(stop_request.uninstall)

        visit = self.begin(FakePage(PRODUCT_URL))

        self.assertIsInstance(visit, detail_visit.ReadyDetailVisit)

    def test_the_readiness_window_judges_with_the_visit_intent_intact(self):
        """票 01：窗口里的每次判读都把访问意图（target_url）原样转发。

        身份页重定向恢复靠它认回原目标；丢了这个转发，恢复后的页面会在身份等待里
        空等到响铃超时（`resolved` 拿对不上目标的页面一直判不「已解除」）。
        """
        page = FakePage(PRODUCT_URL)
        calls = []

        def guard_stub(page_, cfg, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise guard.PageEvidenceUnavailable("还没渲染出来")
            return False

        with patch.object(detail_visit, "ready_detail_page", side_effect=guard_stub), \
             patch.object(waiting.time, "sleep"):
            visit = detail_visit.begin_detail_visit(
                lambda: detail_visit.OpenedDetail(page, target_url=PRODUCT_URL), self.cfg)

        self.assertIsInstance(visit, detail_visit.ReadyDetailVisit)
        self.assertEqual([call.get("target_url") for call in calls],
                         [PRODUCT_URL, PRODUCT_URL])

    def test_acquisition_failure_becomes_a_read_failed_visit(self):
        error = PlaywrightError("导航失败")

        result = detail_visit.begin_detail_visit(
            lambda: (_ for _ in ()).throw(error), self.cfg,
        )

        self.assertIsInstance(result, detail_visit.ReadFailedVisit)
        self.assertIs(result.error, error)
        self.assertEqual(result.observation.kind, detail.FailureKind.READ)
        self.assertIn("导航失败", result.observation.failure)

    def test_all_registered_stop_outcomes_keep_identity_across_the_visit_stages(self):
        from bestseller_monitor import pipeline

        errors = [
            pipeline.StopRequested("停"),
            pipeline.RoundDenyExceeded("整轮"),
            pipeline.DayBoundaryReached(),
            pipeline.DetailBudgetExhausted(),
            pipeline.RoundPauseRequired("人工"),
            pipeline.ShopDenyExceeded("店铺"),
        ]
        for error in errors:
            with self.subTest(stage="acquire", error=type(error).__name__):
                with self.assertRaises(type(error)) as raised:
                    detail_visit.begin_detail_visit(
                        lambda error=error: (_ for _ in ()).throw(error),
                        self.cfg,
                    )
                self.assertIs(raised.exception, error)

            page = readable_mock_page()
            page.url = PRODUCT_URL
            with patch.object(detail_visit, "ready_detail_page",
                              side_effect=error):
                with self.subTest(stage="guard", error=type(error).__name__):
                    with self.assertRaises(type(error)) as raised:
                        detail_visit.begin_detail_visit(
                            lambda page=page: detail_visit.OpenedDetail(page),
                            self.cfg,
                        )
                    self.assertIs(raised.exception, error)

            page = readable_mock_page()
            page.url = PRODUCT_URL
            page.content.side_effect = error
            with patch.object(detail_visit, "ready_detail_page", return_value=False), \
                 patch.object(detail_visit, "intervention_kind", return_value=None), \
                 patch.object(detail_visit, "is_deny_url", return_value=False):
                visit = detail_visit.begin_detail_visit(
                    lambda page=page: detail_visit.OpenedDetail(page), self.cfg,
                )
                with self.subTest(stage="content", error=type(error).__name__):
                    with self.assertRaises(type(error)) as raised:
                        visit.observe(PRODUCT_URL)
                    self.assertIs(raised.exception, error)

    def test_the_visit_entry_admits_no_stop_exception_tuple(self):
        """`reraise` 那条线是惰性的，已整个撤掉（2026-09-19 审查候选 03）。

        它穿过的 7 句 `except <元组>: raise` 对任何输入都不改变结果：下面那句只捕
        `BROWSER_IO_ERRORS` 的四个类，而登记在 `_STOP_OUTCOMES` 里的六个停止异常一个都不是
        它的子类，本来就会原样上抛。删掉它顺带把 `click_listing` 为拿一个常量而写的延迟
        import（与它引出的那条 import 环）一并去掉。

        **这条非用签名不可**：多传一个位置实参会被静默绑到下一个参数上。加参数也要在这里
        露一面——`pacing` 是 2026-09-22 按 ADR-0038 加进来的；`round_id`/`offer_id` 是
        2026-10-13 按 ADR-0057 加进来的（命中拦截/介入时留一份原始页，身份由调用方闭包捕获）。
        """
        self.assertEqual(list(inspect.signature(detail_visit.begin_detail_visit).parameters),
                         ["acquire", "cfg", "emit", "deny_tracker", "shop_key", "pacing",
                          "round_id", "offer_id"])
        self.assertNotIn("_reraise",
                         {field.name for field in dataclasses.fields(detail_visit.ReadyDetailVisit)})
        with self.assertRaises(TypeError):
            detail_visit.begin_detail_visit(lambda: None, self.cfg, reraise=())

    def test_an_adapter_program_error_is_not_masqueraded_as_read_failure(self):
        with self.assertRaises(TypeError):
            detail_visit.begin_detail_visit(
                lambda: (_ for _ in ()).throw(TypeError("adapter bug")), self.cfg,
            )

    def test_guard_browser_io_becomes_a_read_failed_visit(self):
        error = PlaywrightError("guard 读取失败")
        page = readable_mock_page()
        page.url = PRODUCT_URL
        with patch.object(detail_visit, "ready_detail_page", side_effect=error):
            result = self.begin(page)

        self.assertIsInstance(result, detail_visit.ReadFailedVisit)
        self.assertIs(result.error, error)
        self.assertEqual(result.observation.kind, detail.FailureKind.READ)

    def test_guard_program_error_is_not_masqueraded_as_read_failure(self):
        page = readable_mock_page()
        page.url = PRODUCT_URL
        with patch.object(detail_visit, "ready_detail_page",
                          side_effect=TypeError("guard bug")):
            with self.assertRaises(TypeError):
                self.begin(page)

    def test_confirmed_deny_with_a_failed_raw_read_keeps_an_empty_raw_page(self):
        page = readable_mock_page()
        page.url = "https://s.1688.com/bsop-punish?x=1"
        page.content.side_effect = PlaywrightError("页面已关闭")

        with patch.object(detail_visit, "ready_detail_page", return_value=True):
            result = self.begin(page)

        self.assertIsInstance(result, detail_visit.DeniedVisit)
        self.assertEqual(result.raw_html, "")

    def test_late_deny_is_returned_after_guard_records_it(self):
        page = readable_mock_page()
        page.url = PRODUCT_URL
        page.content.return_value = "<html>deny</html>"
        guard_calls = []

        def guard(page_, cfg, **kwargs):
            guard_calls.append(kwargs)
            return len(guard_calls) == 2

        with patch.object(detail_visit, "ready_detail_page", side_effect=guard), \
             patch.object(detail_visit, "is_deny_url",
                          side_effect=[False, True]):
            visit = self.begin(page)
            result = visit.observe(PRODUCT_URL)

        self.assertIsInstance(result, detail_visit.DeniedVisit)
        self.assertEqual(result.raw_html, "<html>deny</html>")
        self.assertEqual(len(guard_calls), 2)

    def test_late_intervention_reenters_guard_and_reads_after_resolution(self):
        page = readable_mock_page()
        page.url = PRODUCT_URL
        page.content.side_effect = ["<html>仍在渲染</html>", DETAIL_HTML]
        guard_calls = []

        with patch.object(detail_visit, "ready_detail_page",
                          side_effect=lambda *args, **kwargs: guard_calls.append(kwargs) or False), \
             patch.object(detail_visit, "intervention_kind",
                          side_effect=[None, "滑块", None]), \
             patch.object(detail_visit, "is_deny_url", return_value=False), \
             patch.object(waiting.time, "sleep"):
            visit = self.begin(page)
            observation = visit.observe(PRODUCT_URL)

        self.assertTrue(observation.ok)
        self.assertEqual(len(guard_calls), 2, "初次 guard 后，晚到人工介入要再走一次 guard")
        self.assertEqual(page.content.call_count, 2)

    def test_late_intervention_resets_the_full_readiness_window(self):
        """介入解决后重开的是**完整**新窗：原窗烧掉一半照旧，完整的那个窗才等得到（A08）。

        钟按剧本走（每次读单调钟 = 一个时刻，`sleep` 不真等）：初次判读那次走的是打桩
        后的 `ready_detail_page`（直接交 False），不读钟；窗口一 t=0 开（到 10
        为止）、t=1.5 睡过一片，第二轮探针撞上「滑块」；介入在 t=5 被 guard 解决，
        原窗只剩一半——重开的新窗必须是**完整**的（到 15），t≥12.5 的那两轮才轮得到，
        第四次读取（t=12.9 之后）才拿到可读的正文。重置若只续剩余额度（新窗到 10），
        那次读取会走超时出口、拿到不可读的正文，本用例判红。
        """
        clock = ScriptedClock([0.0, 1.0, 1.5, 5.0, 12.0, 12.5, 12.8, 12.9])
        page = readable_mock_page()
        page.url = PRODUCT_URL
        read_moments = []

        def content():
            read_moments.append(clock.reads[-1])
            return DETAIL_HTML if len(read_moments) >= 4 else "<html>仍在渲染</html>"

        page.content.side_effect = content

        with patch.object(detail_visit, "ready_detail_page", return_value=False), \
             patch.object(detail_visit, "intervention_kind",
                          side_effect=[None, "滑块", None, None, None]), \
             patch.object(detail_visit, "is_deny_url", return_value=False), \
             patch.object(waiting, "time", clock):
            visit = self.begin(page)
            observation = visit.observe(PRODUCT_URL)

        self.assertTrue(observation.ok, "重置后的窗口内应继续等到商品页可读")
        self.assertEqual(page.content.call_count, 4)
        self.assertGreater(read_moments[-1], detail_visit.DETAIL_READY_TIMEOUT_SEC,
                           "成功那次读取在原窗口(10s)之外：只有完整新窗等得到它")

    def test_the_timeout_exit_observes_the_current_html(self):
        """窗口耗尽的出口照旧：读一次当前 html 交 `observe_html`（A08 后半）。

        页面始终不可读 → `until` 超时返回 `None` → 出口再读一次当前页面、按现状翻译。
        窗口打小到 0.05 秒（test_listing 的先例），配合 `sleep` 打桩，用例不真等。
        """
        page = readable_mock_page()
        page.url = PRODUCT_URL
        page.content.return_value = "<html>仍在渲染</html>"

        with patch.object(detail_visit, "DETAIL_READY_TIMEOUT_SEC", 0.05), \
             patch.object(detail_visit, "ready_detail_page", return_value=False), \
             patch.object(detail_visit, "intervention_kind", return_value=None), \
             patch.object(detail_visit, "is_deny_url", return_value=False), \
             patch.object(waiting.time, "sleep"):
            visit = self.begin(page)
            observation = visit.observe(PRODUCT_URL)

        self.assertEqual(observation.kind, detail.FailureKind.PARSE,
                         "出口把当前 html 交给 observe_html 翻译")
        self.assertEqual(observation.raw_html, "<html>仍在渲染</html>")
        self.assertGreaterEqual(page.content.call_count, 2, "探测过一轮之后，出口又读了一次")

    def test_a_stop_request_during_the_readiness_wait_passes_through(self):
        """等待期间收到停止请求：异常原样上抛，不落 read_failed（A09；先例 test_round_stop）。

        停止落在「已经探测过一轮、还在等」的时刻：入口那个检查点放行，睡前那次把
        StopRequested 抛出来。异常穿过 observe，而不是被翻译成一次读取失败——失败率
        不为「没真的读完的那次」记账（ADR-0009；spec §5 的那处行为变化）。
        """
        page = readable_mock_page()
        page.url = PRODUCT_URL
        page.content.return_value = "<html>仍在渲染</html>"     # 一直不可读 → 一直在等
        checks = []

        def hook():
            checks.append(1)
            if len(checks) > 1:      # 入口放行；停在等待中间的那次检查点
                raise stop_request.StopRequested("停")

        with patch.object(detail_visit, "ready_detail_page", return_value=False), \
             patch.object(detail_visit, "intervention_kind", return_value=None), \
             patch.object(detail_visit, "is_deny_url", return_value=False), \
             patch.object(waiting.time, "sleep"):
            visit = self.begin(page)
            stop_request.install(hook)
            self.addCleanup(stop_request.uninstall)
            with self.assertRaises(stop_request.StopRequested):
                visit.observe(PRODUCT_URL)

        self.assertEqual(len(checks), 2, "入口一次、睡前一次：停在等待中间")
        self.assertEqual(page.content.call_count, 1, "被认领之前已经探测过一轮")

    def test_observe_is_a_single_use_capability(self):
        page = readable_mock_page()
        page.url = PRODUCT_URL
        page.content.return_value = DETAIL_HTML

        with patch.object(detail_visit, "ready_detail_page", return_value=False), \
             patch.object(detail_visit, "intervention_kind", return_value=None), \
             patch.object(detail_visit, "is_deny_url", return_value=False):
            visit = self.begin(page)
            self.assertTrue(visit.observe(PRODUCT_URL).ok)
            with self.assertRaises(RuntimeError):
                visit.observe(PRODUCT_URL)

    def test_a_late_body_only_intervention_cannot_spin_the_readiness_loop(self):
        """晚到的正文级介入也要有界：等到时限就暂停，而不是无限空转（2026-09-19 候选 01）。

        改前 `resolved` 看不见正文：确认窗口当场返回 → `_guard()` 说页面可用 → 重置可读窗口
        → `continue` → 判据仍然为真 → **不返回**（真仓 HEAD 上实跑 40 秒，约 43 万圈/秒）。
        """
        page = FakePage(PRODUCT_URL, body="正常的商品详情内容", html=DETAIL_HTML)
        visit = self.begin(page)
        self.assertIsInstance(visit, detail_visit.ReadyDetailVisit)

        page.become_wall("请登录后查看商品详情")   # 弹窗打开之后才出现的登录墙
        clock = GuardClock(step=10.0)
        with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
             patch.object(guard.sound, "play_alarm"):
            with self.assertRaises(guard.InterventionTimeout):
                self.assert_returns_within(lambda: visit.observe(PRODUCT_URL), 3.0,
                                           release=page.solve)

    def assert_returns_within(self, call, seconds: float, *, release):
        """跑 `call`；`seconds` 内没返回就判定「这条分支没有出口」，并把那条线程放出来。

        这条分支的空转不带 `sleep`（每圈都去问一次页面），所以超时之后要靠 `release` 让页面
        进入已解决状态，那条线程下一圈才走得出去，不会在后面的用例里继续烧 CPU。
        """
        box: dict = {}

        def target():
            try:
                box["value"] = call()
            except BaseException as exc:   # noqa: BLE001 - 原样带回主线程
                box["error"] = exc

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        thread.join(seconds)
        if thread.is_alive():
            release()
            thread.join(5.0)
            self.fail(f"{seconds} 秒内没有返回：这条分支没有出口")
        if "error" in box:
            raise box["error"]
        return box.get("value")


class VisitArchiveTests(unittest.TestCase):
    """共享 seam 命中拦截 / deny 时留一份原始页（ADR-0057 / issue 12 票 03）。

    身份（轮次 + 商品编号）由调用方给；本 seam 只把闭包塞进 `ReadyDetailVisit` 与两个 deny
    出口。这里测「写没写、写在哪、写的是什么、身份缺了会不会崩」这几件外部可见的事。
    """
    DENY_URL = "https://s.1688.com/bsop-punish?x=1"

    def setUp(self):
        self.cfg = crawler_cfg()

    def begin(self, page, **kw):
        kw.setdefault("round_id", 7)
        kw.setdefault("offer_id", "11")
        return detail_visit.begin_detail_visit(
            lambda: detail_visit.OpenedDetail(page), self.cfg, **kw)

    def archived(self, relpath) -> str:
        return (self.cfg.raw_page_dir / relpath).read_text(encoding="utf-8")

    def test_an_initial_deny_leaves_the_raw_page(self):
        page = FakePage(self.DENY_URL, html="<html>deny</html>")
        visit = self.begin(page)
        self.assertIsInstance(visit, detail_visit.DeniedVisit)
        self.assertEqual(visit.evidence.path, "round_7/11.html")
        self.assertEqual(self.archived(visit.evidence.path), "<html>deny</html>")

    def test_the_offer_id_may_be_resolved_lazily(self):
        """点击路径点开之后才拿得到编号，所以身份用取值函数（不是按引用捕获的空值）。"""
        page = FakePage(self.DENY_URL, html="<html>deny</html>")
        visit = detail_visit.begin_detail_visit(
            lambda: detail_visit.OpenedDetail(page), self.cfg,
            round_id=7, offer_id=lambda: "1053796056")
        self.assertEqual(visit.evidence.path, "round_7/1053796056.html")

    def test_an_archive_is_exposed_as_a_minimal_reference(self):
        page = FakePage(self.DENY_URL, html="<html>deny</html>")
        visit = self.begin(page)

        self.assertIsInstance(visit.evidence, detail_visit.raw_pages.RawPageReference)
        self.assertEqual(str(visit.evidence), "round_7/11.html")
        self.assertEqual(visit.evidence.path, "round_7/11.html")

    def test_an_archive_write_failure_keeps_the_deny_fact(self):
        page = FakePage(self.DENY_URL, html="<html>deny</html>")
        with patch.object(detail_visit.raw_pages, "save_detail_page",
                          side_effect=OSError("磁盘不可写")):
            visit = self.begin(page)

        self.assertIsInstance(visit, detail_visit.DeniedVisit)
        self.assertIsNone(visit.evidence)
        self.assertEqual(visit.raw_html, "<html>deny</html>")

    def test_without_an_identity_no_archive_and_no_crash(self):
        page = FakePage(self.DENY_URL, html="<html>deny</html>")
        visit = detail_visit.begin_detail_visit(
            lambda: detail_visit.OpenedDetail(page), self.cfg)
        self.assertIsInstance(visit, detail_visit.DeniedVisit)
        self.assertIsNone(visit.evidence)
        self.assertFalse((self.cfg.raw_page_dir / "round_7").exists())

    def test_a_threshold_deny_is_archived_before_the_exception_flies(self):
        page = FakePage(self.DENY_URL, html="<html>deny</html>")
        tracker = guard.DenyTracker(self.cfg.deny_window_minutes * 60)
        tracker.record("A01")
        tracker.record("A01")           # 再记一次就到店阈值（3）
        with self.assertRaises(guard.ShopDenyExceeded) as raised:
            detail_visit.begin_detail_visit(
                lambda: detail_visit.OpenedDetail(page), self.cfg,
                deny_tracker=tracker, shop_key="A01", round_id=7, offer_id="11")

        self.assertEqual(raised.exception.evidence.path, "round_7/11.html")
        self.assertEqual(self.archived("round_7/11.html"), "<html>deny</html>")

    def test_a_late_intervention_keeps_its_archive_reference_on_the_visit(self):
        page = readable_mock_page()
        page.url = PRODUCT_URL
        page.content.return_value = DETAIL_HTML

        def ready(page_, cfg, **kwargs):
            if kwargs.get("on_intervention") is not None and len(ready.calls) > 0:
                kwargs["on_intervention"](page_, "login", "url:login")
            ready.calls.append(True)
            return False

        ready.calls = []
        with patch.object(detail_visit, "ready_detail_page", side_effect=ready), \
             patch.object(detail_visit, "intervention_kind", side_effect=["login", None]), \
             patch.object(detail_visit, "is_deny_url", return_value=False), \
             patch.object(waiting.time, "sleep"):
            visit = self.begin(page)
            result = visit.observe(PRODUCT_URL)

        self.assertTrue(result.ok)
        self.assertEqual(visit.evidence.path, "round_7/11.login.html")
        self.assertEqual(self.archived(visit.evidence.path), DETAIL_HTML)

    def test_a_deny_seen_while_reading_is_archived(self):
        page = readable_mock_page()
        page.url = PRODUCT_URL
        page.content.return_value = "<html>deny-late</html>"
        calls = []

        def ready(page_, cfg, **kwargs):
            calls.append(kwargs)
            return len(calls) == 2

        with patch.object(detail_visit, "ready_detail_page", side_effect=ready), \
             patch.object(detail_visit, "is_deny_url", side_effect=[False, True]):
            visit = self.begin(page)
            result = visit.observe(PRODUCT_URL)

        self.assertIsInstance(result, detail_visit.DeniedVisit)
        self.assertEqual(result.evidence.path, "round_7/11.html")
        self.assertEqual(self.archived("round_7/11.html"), "<html>deny-late</html>")


class UnknownPageArchiveTests(unittest.TestCase):
    """未知页最终失败点的 HTML 存证与 `page_unknown` 事件（unknown-page-archive）。"""

    TARGET = "https://detail.1688.com/offer/38602738317.html"
    WRONG = "https://page.1688.com/shtml/static/wrongpage.html"
    HOME = "https://www.1688.com/?spm=a260k.24848612.notfound&theme=index"

    def setUp(self):
        self.cfg = crawler_cfg()
        self.events = []

    def emit(self, event, **kw):
        self.events.append((event, kw))

    def unknown_events(self):
        return [kw for event, kw in self.events if event == "page_unknown"]

    def begin(self, page, **kw):
        kw.setdefault("round_id", 7)
        kw.setdefault("offer_id", "card-p2-i11")
        kw.setdefault("emit", self.emit)
        target = kw.pop("target_url", self.TARGET)
        return detail_visit.begin_detail_visit(
            lambda: detail_visit.OpenedDetail(page, target_url=target), self.cfg, **kw)

    def archived(self, name):
        return (self.cfg.raw_page_dir / "round_7" / name).read_text(encoding="utf-8")

    def page_files(self):
        directory = self.cfg.raw_page_dir / "round_7"
        return sorted(p.name for p in directory.glob("*")) if directory.exists() else []

    def test_the_first_unknown_snapshot_is_archived_when_the_final_state_differs(self):
        """快照取窗口内第一次 context-unknown，事件同时记最终判读（未知页线，非 404）。"""
        page = FakePage("about:blank", body="", html="<html><body>blank</body></html>",
                        states=[
                            {"loaded": False, "url": "about:blank", "title": "",
                             "ready_state": "loading", "body": ""},
                            {"loaded": True, "business": False, "url": self.TARGET,
                             "title": "某个商品页", "ready_state": "complete",
                             "body": "有正文", "html": "<html><body>unknown</body></html>"},
                            {"loaded": True, "business": False, "url": self.TARGET,
                             "title": "另一个标题", "ready_state": "complete",
                             "body": "还是正文", "html": "<html><body>unknown-final</body></html>"},
                        ])
        clock = GuardClock(step=detail_visit.DETAIL_READY_POLL_SEC)
        with patch.object(waiting, "time", clock):
            with self.assertRaises(guard.PageEvidenceUnavailable):
                self.begin(page)

        self.assertEqual(self.page_files(), ["38602738317.unknown.html"])
        self.assertEqual(self.archived("38602738317.unknown.html"),
                         "<html><body>unknown</body></html>")
        [event] = self.unknown_events()
        self.assertEqual(event["offer_id"], "38602738317")
        note = event["note"]
        for fragment in (
                "stage=settle", "snapshot=first-unknown", "reason=context-unknown",
                f"url={self.TARGET}", "title=某个商品页", "ready_state=complete",
                f"final_url={self.TARGET}", "final_title=另一个标题",
                "identity=38602738317", "card=card-p2-i11",
                "archive=round_7/38602738317.unknown.html"):
            self.assertIn(fragment, note)

    def test_a_transient_404_returns_an_unavailable_visit_with_the_404_html(self):
        """现场形状：窗口先空壳、再 404、随后跳首页；404 一出现就定论，存的是 404 那份。"""
        page = FakePage("about:blank", body="", html="<html><body>blank</body></html>",
                        states=[
                            {"loaded": False, "url": "about:blank", "title": "",
                             "ready_state": "loading", "body": ""},
                            {"loaded": True, "business": False, "url": self.WRONG,
                             "title": "404-阿里巴巴", "ready_state": "complete",
                             "body": "页面不存在", "html": "<html><body>404</body></html>"},
                            {"loaded": True, "business": False, "url": self.HOME,
                             "title": "阿里巴巴", "ready_state": "complete",
                             "body": "首页", "html": "<html><body>home</body></html>"},
                        ])
        clock = GuardClock(step=detail_visit.DETAIL_READY_POLL_SEC)
        with patch.object(waiting, "time", clock):
            visit = self.begin(page)

        self.assertIsInstance(visit, detail_visit.UnavailableVisit)
        self.assertEqual(visit.criterion, guard.DETAIL_UNAVAILABLE_WRONGPAGE)
        self.assertEqual(visit.offer_id, "38602738317")
        self.assertEqual(visit.target_url, self.TARGET)
        self.assertEqual(visit.html, "<html><body>404</body></html>")
        self.assertLessEqual(clock.now, detail_visit.DETAIL_READY_POLL_SEC,
                             "看见 404 立即定论，不空转 10 秒")
        self.assertEqual(self.page_files(), [])
        self.assertEqual(self.unknown_events(), [])

    def test_a_404_after_a_remembered_unknown_discards_the_unknown_snapshot(self):
        """窗口里先见过未知页、随后才 404：按不可用定论，不写 .unknown、不发 page_unknown。"""
        page = FakePage(self.TARGET, body="正文", html="<html><body>unknown</body></html>",
                        states=[
                            {"loaded": True, "business": False, "url": self.TARGET,
                             "title": "某个商品页", "ready_state": "complete",
                             "body": "正文", "html": "<html><body>unknown</body></html>"},
                            {"loaded": True, "business": False, "url": self.WRONG,
                             "title": "404-阿里巴巴", "ready_state": "complete",
                             "body": "页面不存在", "html": "<html><body>404</body></html>"},
                        ])
        clock = GuardClock(step=detail_visit.DETAIL_READY_POLL_SEC)
        with patch.object(waiting, "time", clock):
            visit = self.begin(page)

        self.assertIsInstance(visit, detail_visit.UnavailableVisit)
        self.assertEqual(visit.html, "<html><body>404</body></html>")
        self.assertEqual(self.page_files(), [])
        self.assertEqual(self.unknown_events(), [])

    def test_the_notfound_home_alone_is_the_late_form(self):
        page = FakePage(self.HOME, business=False, title="阿里1688首页", body="首页",
                        html="<html><body>home</body></html>")
        visit = self.begin(page)

        self.assertIsInstance(visit, detail_visit.UnavailableVisit)
        self.assertEqual(visit.criterion, guard.DETAIL_UNAVAILABLE_NOTFOUND_HOME)
        self.assertEqual(visit.html, "<html><body>home</body></html>")
        self.assertEqual(self.page_files(), [])
        self.assertEqual(self.unknown_events(), [])

    def test_a_shell_that_never_loads_archives_the_final_state(self):
        page = FakePage("about:blank", body="", html="<html><body></body></html>",
                        not_ready_reads=10 ** 9)
        clock = GuardClock(step=detail_visit.DETAIL_READY_POLL_SEC)
        with patch.object(waiting, "time", clock):
            with self.assertRaises(guard.PageEvidenceUnavailable):
                self.begin(page, offer_id="11")

        self.assertEqual(self.page_files(), ["11.unknown.html"])
        [event] = self.unknown_events()
        self.assertIn("snapshot=final", event["note"])
        self.assertIn("reason=not-loaded", event["note"])
        self.assertIn("html_len=", event["note"])

    def test_a_page_that_recovers_inside_the_window_leaves_nothing(self):
        page = FakePage(PRODUCT_URL, unknown_reads=2, html="<html>detail</html>")
        clock = GuardClock(step=detail_visit.DETAIL_READY_POLL_SEC)
        with patch.object(waiting, "time", clock):
            visit = self.begin(page)

        self.assertIsInstance(visit, detail_visit.ReadyDetailVisit)
        self.assertEqual(self.page_files(), [])
        self.assertEqual(self.unknown_events(), [])

    def test_a_late_unknown_while_reading_is_archived(self):
        page = FakePage(PRODUCT_URL, business=True, html="<html>detail</html>")
        visit = self.begin(page, offer_id="11")
        self.assertIsInstance(visit, detail_visit.ReadyDetailVisit)

        page.business = False
        page.url = PRODUCT_URL
        page.title = "某个商品页"
        page.body = "正文"
        page.html = "<html><body>unknown</body></html>"
        with self.assertRaises(guard.PageEvidenceUnavailable):
            visit.observe(PRODUCT_URL)

        self.assertEqual(self.page_files(), ["11.unknown.html"])
        [event] = self.unknown_events()
        self.assertIn("stage=observe", event["note"])
        self.assertIn("snapshot=final", event["note"])
        self.assertIn(f"url={PRODUCT_URL}", event["note"])
        self.assertEqual(self.archived("11.unknown.html"), "<html><body>unknown</body></html>")

    def test_a_late_404_becomes_an_unavailable_observation(self):
        """可读等待里页面变成 404：交回不可用观测，不写 .unknown、不发 page_unknown。"""
        page = FakePage(PRODUCT_URL, business=True, html="<html>detail</html>")
        visit = self.begin(page, offer_id="11")
        self.assertIsInstance(visit, detail_visit.ReadyDetailVisit)

        page.business = False
        page.url = self.WRONG
        page.title = "404-阿里巴巴"
        page.body = "页面不存在"
        page.html = "<html><body>404</body></html>"
        observation = visit.observe(PRODUCT_URL)

        self.assertEqual(observation.kind, detail.FailureKind.UNAVAILABLE)
        self.assertEqual(observation.criterion, guard.DETAIL_UNAVAILABLE_WRONGPAGE)
        self.assertEqual(observation.raw_html, "<html><body>404</body></html>")
        self.assertIn("详情页不可用", observation.failure)
        self.assertEqual(self.page_files(), [])
        self.assertEqual(self.unknown_events(), [])

    def test_deny_and_intervention_do_not_add_an_unknown_archive(self):
        deny = FakePage("https://s.1688.com/bsop-punish?x=1", html="<html>deny</html>")
        visit = self.begin(deny, offer_id="11")
        self.assertIsInstance(visit, detail_visit.DeniedVisit)
        self.assertEqual(self.page_files(), ["11.html"])
        self.assertEqual(self.unknown_events(), [])

        slider = FakePage(PRODUCT_URL, body="请按住滑块")

        def ready(page_, cfg, **kwargs):
            kwargs["on_intervention"](page_, "slider", "slider-body:请按住滑块")
            return False

        with patch.object(detail_visit, "ready_detail_page", side_effect=ready):
            visit = self.begin(slider, offer_id="11")
        self.assertIsInstance(visit, detail_visit.ReadyDetailVisit)
        self.assertEqual(self.page_files(), ["11.html", "11.slider.html"])
        self.assertEqual(self.unknown_events(), [])

    def test_a_business_page_leaves_nothing(self):
        page = FakePage(PRODUCT_URL)
        visit = self.begin(page)

        self.assertIsInstance(visit, detail_visit.ReadyDetailVisit)
        self.assertEqual(self.page_files(), [])
        self.assertEqual(self.unknown_events(), [])

    def test_a_write_failure_still_raises_and_records_the_event(self):
        page = FakePage(PRODUCT_URL, business=False, html="<html>unknown</html>")
        clock = GuardClock(step=detail_visit.DETAIL_READY_POLL_SEC)
        with patch.object(detail_visit.raw_pages, "save_unknown_page",
                          side_effect=OSError("磁盘不可写")), \
             patch.object(waiting, "time", clock):
            with self.assertRaises(guard.PageEvidenceUnavailable):
                self.begin(page)

        self.assertEqual(self.page_files(), [])
        [event] = self.unknown_events()
        self.assertIn("archive_unreadable=1", event["note"])
        self.assertIn("html_len=", event["note"])

    def test_an_unreadable_html_does_not_change_the_stop(self):
        class BrokenHtml(FakePage):
            def locator(self, selector):
                if selector == "html":
                    raise OSError("html unreadable")
                return super().locator(selector)

        page = BrokenHtml(PRODUCT_URL, business=False)
        clock = GuardClock(step=detail_visit.DETAIL_READY_POLL_SEC)
        with patch.object(waiting, "time", clock):
            with self.assertRaises(guard.PageEvidenceUnavailable):
                self.begin(page)

        self.assertEqual(self.page_files(), [])
        [event] = self.unknown_events()
        self.assertIn("html_unreadable=1", event["note"])
        self.assertIn("archive_unreadable=1", event["note"])
        self.assertIn("reason=context-unknown", event["note"])

    def test_a_closed_page_keeps_the_stop_and_records_unreadable(self):
        class ClosedPage:
            url = PRODUCT_URL

            def evaluate(self, expression):
                raise OSError("page closed")

            def locator(self, selector):
                raise OSError("page closed")

        page = ClosedPage()
        clock = GuardClock(step=detail_visit.DETAIL_READY_POLL_SEC)
        with patch.object(waiting, "time", clock):
            with self.assertRaises(guard.PageEvidenceUnavailable):
                self.begin(page)

        self.assertEqual(self.page_files(), [])
        [event] = self.unknown_events()
        self.assertIn("reason=unreadable", event["note"])
        self.assertIn("title_unreadable=1", event["note"])
        self.assertIn("ready_state_unreadable=1", event["note"])
        self.assertIn("html_unreadable=1", event["note"])
        self.assertIn("archive_unreadable=1", event["note"])


if __name__ == "__main__":
    unittest.main()
