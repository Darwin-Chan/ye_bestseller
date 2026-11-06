import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from bestseller_monitor import guard, stop_request, waiting
from bestseller_monitor.guard import (
    DenyTracker,
    InterventionTimeout,
    RoundDenyExceeded,
    ShopDenyExceeded,
    is_deny_url,
    is_login_url,
    is_punish_url,
    ready_detail_page,
    vtype,
)
from helpers import FakePage, GuardClock, crawler_cfg


class GuardTests(unittest.TestCase):
    def test_punish_url_excludes_tmd_decoration(self):
        # 站点会在正常详情 URL 后追加 _____tmd_____/punish?x5secdata=... 上报装饰，不算真验证
        self.assertFalse(
            is_punish_url("https://detail.1688.com/offer/1.html/_____tmd_____/punish?x5secdata=xxx")
        )
        self.assertTrue(is_punish_url("https://x/punish?x5secdata=1"))
        self.assertTrue(is_punish_url("https://x/punishTextFetch"))
        self.assertTrue(is_punish_url("https://x/punish/1"))
        self.assertFalse(is_punish_url("https://detail.1688.com/offer/1.html"))

    def test_deny_and_login(self):
        self.assertTrue(is_deny_url("https://x/bsop-punish-test-webapp/deny_pc.html"))
        self.assertTrue(is_deny_url("https://x/deny_pc"))
        self.assertFalse(is_deny_url("https://x/punish"))   # punish 不算 deny
        self.assertTrue(is_login_url("https://login.1688.com/"))
        self.assertTrue(is_login_url("https://login.taobao.com/"))
        self.assertFalse(is_login_url("https://shop.1688.com/"))

    def test_vtype(self):
        self.assertEqual(vtype("登录墙"), "login")
        self.assertEqual(vtype("滑块"), "slider")
        self.assertEqual(vtype(None), "none")


class ReadyDetailPageTests(unittest.TestCase):
    """详情页打开之后怎么安顿：deny 记账优先、滑块等人次之（候选 04，两条路共用一份）。"""

    CFG = crawler_cfg()
    DENY = "https://s.1688.com/bsop-punish?x=1"

    @staticmethod
    def page(url: str):
        return SimpleNamespace(url=url)

    def test_a_deny_page_is_recorded_and_reported(self):
        tracker = DenyTracker(600)

        denied = ready_detail_page(self.page(self.DENY), self.CFG, deny_tracker=tracker,
                                   shop_key="A01")

        self.assertTrue(denied, "落在 deny 页上")
        self.assertEqual((tracker.shop_count("A01"), tracker.round_count()), (1, 1))

    def test_a_deny_page_is_not_treated_as_a_slider(self):
        """先认 deny：deny 是自动限流，不该走人工介入（改前会去响铃等人，候选 04）。"""
        with patch.object(guard, "wait_for_resolution") as wait:
            ready_detail_page(self.page(self.DENY), self.CFG, deny_tracker=DenyTracker(600),
                              shop_key="A01")

        wait.assert_not_called()

    def test_the_shop_limit_raises_after_recording(self):
        tracker = DenyTracker(600)
        cfg = crawler_cfg(deny_shop_limit=2)

        ready_detail_page(self.page(self.DENY), cfg, deny_tracker=tracker, shop_key="A01")
        with self.assertRaises(ShopDenyExceeded):
            ready_detail_page(self.page(self.DENY), cfg, deny_tracker=tracker, shop_key="A01")

        self.assertEqual(tracker.shop_count("A01"), 2, "越界的这一次也记进账目")

    def test_the_round_limit_raises_before_the_shop_limit(self):
        tracker = DenyTracker(600)
        cfg = crawler_cfg(deny_shop_limit=3, deny_round_limit=2)

        ready_detail_page(self.page(self.DENY), cfg, deny_tracker=tracker, shop_key="A01")
        with self.assertRaises(RoundDenyExceeded):
            ready_detail_page(self.page(self.DENY), cfg, deny_tracker=tracker, shop_key="A02")
        self.assertEqual(tracker.shop_count("A02"), 1, "另一家店的计数远没到店铺阈值")

    def test_a_slider_page_waits_for_the_human(self):
        slider = guard.Intervention("滑块", "slider-body:请按住滑块")
        with patch.object(guard, "intervention_detail", return_value=slider), \
             patch.object(guard, "wait_for_resolution") as wait:
            denied = ready_detail_page(self.page("https://detail.1688.com/offer/11.html"),
                                       self.CFG, emit=MagicMock(), shop_key="A01")

        self.assertFalse(denied, "滑块页不是 deny，等完人照样往下走")
        self.assertEqual(wait.call_args.args[0].url,
                         "https://detail.1688.com/offer/11.html")
        self.assertEqual(wait.call_args.kwargs["verification_type"], "slider")

    def test_an_intervention_timeout_passes_through(self):
        slider = guard.Intervention("滑块", "slider-body:请按住滑块")
        with patch.object(guard, "intervention_detail", return_value=slider), \
             patch.object(guard, "wait_for_resolution",
                          side_effect=InterventionTimeout("超时")):
            with self.assertRaises(InterventionTimeout):
                ready_detail_page(self.page("https://detail.1688.com/offer/11.html"),
                                  self.CFG)

    def test_without_a_tracker_a_deny_page_is_still_denied(self):
        """点击路径没配账目时（用例、诊断工具）：deny 照样认得出来，由调用方退避。"""
        self.assertTrue(ready_detail_page(self.page(self.DENY), self.CFG))


