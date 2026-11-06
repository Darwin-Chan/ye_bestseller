"""测试共用件：建轮只走轮次模块这一条路；锁名字按用例隔离；判断账本的三样小件。"""
import gzip
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from bestseller_monitor import single_instance
from bestseller_monitor import rounds
from bestseller_monitor.click_events import CardRef
from bestseller_monitor.config import ACCESS_READWRITE, ROLE_COLLECTOR
from bestseller_monitor.db import SKU_IMAGE_OWN, WeeklyPlanRow, cst_date
from bestseller_monitor.listing import ListingLoadFailed
from bestseller_monitor.matching import identity
from bestseller_monitor.product_images import evidence
from bestseller_monitor.rounds import RoundRequest, ShopScope


def member(offer, shop="A01"):
    """账本里的商品身份（与 `matching.identity` 同形）：纯账本用例用它当成员。"""
    return identity({"shop_key": shop, "offer_id": offer})


def group(*offers, machine="m1", confirmed=True, tag="v"):
    """账本里的一条关系：成员版本取「商品号」拼的稳定值（纯账本用例不跑分析）。"""
    return {"members": [[member(offer), f"{tag}{offer}"] for offer in offers],
            "confirmed": confirmed, "machine_id": machine}


def ledger_of(*, relations=(), standalone=(), excluded=()):
    """账本的一版内容（与 `DraftStore.write` 的入参同形）。"""
    return {"relations": list(relations),
            "standalone": [list(entry) for entry in standalone],
            "excluded": [list(pair) for pair in excluded]}


def tamper_package(box, clone: Path, rel: str, mutate) -> None:
    """把克隆工作区里那份已发布的包拆出来、`mutate(conn)` 改一处、重新压回并推送（真推送）。

    给门禁用例造坏包/异格式包（`box` 是 `tests.git_repos.GitSandbox`，`clone` 是那条库的
    克隆、`rel` 是包在该库里的相对路径）。改 meta 的包内容摘要不变（meta 不进摘要）、
    改行内容的摘要会变——两种都按用例自己挑。
    """
    with tempfile.TemporaryDirectory(prefix="bestseller-tamper-") as tmp:
        package = Path(tmp) / "tampered.db"
        package.write_bytes(gzip.decompress((clone / rel).read_bytes()))
        with closing(sqlite3.connect(package)) as conn, conn:
            mutate(conn)
        box.commit_push(clone, {rel: gzip.compress(package.read_bytes(), mtime=0)})

# 采集配置替身存档原始页的地方（失败路径真会写文件；用例要断言就覆盖成本地 tmp）。
_RAW_PAGE_DIR = Path(tempfile.gettempdir()) / "bestseller-test-raw"


