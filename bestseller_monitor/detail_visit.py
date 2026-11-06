"""详情访问的共享 seam：取得、安顿并读取一次当前详情观测。"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError

from . import detail, raw_pages, waiting
from .config import Config
from .guard import (DenyTracker, DetailPageUnavailable, PAGE_EVIDENCE_CONTEXT_UNKNOWN,
                    PageEvidenceUnavailable, RoundDenyExceeded, ShopDenyExceeded,
                    intervention_kind, is_deny_url, ready_detail_page)

log = logging.getLogger(__name__)

DETAIL_READY_TIMEOUT_SEC = 10.0
DETAIL_READY_POLL_SEC = 0.25
BROWSER_IO_ERRORS = (PlaywrightError, TimeoutError, OSError, ConnectionError)
# 未知页 HTML 的有界读取上限：这条路径的页面可能已经卡死，page.content() 没有 timeout。
UNKNOWN_ARCHIVE_TIMEOUT_MS = 3000
_OFFER_PATH_RE = re.compile(r"/(?:offer|item)/(\d+)\.html")


@dataclass(frozen=True)
class OpenedDetail:
    """一个 adapter 已取得的详情页；页面仍归取得它的调用方关闭。

    交页面与访问意图：adapter 不替判据交证据——判据读的是页面上的地址、正文与可见验证容器（ADR-0029）。
    """

    page: object
    target_url: str | None = None  # 访问意图，不是重定向后的页面证据。


@dataclass(frozen=True)
class NotOpenedVisit:
    """点击 adapter 没有打开弹窗。"""


@dataclass(frozen=True)
class ReadFailedVisit:
    """取得详情页时的普通浏览器 I/O 失败。"""

    error: Exception
    observation: detail.Observation


@dataclass(frozen=True)
class DeniedVisit:
    """详情页已确认是 deny；账目与阈值已由 guard 处理。

    `evidence` 是这次命中留下的原始页面存档引用；拿不到页面或写盘失败时为 `None`——
    交回调用方，让它把引用转换成事件备注（ADR-0057）。
    """

    raw_html: str = ""
    evidence: raw_pages.RawPageReference | None = None


@dataclass(frozen=True)
class UnavailableVisit:
    """详情访问落到了站点的错误页/错误首页：这一次导航拿不到商品页。

    它不是未知页、也不是 deny：页面读到了、也认出来了，只是不是商品页。`html` 是
    看见那一刻的有界读取（读不成时 `None`），供失败快照留证；`offer_id` 从冻结的
    `target_url` 解析，页面已被重定向到首页时仍能认回本来要访问的商品。
    """

    target_url: str | None
    criterion: str
    offer_id: str | None = None
    url: str | None = None
    title: str | None = None
    ready_state: str | None = None
    html: str | None = None

    def observe(self, product_url: str) -> detail.Observation:
        """与 `ReadyDetailVisit.observe()` 同一份契约：交回一次不可用观测。"""
        return detail.Observation.unavailable(
            criterion=self.criterion, url=self.url, title=self.title,
            html=self.html or "")


@dataclass(frozen=True)
class _UnknownSnapshot:
    """未知页的一次判读快照；`html` 为 `None` 表示读不成，空串表示读到空文档。"""

    html: str | None
    reason: str | None
    url: str | None
    title: str | None
    ready_state: str | None


@dataclass
class ReadyDetailVisit:
    """已通过初次 guard、可读取一次当前详情页的 capability。"""

    _page: object
    _cfg: Config
    _emit: object = None
    _deny_tracker: DenyTracker | None = None
    _shop_key: str | None = None
    _target_url: str | None = None
    _observed: bool = False
    #: 命中人工介入时把页面交回调用方留证：`(page, vtype, criterion) -> 存档相对路径 | None`。
    _on_intervention: object = None
    #: 介入页面的最近一次原始存档引用；验证过程仍由 guard 负责。
    evidence: raw_pages.RawPageReference | None = None
    #: 命中 deny 时留证：`(html) -> RawPageReference | None`。
    _archive_deny: object = None
    #: 最终判不出页面时留证：`(page, exc, stage, first) -> None`。
    _on_page_unknown: object = None
    _intervention_state: dict | None = None

    def observe(self, product_url: str) -> detail.Observation | DeniedVisit:
        """等待 guard 后的页面可读，再翻译当前 HTML；同一 capability 只能调用一次。

        等待走 `waiting.until`（ADR-0042）：探针每轮做「读地址 / 介入判定 / 读正文」
        的全套，返回终值（观测或 deny 结果）或 `None`（还不可读，继续等）。人工介入
        被 guard 解决后探针交回 `waiting.EXTEND`——本次窗口到此，外层重开一个完整
        `DETAIL_READY_TIMEOUT_SEC` 新窗（重置不进原语，只在这里的外层循环里）。等待
        期间收到停止请求时异常原样上抛：不落 `read_failed`，也不给「没真的读完的那次」
        记账（ADR-0009；spec §5 的那处行为变化）。
        """
        if self._observed:
            raise RuntimeError("ReadyDetailVisit.observe() 只能调用一次")
        self._observed = True
        self._target_url = product_url

        def probe():
            try:
                denied = is_deny_url(self._page.url or "")
            except BROWSER_IO_ERRORS as exc:
                return detail.Observation.read_failed(exc)
            if denied:
                try:
                    guarded = self._guard()
                except DetailPageUnavailable as gone:
                    return self._unavailable_observation(gone)
                if isinstance(guarded, detail.Observation):
                    return guarded
                if guarded:
                    return self._denied_visit()

            try:
                intervention = intervention_kind(self._page, detail_visit=True)
            except DetailPageUnavailable as gone:
                return self._unavailable_observation(gone)
            except BROWSER_IO_ERRORS as exc:
                return detail.Observation.read_failed(exc)
            if intervention:
                guarded = self._guard()
                if isinstance(guarded, detail.Observation):
                    return guarded
                if guarded:
                    return self._denied_visit()
                # 人工介入结束后，给当前页面一个完整的可读窗口。
                return waiting.EXTEND

            html = self._read_html()
            if isinstance(html, detail.Observation):
                return html
            if detail.readable(html):
                return detail.observe_html(html, product_url)
            return None

        def probed():
            """探针的留证外壳：未知页在异常上抛前存一份，读取/写盘失败都不改变控制流。"""
            try:
                return probe()
            except PageEvidenceUnavailable as exc:
                _run_page_unknown(self._on_page_unknown, self._page, exc, "observe")
                raise

        while True:
            outcome = waiting.until(probed, timeout_sec=DETAIL_READY_TIMEOUT_SEC,
                                    poll_sec=DETAIL_READY_POLL_SEC,
                                    describe="详情页可读")
            if outcome is waiting.EXTEND:
                continue
            if outcome is not None:
                return outcome
            # 超时出口：读一次当前 html 按现状翻译（至多多读一次 content()）。
            html = self._read_html()
            if isinstance(html, detail.Observation):
                return html
            return detail.observe_html(html, product_url)

    def _denied_visit(self) -> DeniedVisit:
        """把当前页读成一次 deny 结果，并顺手留一份原始页（ADR-0057）。"""
        html = _read_raw_html(self._page)
        return DeniedVisit(html, _archive(self._archive_deny, html))

    def _unavailable_observation(self, gone: DetailPageUnavailable) -> detail.Observation:
        """看见 404/wrongpage 的那一刻就地读一份 HTML：晚一步读到的会是首页。"""
        return detail.Observation.unavailable(
            criterion=gone.criterion, url=gone.url, title=gone.title,
            html=_read_bounded_html(self._page) or "")

    def _guard(self) -> bool | detail.Observation:
        try:
            result = ready_detail_page(
                self._page, self._cfg, emit=self._emit,
                deny_tracker=self._deny_tracker, shop_key=self._shop_key,
                target_url=self._target_url, on_intervention=self._on_intervention,
            )
            if self._intervention_state is not None:
                self.evidence = self._intervention_state.get("evidence")
            return result
        except (ShopDenyExceeded, RoundDenyExceeded) as exc:
            _archive_threshold_deny(self._archive_deny, self._page, exc)
            raise
        except BROWSER_IO_ERRORS as exc:
            return detail.Observation.read_failed(exc)

    def _read_html(self) -> str | detail.Observation:
        try:
            return self._page.content()
        except BROWSER_IO_ERRORS as exc:
            return detail.Observation.read_failed(exc)


def _read_bounded_html(page) -> str | None:
    """页面的有界读取；`None` = 读不成，空串 = 读到的文档为空。

    未知页存证与 404/wrongpage 存证共用：这两条路径的页面都可能已经卡死，
    `page.content()` 没有 timeout。
    """
    try:
        html = page.locator("html").evaluate(
            "el => el.outerHTML", timeout=UNKNOWN_ARCHIVE_TIMEOUT_MS)
    except Exception:  # noqa: BLE001 - 取证永远不改变控制流
        log.debug("有界 HTML 读取失败，忽略", exc_info=True)
        return None
    return html if isinstance(html, str) else None


def _page_url(page) -> str | None:
    """读当前地址；读不成交回 None（读不成不是空地址，ADR-0056）。"""
    try:
        value = page.url or ""
    except Exception:  # noqa: BLE001
        return None
    return value if isinstance(value, str) else None


def _snapshot_meta(exc: PageEvidenceUnavailable, page) -> _UnknownSnapshot:
    """只取判读事实、不读 HTML；用于事件里的 final/first 状态。"""
    url = exc.url if isinstance(exc.url, str) else _page_url(page)
    return _UnknownSnapshot(None, exc.reason, url, exc.title, exc.ready_state)


def _snapshot(page, exc: PageEvidenceUnavailable) -> _UnknownSnapshot:
    """判读事实 + 当时那份 HTML。"""
    meta = _snapshot_meta(exc, page)
    return _UnknownSnapshot(_read_bounded_html(page), meta.reason, meta.url,
                            meta.title, meta.ready_state)


def _target_offer_id(target_url: str | None) -> str | None:
    """从冻结的访问意图里解析本来要访问的商品编号（页面可能已重定向）。"""
    if not target_url:
        return None
    try:
        path = urlsplit(target_url).path
    except Exception:  # noqa: BLE001
        return None
    found = _OFFER_PATH_RE.search(path)
    return found.group(1) if found else None


def _unavailable_visit(page, gone: DetailPageUnavailable,
                       target_url: str | None) -> UnavailableVisit:
    """把判据交回的 404/wrongpage 事实翻成访问结果，并就地留一份页面 HTML。

    读取发生在「看见」的这一刻：错后一步，页面已经跳到首页。
    """
    return UnavailableVisit(
        target_url=target_url, criterion=gone.criterion,
        offer_id=_target_offer_id(target_url), url=gone.url, title=gone.title,
        ready_state=gone.ready_state, html=_read_bounded_html(page))


def _append_state(parts: list[str], prefix: str, snapshot: _UnknownSnapshot) -> None:
    parts.append(f"{prefix}reason={snapshot.reason or 'unknown'}")
    if snapshot.url is None:
        parts.append(f"{prefix}url_unreadable=1")
    else:
        parts.append(f"{prefix}url={detail.note_value(snapshot.url, limit=1000)}")
    if snapshot.title is None:
        parts.append(f"{prefix}title_unreadable=1")
    else:
        parts.append(f"{prefix}title={detail.note_value(snapshot.title)}")
    if snapshot.ready_state is None:
        parts.append(f"{prefix}ready_state_unreadable=1")
    else:
        parts.append(f"{prefix}ready_state={detail.note_value(snapshot.ready_state, limit=40)}")


def _unknown_note(*, stage: str, kind: str, snapshot: _UnknownSnapshot,
                  final: _UnknownSnapshot, first: _UnknownSnapshot | None,
                  identity: str | None, card: str | None, target_url: str | None,
                  html_len: int | None, archive: str | None) -> str:
    """`page_unknown` 的备注：快照本身的状态 + 最终判读状态 + 第一次未知（如有）。"""
    parts = [f"stage={stage}", f"snapshot={kind}"]
    _append_state(parts, "", snapshot)
    _append_state(parts, "final_", final)
    if first is not None and kind == "final":
        _append_state(parts, "first_", first)
    if target_url:
        parts.append(f"target_url={detail.note_value(target_url, limit=1000)}")
    if identity:
        parts.append(f"identity={detail.note_value(identity, limit=80)}")
    else:
        parts.append("identity_unknown=1")
    if card:
        parts.append(f"card={detail.note_value(card, limit=80)}")
    if html_len is None:
        parts.append("html_unreadable=1")
    else:
        parts.append(f"html_len={html_len}")
    if archive:
        parts.append(f"archive={archive}")
    else:
        parts.append("archive_unreadable=1")
    return ";".join(parts)


def _archive_unknown(*, cfg: Config, round_id: int | None, identity, emit, page,
                     exc: PageEvidenceUnavailable, stage: str,
                     target_url: str | None, first: _UnknownSnapshot | None = None,
                     raw_identity=None) -> None:
    """未知页存证：一份 HTML + 一条 `page_unknown`；任何失败都只记日志。

    快照优先取窗口内第一次 `context-unknown`（现场是瞬时 404 页），没有才取最终判读。
    页面随后跳到首页时，事件里的 `final_*` 仍如实记录，不假装快照就是最终态。
    """
    if round_id is None:
        return
    try:
        key = identity() if identity is not None else None
    except Exception:  # noqa: BLE001 - 身份读不成不阻断停轮
        key = None
    if not isinstance(key, str):
        key = None
    try:
        raw_key = raw_identity() if raw_identity is not None else None
    except Exception:  # noqa: BLE001
        raw_key = None
    if not isinstance(raw_key, str):
        raw_key = None
    target_id = _target_offer_id(target_url)
    if key is not None and not key.isdigit() and target_id:
        archive_id = target_id
    else:
        archive_id = key if key is not None else target_id
    card = raw_key if raw_key is not None and raw_key.startswith("card-p") else None

    final = _snapshot_meta(exc, page)
    if first is not None and first.html is not None:
        kind, snapshot = "first-unknown", first
    else:
        kind, snapshot = "final", _snapshot(page, exc)
    html = snapshot.html

    archive = None
    if archive_id and html:
        try:
            archive = str(raw_pages.reference(
                cfg, raw_pages.save_unknown_page(cfg, round_id, archive_id, html)))
        except Exception:  # noqa: BLE001 - 写盘失败只记日志
            log.debug("未知页存档失败，忽略", exc_info=True)

    if emit is None:
        return
    try:
        emit("page_unknown", phase="detail",
             offer_id=archive_id if archive_id and archive_id.isdigit() else None,
             note=_unknown_note(
                 stage=stage, kind=kind, snapshot=snapshot, final=final,
                 first=first if first is not snapshot else None,
                 identity=archive_id, card=card, target_url=target_url,
                 html_len=(len(html) if isinstance(html, str) else None),
                 archive=archive))
    except Exception:  # noqa: BLE001 - 事件失败只记日志
        log.debug("未知页事件记录失败，忽略", exc_info=True)


def _run_page_unknown(on_page_unknown, page, exc: PageEvidenceUnavailable, stage: str,
                      *, first: _UnknownSnapshot | None = None) -> None:
    """调用调用方给的未知页存档闭包；没给或抛错都不影响原异常上抛。"""
    if on_page_unknown is None:
        return
    try:
        on_page_unknown(page, exc, stage, first)
    except Exception:  # noqa: BLE001
        log.debug("未知页存档失败，忽略", exc_info=True)


def _settle_detail_page(opened: OpenedDetail, cfg: Config, *, emit=None,
                        deny_tracker: DenyTracker | None = None,
                        shop_key: str | None = None,
                        on_intervention=None,
                        on_page_unknown=None) -> bool | UnavailableVisit:
    """刚打开的详情页先判读一次；「还没渲染出来」时给一段就绪窗口等待重判。

    「还没渲染出来」不是「无法验证」：弹窗可能先落在空白页或空壳文档上，交接的同一瞬间
    判据读到「页面尚未可靠加载 / 页面上下文未知」——那是页面还没到，不是判据的意见
    （2026-10-11 本机试采第一张卡即整轮暂停，回路确证）。**第一判读照旧先发生**（deny
    记账、阈值阶梯与弹窗归属的既有次序都不变），只有「尚未可靠加载」才进窗口继续轮询；
    窗口用尽再按原样判一次，把真正的无法验证原样上抛——整轮暂停的安全语义不变
    （issues-08-11 票 02/07）。deny 与人工介入各自即刻走自己的路径，不进本窗口；
    等待期间收到停止请求照旧穿透。窗口与详情页可读等待同一量级（`DETAIL_READY_TIMEOUT_SEC`）：
    先「可判读」后「可读」。

    404/wrongpage 是第三种定论：判出来就立即交回 `UnavailableVisit`，不等满窗口——
    这一页自己会跳到首页，页面内不可能恢复成商品页。
    """
    remembered: _UnknownSnapshot | None = None

    def remember(exc: PageEvidenceUnavailable) -> None:
        """第一次 `context-unknown` 的 HTML 留在内存里（现场是瞬时 404，随后跳首页）。"""
        nonlocal remembered
        if remembered is None and exc.reason == PAGE_EVIDENCE_CONTEXT_UNKNOWN:
            remembered = _snapshot(opened.page, exc)

    def judge() -> bool:
        return ready_detail_page(
            opened.page, cfg, emit=emit, deny_tracker=deny_tracker,
            shop_key=shop_key, target_url=opened.target_url,
            on_intervention=on_intervention)

    def unavailable(gone: DetailPageUnavailable) -> UnavailableVisit:
        return _unavailable_visit(opened.page, gone, opened.target_url)

    try:
        return judge()
    except DetailPageUnavailable as gone:
        return unavailable(gone)
    except PageEvidenceUnavailable as exc:
        remember(exc)  # 还没渲染出来：进就绪窗口等它，不是判据的意见

    def probe():
        try:
            # 包一层真值：False=页面可用 也是定论，不许被原语当成「还没等到」。
            return (True, judge())
        except DetailPageUnavailable as gone:
            return (True, unavailable(gone))
        except PageEvidenceUnavailable as exc:
            remember(exc)
            return None

    settled = waiting.until(probe, timeout_sec=DETAIL_READY_TIMEOUT_SEC,
                            poll_sec=DETAIL_READY_POLL_SEC)
    if settled is None:
        log.warning("详情页等待就绪超时（%.0f 秒），仍未就绪，交原样判读定论",
                    DETAIL_READY_TIMEOUT_SEC)
        try:
            return judge()
        except DetailPageUnavailable as gone:
            return unavailable(gone)
        except PageEvidenceUnavailable as exc:
            _run_page_unknown(on_page_unknown, opened.page, exc, "settle",
                              first=remembered)
            raise
    return settled[1]


def begin_detail_visit(
    acquire,
    cfg: Config,
    *,
    emit=None,
    deny_tracker: DenyTracker | None = None,
    shop_key: str | None = None,
    pacing=None,
    round_id: int | None = None,
    offer_id=None,
) -> NotOpenedVisit | ReadFailedVisit | DeniedVisit | UnavailableVisit | ReadyDetailVisit:
    """取得详情页并完成初次 guard，交回一次性的后续读取 capability。

    初次判读走 `_settle_detail_page`：刚打开的弹窗上「还没渲染出来」不算无法验证，
    第一判读照旧先发生，读不到可靠文档才进就绪窗口等待——这是本 seam 的责任，
    两条取得路径（点击弹窗、逐店补采导航）都从这里过。

    主动停顿（ADR-0038）的两步也在这条共享 seam 上，只此一处持有：**取得之前**问一次
    （配额到点就停在这里，请求还没发出）、**adapter 真的交回页面之后**记一次。记账点放在
    取得之后，所以「点了没打开」与「取得时报错」都不占配额，而 guard 判出来的 deny 页、
    以及在 deny 页上越界抛出的那一次都算——配额量的是打到详情接口的请求。

    `round_id` 与 `offer_id` 用来组「命中拦截/介入/未知页时留一份原始页」的闭包（ADR-0057）：
    本 seam 只把闭包塞进 `ReadyDetailVisit` 与 deny / 未知页出口，**判据层（guard）不认识磁盘**。
    `offer_id` 可以是字符串或返回字符串的无参函数——点击路径点开之后才拿得到编号，所以按值取
    而不是按引用捕获；编号缺失（`None`）时这一路不留证，采集照常。
    """
    if pacing is not None:
        pacing.before_detail_visit(shop_key=shop_key)
    try:
        opened = acquire()
    except BROWSER_IO_ERRORS as exc:
        return ReadFailedVisit(exc, detail.Observation.read_failed(exc))

    if opened is None:
        return NotOpenedVisit()
    if not isinstance(opened, OpenedDetail):
        raise TypeError(f"详情 adapter 必须交回 OpenedDetail，收到 {type(opened)!r}")

    if pacing is not None:
        pacing.detail_visit_opened(shop_key=shop_key)

    resolved: str | None = None
    resolved_done = False

    def identity() -> str | None:
        """这次的存档身份：调用方给的编号（可按值取——点击路径点开后才拿得到）。只解析一次。"""
        nonlocal resolved, resolved_done
        if not resolved_done:
            resolved = _resolve_identity(offer_id)
            resolved_done = True
        return resolved

    intervention_state = {"evidence": None}

    def archive_deny(html: str) -> raw_pages.RawPageReference | None:
        key = identity()
        if not html or key is None or round_id is None:
            return None
        return raw_pages.reference(cfg, raw_pages.save_detail_page(cfg, round_id, key, html))

    def archive_intervention(page, vtype: str, criterion: str | None = None):
        key = identity()
        if key is None or round_id is None:
            return None
        html = _read_raw_html(page)
        if not html:
            return None
        reference = raw_pages.reference(cfg, raw_pages.save_intervention_page(
            cfg, round_id, key, vtype, html))
        intervention_state["evidence"] = reference
        return reference

    def unknown_identity() -> str | None:
        """未知页的存档身份：真实编号优先；页面已重定向时从冻结的 target_url 取。"""
        key = identity()
        if key is not None and key.isdigit():
            return key
        return _target_offer_id(opened.target_url) or key

    def archive_unknown(page, exc: PageEvidenceUnavailable, stage: str, first=None):
        _archive_unknown(
            cfg=cfg, round_id=round_id, identity=unknown_identity, raw_identity=identity,
            emit=emit, page=page, exc=exc, stage=stage, target_url=opened.target_url,
            first=first)

    try:
        settled = _settle_detail_page(
            opened, cfg, emit=emit, deny_tracker=deny_tracker, shop_key=shop_key,
            on_intervention=archive_intervention, on_page_unknown=archive_unknown)
    except (ShopDenyExceeded, RoundDenyExceeded) as exc:
        _archive_threshold_deny(archive_deny, opened.page, exc)
        raise
    except BROWSER_IO_ERRORS as exc:
        return ReadFailedVisit(exc, detail.Observation.read_failed(exc))
    if isinstance(settled, UnavailableVisit):
        return settled
    if settled:
        html = _read_raw_html(opened.page)
        return DeniedVisit(html, _archive(archive_deny, html))
    return ReadyDetailVisit(
        _page=opened.page, _cfg=cfg, _emit=emit, _deny_tracker=deny_tracker,
        _shop_key=shop_key, _target_url=opened.target_url,
        evidence=intervention_state["evidence"],
        _on_intervention=archive_intervention, _archive_deny=archive_deny,
        _on_page_unknown=archive_unknown,
        _intervention_state=intervention_state,
    )


def _resolve_identity(value):
    """`offer_id` 实参可以是字符串或返回字符串的无参函数（点击路径点开后才拿得到编号）。"""
    return value() if callable(value) else value


def _archive_threshold_deny(archive_deny, page, exc) -> None:
    """触发店铺/整轮阈值的 deny 也要留证：它恰是「赔掉一家店 / 中止整轮」的那一页（ADR-0057）。

    两处出口（初次判读与可读等待）共用这一份，异常由调用方原样上抛。
    """
    exc.evidence = _archive(archive_deny, _read_raw_html(page))


def _archive(archive_deny, html: str) -> raw_pages.RawPageReference | None:
    """调用调用方给的 deny 留证闭包；没给、html 为空或写盘失败都只记日志、不影响控制流。"""
    if archive_deny is None or not html:
        return None
    try:
        return archive_deny(html)
    except Exception:
        log.debug("deny 存档失败，忽略", exc_info=True)
        return None


def _read_raw_html(page) -> str:
    try:
        return page.content()
    except BROWSER_IO_ERRORS:
        return ""