class InterventionEvidenceTests(unittest.TestCase):
    """验证判据的输入面只有页面本身：响应流信号已从五个 interface 上撤掉（候选 02）。

    信号原本被当成形参从 `click_listing` 一路转到 `intervention_kind`，而判据读它的那一行
    与早退行是同一条谓词，对任何输入都到不了。撤掉它买到的是行为不变。
    """

    CFG = crawler_cfg()
    # 正文与验证容器都读不到（没有 locator）——只剩地址一条证据
    PAGE = SimpleNamespace(url="https://detail.1688.com/offer/11.html")

    def test_a_normal_address_alone_is_unavailable_not_solved(self):
        """A normal URL is not proof that failed DOM reads are usable."""
        with self.assertRaises(guard.PageEvidenceUnavailable):
            guard.intervention_kind(self.PAGE)
        self.assertFalse(guard.resolved(self.PAGE))

    def test_the_judgment_admits_only_the_page(self):
        with self.assertRaises(TypeError):
            guard.intervention_kind(self.PAGE, True)

    def test_the_settling_entry_does_not_take_a_punish_signal(self):
        with self.assertRaises(TypeError):
            ready_detail_page(self.PAGE, self.CFG, punished=True)


class InterventionResolutionTests(unittest.TestCase):
    """「要不要介入」与「解除没有」是同一份证据的两种读法（2026-09-19 审查候选 01）。

    改前 `resolved` 只读地址与可见验证容器，看不见正文。于是「只由正文命中」的那一幕里，
    同一次判定同时说「要人介入」与「已经解决」：详情读取循环因此没有出口（真仓 HEAD 上实跑
    40 秒不返回、约 43 万圈/秒空转），确认窗口当场把一条落在 DOM 上的信号判成误报。
    """

    CFG = crawler_cfg()
    PRODUCT = "https://detail.1688.com/offer/11.html"
    LOGIN_WALL = "请登录后查看商品详情"

    def test_a_page_that_needs_intervention_is_never_reported_as_resolved(self):
        """判据说要介入的时候，不能说同一页已经解除。

        改前红在两条正文命中的形状——而正文正是这两个标记表唯一真正命中过的证据：
        生产存档里命中的 7 个 offer 全是「地址正常、正文是登录墙」。

        这条改完之后不可能再失败，它是给「有人把 `resolved` 又写回成一份独立判据」准备的
        回归护栏；行为证明在下面三条。
        """
        shapes = {
            "地址是登录页": FakePage("https://login.1688.com/"),
            "正文是登录墙": FakePage(self.PRODUCT, body=self.LOGIN_WALL),
            "地址是 punish 页": FakePage("https://x/punish?x5secdata=1"),
            "正文是滑块": FakePage(self.PRODUCT, body="请完成验证后继续访问"),
            "验证容器可见": FakePage(self.PRODUCT, captcha=True),
        }

        for name, page in shapes.items():
            with self.subTest(页面=name):
                self.assertIsNotNone(guard.intervention_kind(page))
                self.assertFalse(guard.resolved(page))

    def test_a_readable_business_page_without_intervention_is_resolved(self):
        page = FakePage(self.PRODUCT, body="这是一个正常的商品详情页")

        self.assertIsNone(guard.intervention_kind(page))
        self.assertTrue(guard.resolved(page))

    def test_the_judgment_is_a_pure_function_of_the_evidence(self):
        """判定只吃三样证据、不碰页面对象——这是「读一次、判一次」的兑现处。

        判据能脱离页面被直接检验，才说得上「两种读法出自同一份证据」。下面三行里第三行
        还把一条**当前行为**钉住了：淘宝那种「亲，访问被拒绝」拦截页（正文里挂着导航的
        「亲，请登录」与「点我反馈」）今天判成「登录墙」，于是会响铃等人。容器那一支里那句
        「点我反馈」的豁免管不着它 —— 豁免要真管用，得是一条在判定开头就早退的规则，
        而那需要真登录墙样本做对照（见 ADR-0030 挂账）。改这条规则时，这里会红。
        """
        from bestseller_monitor.guard import _PageEvidence, _intervention_of

        product = "https://detail.1688.com/offer/11.html"
        # 那一页的真实正文取自 round_10/693147504013.html 的渲染文本
        block_page = ("淘宝网 - 淘！我喜欢 亲，请登录 免费注册 消息 手机逛淘宝 淘宝网首页 "
                      "我的淘宝 已买到的宝贝 我的足迹 购物车 0 收藏夹 亲，访问被拒绝 "
                      "可能因为：请检查是否使用了代理软件或 VPN 哦~ 了解更多原因 寻找答案 "
                      "点我反馈 阿里巴巴集团|淘宝网|天猫|目标网站")

        self.assertIsNone(_intervention_of(_PageEvidence(product, "正常的商品详情页", False)))
        self.assertEqual(_intervention_of(_PageEvidence(product, "请登录后查看商品详情", False)),
                         "登录墙")
        self.assertEqual(_intervention_of(_PageEvidence(product, block_page, False)),
                         "登录墙")

    def test_the_drag_captcha_page_copy_is_recognized_as_a_slider(self):
        """round_35 现场的「验证码拦截」页：正文只有拖动式滑块文案，必须判「滑块」。

        2026-09-22 18:27 生产实况：页面顶着正常详情 URL，正文是这两句拖动指引加一条
        「点我反馈」页脚。改前原表无一命中，容器那一支又被「点我反馈」豁免否决，判据给
        None——不等待、不响铃，页面被当成读不出 SKU 的详情页静默记失败。真实正文取自
        round_35/1053682048.html 的渲染文本；两句再各自单独钉一遍——抓取时机不同，页面上
        只渲染出其中一句是常态（存档 53 份里「拖动下方滑块」53/53、「请按住滑块」22/53），
        谁都不是冗余。captcha=True 那一遍还钉住「正文支先于容器支」的次序（ADR-0036）。
        """
        from bestseller_monitor.guard import _PageEvidence, _intervention_of

        product = "https://detail.1688.com/offer/11.html"
        page_body = ("亲，请拖动下方滑块完成验证\n通过验证以确保正常访问\n"
                     "请按住滑块，拖动到最右边\n点我反馈 >\n"
                     "© 1999-2026 Alibaba.com. All rights reserved.")

        for captcha in (False, True):
            with self.subTest(captcha_visible=captcha):
                self.assertEqual(
                    _intervention_of(_PageEvidence(product, page_body, captcha)),
                    "滑块",
                )
        for phrase in ("拖动下方滑块", "请按住滑块"):
            with self.subTest(只渲染出=phrase):
                self.assertEqual(
                    _intervention_of(_PageEvidence(product, phrase, False)),
                    "滑块",
                )

    def test_the_feedback_marker_vetoes_only_a_copy_less_container(self):
        """「点我反馈」豁免的两头（ADR-0036 挂账）：容器可见、正文带反馈记号又无表内文案
        → 仍判无介入；同一容器少掉这条记号就判「滑块」。两头都钉住，免得将来只改一半。
        """
        from bestseller_monitor.guard import _PageEvidence, _intervention_of

        product = "https://detail.1688.com/offer/11.html"

        self.assertIsNone(_intervention_of(_PageEvidence(product, "点我反馈 >", True)))
        self.assertEqual(_intervention_of(_PageEvidence(product, "", True)), "滑块")

    def test_timeout_reason_identifies_the_intervention(self):
        for kind, label, body in (("slider", "滑块", "请按住滑块"),
                                  ("login", "登录墙", self.LOGIN_WALL)):
            with self.subTest(kind=kind):
                page = FakePage(self.PRODUCT, body=body)
                clock = GuardClock(step=1.0)
                with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
                        patch.object(guard.sound, "play_alarm"), \
                        self.assertRaisesRegex(InterventionTimeout, f"人工介入（{label}）等待超时"):
                    guard.wait_for_resolution(page, 1, verification_type=kind, confirm_sec=2.0)

    def test_a_body_only_signal_survives_the_confirmation_window(self):
        """落在 DOM 上的信号不该被确认窗口当成「没有落点的瞬时报错」丢掉。

        改前红：窗口第一句 `if resolved(page)` 恒真，于是从不刷新、从不发
        `verification_appear`、从不响铃——登录墙就这么被静默跳过。
        """
        page = FakePage(self.PRODUCT, body=self.LOGIN_WALL)   # 刷新也救不回来
        emit = MagicMock()

        clock = GuardClock(step=1.0)
        with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
             patch.object(guard.sound, "play_alarm") as alarm, \
             self.assertRaises(InterventionTimeout):
            guard.wait_for_resolution(page, 1, emit=emit,
                                      verification_type="login", confirm_sec=2.0)

        self.assertEqual(page.reloads, 1, "过了确认窗口要先试一次刷新")
        self.assertEqual(emit.call_args.args[0], "verification_appear")
        self.assertEqual(emit.call_args.kwargs["verification_type"], "login")
        alarm.assert_called()

    def test_a_signal_that_a_reload_clears_is_still_a_false_alarm(self):
        """确认窗口的老职责不变：刷新后恢复的仍旧忽略，不发事件、不响铃。"""
        page = FakePage(self.PRODUCT, body=self.LOGIN_WALL, body_after_reload="")
        emit = MagicMock()

        clock = GuardClock(step=1.0)
        with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
             patch.object(guard.sound, "play_alarm") as alarm:
            guard.wait_for_resolution(page, 0, emit=emit, confirm_sec=2.0)

        self.assertEqual(page.reloads, 1)
        emit.assert_not_called()
        alarm.assert_not_called()

    def test_a_signal_that_vanishes_inside_the_confirmation_window_is_ignored(self):
        """窗口里自己消失的信号判误报早退：不刷新、不响铃、不发事件。

        这段早退此前没有用例钉着——同款变异（窗口不探测）在票 05 的既有用例面（票面演示
        路径 57 项）上全绿（M2 盲区）。判据按脚本走「第一探还在、第二探已解除」：窗口
        就此结束，不走刷新——变异即死在 `page.reloads == 0` 这条上（断言串到此为止；
        即使继续判下去，`emit` 未调也会红）。
        """
        page = FakePage(self.PRODUCT, body=self.LOGIN_WALL)
        emit = MagicMock()

        with patch.object(guard, "resolved", side_effect=[False, True]) as resolved, \
             patch.object(guard.sound, "play_alarm") as alarm:
            guard.wait_for_resolution(page, 1, emit=emit, confirm_sec=2.0)

        self.assertEqual(resolved.call_count, 2, "窗口轮询判据：第一探未解除、第二探已解除")
        self.assertEqual(page.reloads, 0, "窗口内已解除，连刷新都不该试")
        emit.assert_not_called()
        alarm.assert_not_called()

    def test_the_ring_loop_is_asked_to_stop_every_round(self):
        """响铃循环每轮问一次「该不该停」，抛出即原样穿出（A11）。

        这段检查此前没有任何用例钉着。确认窗口取 0（零窗口既不探测也不问取消），数到的
        三次就都是响铃循环自己的检查点：入口放行 → 第一轮探测、响铃、睡下 → 第二轮睡前
        抛出。停在等待中间，而不是等满上限走成 InterventionTimeout。
        """
        page = FakePage(self.PRODUCT, body=self.LOGIN_WALL)   # 刷新也救不回来
        clock = GuardClock(step=1.0)
        checks = []

        def hook():
            checks.append(1)
            if len(checks) > 2:      # 入口与第一轮睡前放行；停在第二轮睡前那次
                raise stop_request.StopRequested("停")

        with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
             patch.object(guard.sound, "play_alarm") as alarm:
            stop_request.install(hook)
            self.addCleanup(stop_request.uninstall)
            with self.assertRaises(stop_request.StopRequested):
                guard.wait_for_resolution(page, 1, confirm_sec=0)

        self.assertEqual(len(checks), 3, "入口一次、每轮睡前一次：停在第二轮")
        self.assertEqual(alarm.call_count, 1, "抛出之前已经完整响过一轮")
        self.assertEqual(page.reloads, 1, "确认窗口之后照旧刷新一次才进响铃循环")

    def test_the_ring_loop_reports_the_resolution_before_returning(self):
        """解决路径：停止响铃，先发 `verification_solved` 再返回（A10 的事件面）。

        这一段今天零断言，而本票正好把它挪到了 `until` 之后。铃响过一轮之后「人工解决」：
        页面在下一轮探针变可读，事件带上 resolution_seconds，函数正常返回——不是等满上限
        走成 InterventionTimeout（那条由上面「正文信号活过确认窗口」的用例钉着）。
        """
        page = FakePage(self.PRODUCT, body=self.LOGIN_WALL)   # 刷新也救不回来
        emit = MagicMock()
        clock = GuardClock(step=1.0)

        def solve_after_ringing(count=1):
            """铃响过一轮，人工把页面解决了——下一轮探针就该看到已解除。"""
            page.solve()

        with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
             patch.object(guard.sound, "play_alarm", side_effect=solve_after_ringing) as alarm:
            guard.wait_for_resolution(page, 1, emit=emit, verification_type="login",
                                      confirm_sec=0)

        self.assertEqual(alarm.call_count, 1, "响过一轮之后页面才被解决")
        self.assertEqual([call.args[0] for call in emit.call_args_list],
                         ["verification_appear", "verification_solved"],
                         "先报出现、再报解决")
        solved = emit.call_args_list[-1].kwargs
        self.assertEqual(solved["verification_type"], "login")
        self.assertRegex(solved["note"], r"^resolution_seconds=\d+\.\d;url=",
                         "既有字段仍打头，页面地址追加在后（issue 12 票 01）")

    def test_the_settling_entry_only_reports_a_page_once_the_signal_is_gone(self):
        """`ready_detail_page` 说「页面可用」之后，判据不能再认得这个页面上的信号。

        这是 `detail_visit` 那个读取循环唯一的推进条件：`_guard()` 返回假值之后它就重置
        可读窗口再 `continue`，下一圈必须走到读页面那一步。改前不成立——正文命中的介入被
        确认窗口判成误报，函数返回「可用」，而判据原地仍为真，循环于是永远转下去。
        """
        page = FakePage(self.PRODUCT, body=self.LOGIN_WALL, body_after_reload="")
        cfg = crawler_cfg(intervention_confirmation_sec=2.0)

        clock = GuardClock(step=1.0)
        with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
             patch.object(guard.sound, "play_alarm"):
            denied = ready_detail_page(page, cfg)

        self.assertFalse(denied, "登录墙不是 deny")
        self.assertIsNone(guard.intervention_kind(page),
                          "判据说页面可用了，就不该再认得这个页面")