def crawler_cfg(**overrides):
    """一个采集配置包含什么：全套默认值只在这里写一遍，用例只覆盖自己关心的键（候选 06）。

    值都取「不拖慢测试」的那一档：超时 1 毫秒、各种延迟 0、deny 阈值按 `config.toml` 的量级。
    与采集过程无关的键（`db_file` / `shop_csv` / `driver` / `ensure_dirs`）给中性默认，要用的
    用例自己覆盖。

    **这是采集配置的替身，不是 `Config` 的替身**：真读配置文件的那类用例
    （`test_config.py` / `test_run_cli.py`）照样走 `Config.from_file`。
    """
    values = {
        "max_pages_per_shop": 2,
        "timeout_ms": 1,
        "fail_rate_limit": 0.1,
        "max_attempts_per_page": 2,
        "max_detail_opportunities_per_round": 1000,
        "deny_window_minutes": 10,
        "deny_shop_limit": 3,
        "deny_round_limit": 6,
        "deny_backoff_sec": 0.0,
        "deny_retry2_backoff_sec": 0.0,
        "human_pause_minutes": 1,
        "intervention_confirmation_sec": 0,
        "shuffle_within_shop": False,
        "list_delay_sec": (0.0, 0.0),
        "action_delay_sec": (0.0, 0.0),
        "read_delay_sec": (0.0, 0.0),
        "detail_delay_sec": (0.0, 0.0),
        "long_pause_interval": (1, 1),
        "long_pause_sec": (0.0, 0.0),
        # 主动停顿默认关闭（0 = 关闭）：考它的用例自己给 pause_every_detail_visits / pause_sec。
        "pause_every_detail_visits": 0,
        "pause_sec": (0.0, 0.0),
        "batch_size": 1,
        "batch_rest_sec": (0.0, 0.0),
        "retry_base_sec": 0.0,
        "retry_jitter_sec": 0.0,
        # 存档目录每次调用给一个**全新**的临时目录（不预先创建，`save_raw_page` 会 mkdir）：
        # 失败路径真的会往里写原始页，默认 None 会让它崩；固定目录又会让「round_id 都从 1 起」
        # 的不同用例互相留残留（`assertTrue(path.exists())` 会被别人的文件蒙过）。
        # 要断言路径的用例自己覆盖成本地 tmp。
        "raw_page_dir": _RAW_PAGE_DIR / uuid4().hex,
        # 其余 `Config` 字段：给中性值，让替身与真配置同形（护栏见 test_helpers）。
        "root": _RAW_PAGE_DIR,
        "data_dir": _RAW_PAGE_DIR / "data",
        "logs_dir": _RAW_PAGE_DIR / "logs",
        "screenshot_dir": _RAW_PAGE_DIR / "shots",
        "user_data_path": _RAW_PAGE_DIR / "profile",
        "chrome_path": "",
        "start_browser": True,
        "gui_browser_settings": None,
        "attach_port": 9222,
        "base_url": "",
        "pages_per_shop_override": None,
        "plan_pages": None,
        "local_trial": False,
        "alarm_on_intervention": False,
        "db_file": None,
        "shop_csv": None,
        "driver": "pw_cdp",
        "ensure_dirs": None,
        # 机器身份（spec §10）：中性的「本机」值，读它的用例自己覆盖。
        "machine_id": "m-test",
        "role": ROLE_COLLECTOR,
        "exchange_root": _RAW_PAGE_DIR / "exchange",
        "gitee_owner": "",
        "cos_bucket": "test-bucket",
        "git_access": ACCESS_READWRITE,
        "cos_access": ACCESS_READWRITE,
        # 分析配置的路径（交换台判断集那半从它读两个库的位置）：默认指向一个**不存在**的
        # 文件——判断集这半没做，用例要考它自己写一份进去并覆盖这个键。每次调用给一个新目录
        # （与 raw_page_dir 同规）：万一哪个用例往这个路径写过东西，不留给后面的用例。
        "analysis_config": _RAW_PAGE_DIR / "config" / uuid4().hex / "analysis.toml",
    }
    unknown = sorted(set(overrides) - set(values))
    if unknown:
        raise TypeError(f"crawler_cfg 不认识这些键：{unknown}")
    values.update(overrides)
    return SimpleNamespace(**values)


@contextmanager
def isolated_locks():
    """给本用例一套自己的界面锁/采集锁名字。

    真实运行时的锁是机器级的：不隔离的话，本机正在跑的界面或采集会让测试莫名其妙地
    「已有任务在运行」。锁本身照常走内核对象，只是换个名字。
    """
    suffix = uuid4().hex
    with patch.object(single_instance, "GUI_LOCK", rf"Local\bestseller_test_gui_{suffix}"), \
            patch.object(single_instance, "CRAWLER_LOCK", rf"Local\bestseller_test_crawler_{suffix}"):
        yield