class _AddressUnreadable:
    """地址一读就炸的页面替身：只换 `url` 这一样，别处原样转发给内层页面。"""

    def __init__(self, inner):
        self._inner = inner

    @property
    def url(self):
        raise RuntimeError("浏览器没了")

    def __getattr__(self, name):
        return getattr(self._inner, name)


class InterventionCriterionTests(unittest.TestCase):
    """等待窗口要留下「在等哪一页、命中了哪条判据、等了多久」（issue 12 票 01/02）。

    m2 现场那 2 分 20 秒事后只剩一句 `type=slider;wait_minutes=1`：既不知道等的是哪个地址，
    也分不出三条判据（地址 / 正文哪个词 / 可见容器）里是哪一条命中的，操作者说的「7 次以上」
    在程序侧因此根本不存在。同一段等待还会先做一次不写日志的页面刷新。
    """

    CFG = crawler_cfg()
    PRODUCT = "https://detail.1688.com/offer/11.html"
    SLIDER_BODY = "请按住滑块，拖动到最右边"

    def test_each_criterion_names_itself(self):
        """判据只有一份：类型与来源从同一次判读里一起交出来（票 01）。"""
        from bestseller_monitor.guard import _PageEvidence as Evidence, _intervention_detail

        cases = [
            (Evidence("https://x/punish?x5secdata=1", "", False), "滑块", "url:punish"),
            (Evidence("https://login.1688.com/", "", False), "登录墙", "url:login"),
            (Evidence(self.PRODUCT, self.SLIDER_BODY, False), "滑块", "slider-body:请按住滑块"),
            (Evidence(self.PRODUCT, "", True), "滑块", "captcha-container"),
        ]
        for evidence, kind, criterion in cases:
            with self.subTest(criterion=criterion):
                found = _intervention_detail(evidence)
                self.assertEqual((found.kind, found.criterion), (kind, criterion))

    def test_a_page_without_intervention_has_no_criterion(self):
        from bestseller_monitor.guard import _PageEvidence as Evidence, _intervention_detail

        self.assertIsNone(_intervention_detail(Evidence(self.PRODUCT, "正常的商品详情页", False)))

    def test_the_kind_reading_is_unchanged(self):
        """既有读法不动：`_intervention_of` 还是只交类型（`resolved` 与既有用例都靠它）。"""
        from bestseller_monitor.guard import _PageEvidence as Evidence

        self.assertEqual(guard._intervention_of(Evidence(self.PRODUCT, self.SLIDER_BODY, False)),
                         "滑块")
        self.assertEqual(guard._intervention_of(Evidence(self.PRODUCT, "", True)), "滑块")
        self.assertIsNone(guard._intervention_of(Evidence(self.PRODUCT, "正常的商品详情页", False)))

    def test_the_detail_reads_the_page_once(self):
        """一次判读一份证据：新入口不许为了拿来源多读一遍页面。"""
        page = FakePage(self.PRODUCT, body=self.SLIDER_BODY)
        with patch.object(guard, "_page_evidence", wraps=guard._page_evidence) as read:
            found = guard.intervention_detail(page)

        self.assertEqual((found.kind, found.criterion), ("滑块", "slider-body:请按住滑块"))
        self.assertEqual(read.call_count, 1)

    def test_the_appear_event_carries_the_page_and_the_criterion(self):
        page = FakePage(self.PRODUCT, body=self.SLIDER_BODY)
        emit = MagicMock()
        clock = GuardClock(step=1.0)
        with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
             patch.object(guard.sound, "play_alarm"), self.assertRaises(InterventionTimeout):
            guard.wait_for_resolution(page, 1, emit=emit, confirm_sec=0,
                                      criterion="slider-body:请按住滑块")

        note = emit.call_args_list[0].kwargs["note"]
        self.assertIn(f"url={self.PRODUCT}", note)
        self.assertIn("criterion=slider-body:请按住滑块", note)
        self.assertIn("type=slider", note, "既有字段可读性不变")
        self.assertIn("wait_minutes=1", note)

    def test_a_page_whose_address_cannot_be_read_never_breaks_the_wait(self):
        """地址读不出来只该让事件里少一段地址，不该把等待弄断。

        这段地址每 3 秒读一次（进度行）——观测的活儿不许改变控制流，与 `db.event_logger`
        那条「记录失败只写日志，绝不中断抓取主流程」是同一条规矩。
        """
        page = _AddressUnreadable(FakePage(self.PRODUCT, body=self.SLIDER_BODY))
        emit = MagicMock()
        clock = GuardClock(step=1.0)
        with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
             patch.object(guard.sound, "play_alarm"), self.assertRaises(InterventionTimeout):
            guard.wait_for_resolution(page, 1, emit=emit, confirm_sec=0)

        self.assertEqual(emit.call_args_list[0].kwargs["note"],
                         "type=slider;wait_minutes=1;url=",
                         "读不到地址就留空，等待照旧走完")

    def test_the_note_names_the_page_as_it_is_when_it_is_written(self):
        """地址现读不缓存：刷新把页面换到别处，事件里就该是换过之后的那个地址。

        「程序在等的页」与「人正在操作的页」是不是同一份，靠的就是这个地址（issue 12）。
        """
        page = FakePage(self.PRODUCT, body=self.SLIDER_BODY)
        moved = "https://detail.1688.com/offer/22.html"
        page.reload = MagicMock(side_effect=lambda **kw: setattr(page, "url", moved))
        emit = MagicMock()
        clock = GuardClock(step=1.0)
        with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
             patch.object(guard.sound, "play_alarm"), self.assertRaises(InterventionTimeout):
            guard.wait_for_resolution(page, 1, emit=emit, confirm_sec=0)

        self.assertIn(f"url={moved}", emit.call_args_list[0].kwargs["note"])

    def test_the_solved_event_carries_the_same_page_and_criterion(self):
        page = FakePage(self.PRODUCT, body=self.SLIDER_BODY)
        emit = MagicMock()
        clock = GuardClock(step=1.0)
        with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
             patch.object(guard.sound, "play_alarm", side_effect=lambda count=1: page.solve()):
            guard.wait_for_resolution(page, 1, emit=emit, confirm_sec=0,
                                      criterion="slider-body:请按住滑块")

        solved = emit.call_args_list[-1]
        self.assertEqual(solved.args[0], "verification_solved")
        self.assertIn(f"url={self.PRODUCT}", solved.kwargs["note"])
        self.assertIn("criterion=slider-body:请按住滑块", solved.kwargs["note"])

    def test_the_detail_entry_hands_the_criterion_to_the_wait(self):
        """接缝：判定 → 等待，来源一路传到位（票 01 的端到端面）。"""
        page = FakePage(self.PRODUCT, body=self.SLIDER_BODY)
        with patch.object(guard, "wait_for_resolution",
                          side_effect=InterventionTimeout("超时")) as wait:
            with self.assertRaises(InterventionTimeout):
                ready_detail_page(page, self.CFG, emit=MagicMock(), shop_key="A01")

        self.assertEqual(wait.call_args.kwargs.get("criterion"), "slider-body:请按住滑块")

    def test_the_wait_reports_progress_on_a_throttled_tick(self):
        """等待期按节拍写进度（票 02）：不许每轮一条，也不许一行不写。"""
        page = FakePage(self.PRODUCT, body=self.SLIDER_BODY)
        clock = GuardClock(step=1.0)
        with self.assertLogs("bestseller_monitor.guard", level="INFO") as logs:
            with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
                 patch.object(guard.sound, "play_alarm") as alarm, \
                 self.assertRaises(InterventionTimeout):
                guard.wait_for_resolution(page, 1, emit=MagicMock(), confirm_sec=0)

        progress = [line for line in logs.output if "仍在等待" in line]
        self.assertGreaterEqual(len(progress), 2, "一次走满的等待要留下不止一条进度")
        self.assertIn(self.PRODUCT, progress[0], "进度行要说清在等哪一页")
        self.assertLess(len(progress), alarm.call_count, "抽稀：进度行数少于响铃轮数")

    def test_the_wait_reports_alarm_failure_and_end_summary(self):
        """播放失败要在默认日志可见，结束时给出轮次和失败次数。"""
        page = FakePage(self.PRODUCT, body=self.SLIDER_BODY)
        clock = GuardClock(step=1.0)
        with self.assertLogs("bestseller_monitor.guard", level="INFO") as logs:
            with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
                 patch.object(guard.sound, "play_alarm", return_value=False), \
                 self.assertRaises(InterventionTimeout):
                guard.wait_for_resolution(page, 1, emit=MagicMock(), confirm_sec=0)

        self.assertEqual(sum("响铃播放失败" in line for line in logs.output), 1)
        self.assertTrue(any("结果=超时" in line and "失败=" in line for line in logs.output))

    def test_the_reload_that_cannot_help_leaves_a_line(self):
        """那次无声刷新要可见（票 02）：刷新过后仍未解除，明说转入等待。"""
        page = FakePage(self.PRODUCT, body=self.SLIDER_BODY)   # 刷新也救不回来
        clock = GuardClock(step=1.0)
        with self.assertLogs("bestseller_monitor.guard", level="INFO") as logs:
            with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
                 patch.object(guard.sound, "play_alarm"), self.assertRaises(InterventionTimeout):
                guard.wait_for_resolution(page, 1, emit=MagicMock(), confirm_sec=0)

        self.assertEqual(page.reloads, 1)
        self.assertTrue(any("刷新" in line for line in logs.output),
                        "刷新这一步不能无声无息")
        self.assertTrue(any("未解除" in line for line in logs.output),
                        "刷新没救回来这件事要说出来")

    def test_a_reload_that_recovers_still_says_so(self):
        """刷新后恢复的那条路：行为不变（不发事件、不响铃），但日志里看得出刷新发生过。"""
        page = FakePage(self.PRODUCT, body=self.SLIDER_BODY, body_after_reload="")
        emit = MagicMock()
        clock = GuardClock(step=1.0)
        with self.assertLogs("bestseller_monitor.guard", level="INFO") as logs:
            with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
                 patch.object(guard.sound, "play_alarm") as alarm:
                guard.wait_for_resolution(page, 0, emit=emit, confirm_sec=0)

        self.assertEqual(page.reloads, 1)
        emit.assert_not_called()
        alarm.assert_not_called()
        self.assertTrue(any("刷新" in line and "恢复" in line for line in logs.output))

    def test_a_failed_reload_is_recorded_without_changing_the_wait(self):
        """刷新本身抛错：行为不变（照旧进等待），但不再被无声吞掉。"""
        page = FakePage(self.PRODUCT, body=self.SLIDER_BODY)
        page.reload = MagicMock(side_effect=RuntimeError("boom"))
        emit = MagicMock()
        clock = GuardClock(step=1.0)
        with self.assertLogs("bestseller_monitor.guard", level="DEBUG") as logs:
            with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
                 patch.object(guard.sound, "play_alarm"), self.assertRaises(InterventionTimeout):
                guard.wait_for_resolution(page, 1, emit=emit, confirm_sec=0)

        self.assertEqual(emit.call_args_list[0].args[0], "verification_appear",
                         "刷新失败不该改变等待本身")
        self.assertTrue(any("刷新" in line and "boom" in line for line in logs.output))


class InterventionArchiveTests(unittest.TestCase):
    """命中人工介入时把页面交回调用方留证，事件回指存档路径（ADR-0057 / issue 12 票 03）。

    判据层不认识磁盘：`wait_for_resolution` 只把「页面 + 判据」交给 `on_intervention`，由调用方
    写盘。这条契约测四件事——回调何时调、带什么、路径怎么进事件、以及不介入时它不被调。
    """

    PRODUCT = "https://detail.1688.com/offer/11.html"
    SLIDER_BODY = "请按住滑块，拖动到最右边"
    CRITERION = "slider-body:请按住滑块"

    def _run(self, page, **kwargs):
        clock = GuardClock(step=1.0)
        with patch.object(guard, "time", clock), patch.object(waiting, "time", clock), \
             patch.object(guard.sound, "play_alarm"), self.assertRaises(InterventionTimeout):
            guard.wait_for_resolution(page, 1, confirm_sec=0, criterion=self.CRITERION,
                                      **kwargs)

    def test_the_callback_runs_once_before_the_reload_with_the_criterion(self):
        """留证在刷新之前：冻结的是「被拦下来那一刻」的页面，不是程序自己刷新后的。"""
        page = FakePage(self.PRODUCT, body=self.SLIDER_BODY)
        seen = []

        def archive(page_obj, vtype, criterion):
            seen.append((vtype, criterion, page.reloads))
            return "round_7/11.slider.html"

        self._run(page, on_intervention=archive)

        self.assertEqual(len(seen), 1, "一次命中只留一次证")
        vtype_seen, criterion_seen, reloads_at_call = seen[0]
        self.assertEqual(vtype_seen, "slider")
        self.assertEqual(criterion_seen, self.CRITERION)
        self.assertEqual(reloads_at_call, 0, "留证发生在刷新之前")

    def test_the_appear_event_points_at_the_archived_page(self):
        page = FakePage(self.PRODUCT, body=self.SLIDER_BODY)
        emit = MagicMock()
        self._run(page, emit=emit,
                  on_intervention=lambda *a: "round_7/11.slider.html")

        note = emit.call_args_list[0].kwargs["note"]
        self.assertIn("archive=round_7/11.slider.html", note)
        self.assertIn("type=slider", note, "既有字段可读性不变")
        self.assertIn(f"url={self.PRODUCT}", note)

    def test_no_callback_means_no_archive_field(self):
        """没给回调时备注里不该冒出空的 archive= 键（既有读法不受扰）。"""
        page = FakePage(self.PRODUCT, body=self.SLIDER_BODY)
        emit = MagicMock()
        self._run(page, emit=emit)

        note = emit.call_args_list[0].kwargs["note"]
        self.assertNotIn("archive=", note)

    def test_a_callback_that_returns_nothing_leaves_no_archive_field(self):
        page = FakePage(self.PRODUCT, body=self.SLIDER_BODY)
        emit = MagicMock()
        self._run(page, emit=emit, on_intervention=lambda *a: None)

        note = emit.call_args_list[0].kwargs["note"]
        self.assertNotIn("archive=", note)

    def test_a_false_alarm_leaves_no_archive(self):
        """信号在确认窗口内自己消失 → 判为误报、不响铃、也不留证。"""
        page = FakePage(self.PRODUCT, body=self.SLIDER_BODY)
        called = []
        clock = GuardClock(step=1.0)
        with patch.object(guard, "resolved", return_value=True), \
             patch.object(guard, "time", clock), patch.object(waiting, "time", clock):
            guard.wait_for_resolution(page, 1, confirm_sec=1.0,
                                      on_intervention=lambda *a: called.append(a))

        self.assertEqual(called, [])