def new_round(db, *shops, run_date: str | None = None) -> int:
    """建一轮（同一天同范围会复用已有轮次）并返回编号。

    shops 的元素可以是 shop_key 字符串，也可以是 (key, url, name)。
    """
    scopes = []
    for shop in shops:
        if isinstance(shop, str):
            scopes.append(ShopScope(shop, f"https://{shop}.example/", f"店铺{shop}"))
        else:
            key, url, name = shop
            scopes.append(ShopScope(key, url, name))
    opened = rounds.open(db, RoundRequest(run_date or cst_date(), tuple(scopes)))
    return opened.round.id


def product_picture(color):
    """一张单色 PNG 的图片证据（8×8 的 RGB）。"""
    import io
    from PIL import Image
    stream = io.BytesIO()
    Image.new('RGB', (8, 8), color).save(stream, format='PNG')
    return evidence(stream.getvalue())


def submit_offer(db, offer, day, stock, *, name, shop_key="A01", shop_name="店铺1", color=None,
                 image_url="", image_evidence=None):
    """提交一次商品库存快照。

    color 给一张单色图证据（配一个 img.example 地址）；显式 image_url / image_evidence 优先。
    """
    if color and not image_url:
        image_url = f"https://img.example/{offer}"
    if color and image_evidence is None:
        image_evidence = product_picture(color)
    rid = new_round(db, shop_key, run_date=day)
    db.submit_inventory_snapshot(
        round_id=rid, shop_key=shop_key, shop_url="https://shop.example", shop_name=shop_name,
        offer_id=offer, product_url=f"https://detail.1688.com/offer/{offer}.html",
        list_title=name, detail_title=name, main_image_url=image_url, image_evidence=image_evidence,
        sku_rows=[{"sku_id": "red", "sku_name": "红色", "sku_stock": stock}],
        collected_at=day + "T04:00:00+00:00", attempt=1)


def store_weekly_plan(db, week: str, *assignments) -> None:
    """把某一周的计划落进本机计划表；assignments 是 (shop_key, machine_id, pages)。

    界面与命令行两条线的用例共用这一份（来源与哈希取中性固定值——用例关心的是
    「计划说了什么」）。week 由用例显式给：注入的「现在」与真实时钟可以不同周。
    """
    db.replace_weekly_plan(
        week, [WeeklyPlanRow(key, f"店铺{key}", machine, pages)
               for key, machine, pages in assignments],
        source="pulled", plan_sha256="ab" * 32, stored_at="2026-09-21T08:00:00+08:00")


def insert_inventory_rows(conn, rows) -> None:
    """按库存表的列集直接写几行（列集只在 helpers 里一份，写完即提交）。

    `rows` 是 (shop_key, offer_id, date) 三元组序列——给**不经过采集路径**的行用：
    别的机器包导入进来的行、昨天的旧行等。写的就是该表的完整列集（交换集一张库存表，
    没有来源列）；`sku_id` 取单规格的占位值——判据按日期数 DISTINCT offer_id，不读它。
    """
    conn.executemany(
        "INSERT INTO inventory(shop_key, offer_id, sku_id, date, stock, price, "
        "shop_name, product_name, sku_name) VALUES (?,?,?,?,?,?,?,?,?)",
        [(shop_key, offer_id, "default", date, 3, None, f"店铺{shop_key}",
          f"商品{offer_id}", "默认(单规格)") for shop_key, offer_id, date in rows])
    conn.commit()


def insert_sku_image(conn, *, day, shop_key="A01", offer_id="11", sku_id="s1",
                     observed_at=None, content_hash=None, image_error=None, url=None,
                     source=None) -> None:
    """按 SKU 图流水的列集直接写一行（列集只在 helpers 里一份，写完即提交）。

    与 `insert_inventory_rows` 同一类用法：给**不经过采集路径**的流水行用（导出/汇总
    用例的夹具）。观测时刻缺省当天 10:00（北京时刻）；汇总用例要按时刻定 claim 与去重
    键时显式给 `observed_at`。`source` 缺省专属图，空图与代填照 `db.SKU_IMAGE_*` 的
    三态显式给。
    """
    conn.execute(
        "INSERT INTO sku_image_versions(shop_key, offer_id, sku_id, observed_at, "
        "observed_date, image_url, content_hash, image_error, source) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (shop_key, offer_id, sku_id, observed_at or f"{day}T10:00:00+08:00", day, url,
         content_hash, image_error, source or SKU_IMAGE_OWN))
    conn.commit()


class GuardClock:
    """`guard.time` 与 `waiting.time` 的替身：每次读时间往前走一步，`sleep` 不真睡。

    `guard` 的等待循环按真实秒数要跑分钟级（`human_pause_minutes`），而用例要判的只是
    「有没有界」。走一步顶一环，圈数一样、用例快得多。同一个实例同时挂两个模块：等待的
    上限由原语经 `waiting.time.monotonic` 读，而 `guard` 自己的时间读数——deny 剪枝、
    响铃起止、刷新后的 1.5 秒暂停——还在原处；只挂 `waiting` 那一处的话，那 1.5 秒会真睡。
    """

    def __init__(self, step: float = 1.0):
        self.step = step
        self.now = 0.0

    def time(self) -> float:
        self.now += self.step
        return self.now

    def monotonic(self) -> float:
        self.now += self.step
        return self.now

    def sleep(self, seconds: float) -> None:
        pass


class FakePage:
    """脚本化的一个页面：地址、正文、可见验证容器，以及人工「解决」它的那一刻。

    `guard` 认的三样证据都从这里取：`body_text` 读 `locator("body").inner_text()`、
    `captcha_visible` 读验证容器选择器的可见性。没有验证容器时 `count()` 为 0，
    与真页面上选择器匹配不到东西同形。

    `become_wall()` / `solve()` 是给「晚到的介入」与「人工解决」两步用的——页面本来就是
    会变的，用例不必拿「第几次读」去模拟时间。

    `not_ready_reads` 是「刚打开、还没渲染出可靠文档」的判读次数（本机试采第一张卡即暂停的
    回归形状，票 01）：每被读一次 `evaluate` 证据就数一次（判读窗口的探针、observe、
    解除确认等所有判读消费者共用这一个计数），数完即就绪。

    `business` / `unknown_reads` / `states` 是「页面已加载但不是业务页」的几种脚本：
    `business=False` 一直未知；`unknown_reads=N` 先未知 N 次再回到 `business`；
    `states` 按次给出完整状态（url/body/html/title/ready_state/business/loaded），
    用于模拟现场「404 页 → 首页」这种窗口内跳转。
    """

    def __init__(self, url: str, *, body: str = "", captcha: bool = False,
                 html: str = "<html></html>", body_after_reload: str | None = None,
                 not_ready_reads: int = 0, business: bool = True,
                 unknown_reads: int = 0, title: str = "",
                 ready_state: str = "complete", states=None):
        self.url = url
        self.body = body or "正常商品详情"
        self.captcha = captcha
        self.html = html
        self._body_after_reload = body_after_reload
        self.not_ready_reads = not_ready_reads
        self.business = business
        self.unknown_reads = unknown_reads
        self.title = title
        self.ready_state = ready_state
        self._states = list(states or [])
        self.reloads = 0

    def become_wall(self, body: str) -> None:
        """弹窗打开之后才出现的登录墙/滑块文案。"""
        self.body = body

    def solve(self) -> None:
        """人工解决：验证容器与文案一起消失。"""
        self.body = "正常商品详情"
        self.captcha = False

    def reload(self, wait_until=None) -> None:
        self.reloads += 1
        if self._body_after_reload is not None:
            self.body = self._body_after_reload or "正常商品详情"

    def content(self) -> str:
        return self.html

    def evaluate(self, expression):
        # Explicit readable/business DOM seam for legacy unit tests. Unknown and
        # identity contexts are covered by real offline DOM in ticket 02 tests.
        if self._states:
            state = self._states.pop(0)
            self.url = state.get("url", self.url)
            self.body = state.get("body", self.body)
            self.business = state.get("business", self.business)
            self.title = state.get("title", self.title)
            self.ready_state = state.get("ready_state", self.ready_state)
            self.html = state.get("html", self.html)
            return {"loaded": state.get("loaded", True),
                    "identity": state.get("identity", False),
                    "business": self.business,
                    "title": self.title,
                    "ready_state": self.ready_state}
        if self.not_ready_reads > 0:
            self.not_ready_reads -= 1
            return {"loaded": False, "identity": False, "business": False,
                    "title": self.title, "ready_state": "loading"}
        if self.unknown_reads > 0:
            self.unknown_reads -= 1
            return {"loaded": True, "identity": False, "business": False,
                    "title": self.title, "ready_state": self.ready_state}
        return {"loaded": True, "identity": False, "business": self.business,
                "title": self.title, "ready_state": self.ready_state}

    def locator(self, selector: str):
        if selector == "body":
            return _BodyLocator(self)
        if selector == "html":
            return _HtmlLocator(self)
        return _CaptchaLocator(self)