class PageEvidenceMetadataTests(unittest.TestCase):
    """`PageEvidenceUnavailable` 带出判读那一刻的事实，消息文本与判据不变（未知页存证）。"""

    PRODUCT = "https://detail.1688.com/offer/11.html"

    def test_an_unknown_page_carries_the_judged_facts(self):
        page = FakePage(self.PRODUCT, business=False, title="某个商品页",
                        ready_state="complete", body="页面不存在")
        with self.assertRaises(guard.PageEvidenceUnavailable) as raised:
            guard.intervention_kind(page)

        exc = raised.exception
        self.assertEqual(str(exc), "页面上下文未知，不能确认业务页面可用")
        self.assertEqual(exc.reason, guard.PAGE_EVIDENCE_CONTEXT_UNKNOWN)
        self.assertEqual(exc.url, self.PRODUCT)
        self.assertEqual(exc.title, "某个商品页")
        self.assertEqual(exc.ready_state, "complete")

    def test_a_not_loaded_page_carries_the_not_loaded_reason(self):
        page = FakePage(self.PRODUCT, not_ready_reads=1)
        with self.assertRaises(guard.PageEvidenceUnavailable) as raised:
            guard.intervention_kind(page)

        self.assertEqual(str(raised.exception), "页面尚未可靠加载，不能确认业务状态")
        self.assertEqual(raised.exception.reason, guard.PAGE_EVIDENCE_NOT_LOADED)

    def test_an_unreadable_page_carries_the_unreadable_reason(self):
        page = SimpleNamespace(
            url=self.PRODUCT,
            evaluate=lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
        with self.assertRaises(guard.PageEvidenceUnavailable) as raised:
            guard.intervention_kind(page)

        self.assertEqual(str(raised.exception), "页面证据读取失败，不能确认业务状态")
        self.assertEqual(raised.exception.reason, guard.PAGE_EVIDENCE_UNREADABLE)


class DetailPageUnavailableTests(unittest.TestCase):
    """详情访问上下文里的 404/wrongpage 判据：确定性「详情页不可用」，不是未知页。"""

    PRODUCT = "https://detail.1688.com/offer/11.html"
    WRONG = "https://page.1688.com/shtml/static/wrongpage.html"
    HOME = "https://www.1688.com/?spm=a260k.24848612.notfound&theme=index"

    def assert_gone(self, page, criterion):
        with self.assertRaises(guard.DetailPageUnavailable) as raised:
            guard.intervention_detail(page, detail_visit=True)
        exc = raised.exception
        self.assertEqual(exc.criterion, criterion)
        self.assertEqual(exc.url, page.url)
        self.assertEqual(exc.title, page.title)
        self.assertEqual(exc.ready_state, page.ready_state)
        self.assertNotIsInstance(exc, guard.RoundPauseRequired)

    def test_a_wrongpage_url_is_detail_page_unavailable(self):
        page = FakePage(self.WRONG, business=False, title="404-阿里巴巴",
                        body="页面不存在")
        self.assert_gone(page, guard.DETAIL_UNAVAILABLE_WRONGPAGE)

    def test_a_404_title_is_detail_page_unavailable(self):
        page = FakePage(self.PRODUCT, business=False, title="404-阿里巴巴",
                        body="页面不存在")
        self.assert_gone(page, guard.DETAIL_UNAVAILABLE_404_TITLE)

    def test_the_notfound_home_is_the_late_form(self):
        page = FakePage(self.HOME, business=False, title="阿里1688首页", body="首页")
        self.assert_gone(page, guard.DETAIL_UNAVAILABLE_NOTFOUND_HOME)

    def test_the_title_fallback_tolerates_spacing_and_full_width_dash(self):
        page = FakePage(self.PRODUCT, business=False, title=" 404－阿里巴巴 ",
                        body="页面不存在")
        self.assert_gone(page, guard.DETAIL_UNAVAILABLE_404_TITLE)

    def test_without_the_detail_context_the_old_unknown_raise_stays(self):
        for url, title in ((self.WRONG, "404-阿里巴巴"), (self.HOME, "阿里1688首页")):
            with self.subTest(url=url):
                page = FakePage(url, business=False, title=title, body="页面不存在")
                with self.assertRaises(guard.PageEvidenceUnavailable):
                    guard.intervention_detail(page)

    def test_a_genuinely_unknown_detail_page_still_raises_page_evidence(self):
        page = FakePage(self.PRODUCT, business=False, title="某个商品页", body="正文")
        with self.assertRaises(guard.PageEvidenceUnavailable):
            guard.intervention_detail(page, detail_visit=True)

    def test_a_business_detail_page_is_usable(self):
        page = FakePage(self.PRODUCT)
        self.assertIsNone(guard.intervention_detail(page, detail_visit=True))
        self.assertIsNone(guard.intervention_kind(page, detail_visit=True))

    def test_the_wrongpage_url_wins_even_if_a_business_marker_is_visible(self):
        """URL/标题是强信号：页面上偶然有业务标记也不改判。"""
        page = FakePage(self.WRONG, business=True, title="404-阿里巴巴", body="页面不存在")
        self.assert_gone(page, guard.DETAIL_UNAVAILABLE_WRONGPAGE)

    def test_intervention_wins_over_the_unavailable_classification(self):
        page = FakePage(self.WRONG, title="404-阿里巴巴", body="请按住滑块")
        found = guard.intervention_detail(page, detail_visit=True)
        self.assertEqual(found.kind, "滑块")

    def test_ready_detail_page_uses_the_detail_context(self):
        page = FakePage(self.WRONG, business=False, title="404-阿里巴巴", body="页面不存在")
        with self.assertRaises(guard.DetailPageUnavailable):
            guard.ready_detail_page(page, crawler_cfg())


if __name__ == "__main__":
    unittest.main()