class _BodyLocator:
    def __init__(self, page: "FakePage"):
        self._page = page

    def inner_text(self, timeout=None) -> str:
        return self._page.body


class _HtmlLocator:
    """`page.locator("html").evaluate("el => el.outerHTML")` 的替身。"""

    def __init__(self, page: "FakePage"):
        self._page = page

    def evaluate(self, expression, arg=None, *, timeout=None) -> str:
        return self._page.html


class _CaptchaLocator:
    def __init__(self, page: "FakePage"):
        self._page = page

    def count(self) -> int:
        return 1 if self._page.captcha else 0

    def nth(self, index: int):
        return self

    def is_visible(self) -> bool:
        return self._page.captcha


class FakeCard:
    """脚本化的一张商品卡：标题、打开后读到什么、是不是 deny。

    遍历只看这几件事（`title` / `acquire` / `url` / `offer_id` / `close`）；页面句柄交给
    `detail_visit`，deny、等待与 HTML 读取都通过共享 seam 验证。
    """

    DENY_URL = "https://s.1688.com/bsop-punish?x=1"

    def __init__(self, title: str = "", *, offer_id: str | None = "11",
                 observation=None, denied: bool = False, opened: bool = True,
                 read_error: Exception | None = None,
                 content_values: list[str] | None = None,
                 not_ready_reads: int = 0,
                 target_url: str | None = None, page_url: str | None = None,
                 page_title: str = "", page_business: bool = True,
                 page_html: str | None = None, page_states=None):
        from bestseller_monitor import detail

        self._title = title
        self.offer_id = offer_id
        self.url = (f"https://detail.1688.com/offer/{offer_id}.html"
                    if offer_id else "https://detail.1688.com/")
        self.observation = observation or detail.Observation(
            payload={"product_name": title or "商品",
                     "rows": [{"sku_name": "默认(单规格)", "sku_stock": 3}]})
        self._denied = denied
        self._opened = opened
        self._read_error = read_error
        self._content_values = iter(content_values) if content_values is not None else None
        self._not_ready_reads = not_ready_reads
        # 页面实际落到哪里（404/wrongpage 时与卡片的商品地址不同）与冻结的访问意图。
        self._target_url = target_url
        self._page_url = page_url
        self._page_title = page_title
        self._page_business = page_business
        self._page_html = page_html
        self._page_states = page_states
        self.card_ref = CardRef(page=0, index=0)   # 由 adapter 按当前页号填
        self.opens = 0
        self.closes = 0

    @property
    def ref(self) -> str:
        return self.card_ref.ref

    def title(self) -> str:
        return self._title

    def acquire(self):
        from bestseller_monitor import detail, detail_visit

        self.opens += 1
        if not self._opened:
            return None

        def content():
            if self._read_error is not None:
                raise self._read_error
            if self._denied:
                return "<html>deny</html>"
            if self._content_values is not None:
                try:
                    return next(self._content_values)
                except StopIteration:
                    return "<html>加载中</html>"
            if self.observation.kind is detail.FailureKind.READ:
                from playwright.sync_api import Error as PlaywrightError
                raise PlaywrightError(self.observation.failure or "页面没了")
            if self.observation.kind is detail.FailureKind.PARSE:
                return self.observation.raw_html or "<html>没有 SKU</html>"
            return ('<script>{"skuInfoMap":{"A":{"skuId":"A",'
                    '"name":"默认","price":1,"canBookCount":3}}}</script>')

        page = FakePage(self._page_url or (self.DENY_URL if self._denied else self.url),
                        body="正常商品详情", not_ready_reads=self._not_ready_reads,
                        title=self._page_title, business=self._page_business,
                        html=self._page_html or "<html></html>",
                        states=self._page_states)
        page.content = content
        return detail_visit.OpenedDetail(page, target_url=self._target_url)

    def close(self) -> None:
        self.closes += 1


class ScriptedListing:
    """脚本化的点击式列表：这家店有哪几页、每页有哪些卡。

    遍历要的四件事都在这里：准备、滚动取卡片数、拿第 i 张卡、推进到下一批。
    没有下一页时 `advance` 返回 False（就是「点不到下一页/加载更多」那条路）。
    """

    def __init__(self, pages):
        self.pages = [list(page) for page in pages]
        self.page_no = 0
        self.prepared: list[str] = []
        self.scrolled: list[str] = []
        self.advanced: list[str] = []

    def prepare(self, describe: str, *, emit=None) -> None:
        self.page_no = 1
        self.prepared.append(describe)

    def scroll_to_load(self, describe: str) -> int:
        self.scrolled.append(describe)
        return len(self.pages[self.page_no - 1]) if self.pages else 0

    def card(self, index: int):
        card = self.pages[self.page_no - 1][index]
        card.card_ref = CardRef(page=self.page_no, index=index)
        return card

    def advance(self, describe: str) -> bool:
        if self.page_no >= len(self.pages):
            return False
        self.advanced.append(describe)
        self.page_no += 1
        return True

    def load_failed(self, reason: str):
        raise ListingLoadFailed(reason)


class FillingCardsPage:
    """与 Playwright 同形的假榜单页：卡片数按脚本随滚动变化（issue 14 的短页形状）。

    `counts` = 「打开时多少张、每滚一次之后多少张」，滚过最后一档后停在那儿：`[20, 20, 30]`
    表示打开时挂着 20 张、滚一次仍是 20（页面还在挂），第二次滚动才补到 30。`wheels` 记
    每次滚动的距离，用来断言「还在挂卡时有没有再试一次」。
    """

    def __init__(self, counts: list[int]):
        assert counts, "至少要有一档卡片数"
        self._counts = list(counts)
        self._step = 0
        self.wheels: list[int] = []

    def _cards(self) -> int:
        return self._counts[min(self._step, len(self._counts) - 1)]

    def locator(self, selector):
        page = self

        class _Locator:
            def count(self) -> int:  # 与 Playwright 的 locator().count() 同形
                return page._cards()

        return _Locator()

    @property
    def mouse(self):
        page = self

        class _Mouse:
            def wheel(self, x: int, y: int) -> None:
                page.wheels.append(y)
                page._step += 1

        return _Mouse()

    def wait_for_load_state(self, *args, **kwargs) -> None:
        return None


def readable_mock_page():
    """A scripted normal business page with explicit successful DOM reads."""
    page = MagicMock()
    page.evaluate.return_value = {"loaded": True, "identity": False, "business": True}
    page.locator.return_value.inner_text.return_value = "正常商品详情"
    page.locator.return_value.count.return_value = 0
    return page
