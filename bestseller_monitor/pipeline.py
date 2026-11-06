"""轮次调度：榜单 → 详情。"""
from __future__ import annotations

import logging
import os
import random
import sys
from collections import defaultdict
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Callable

from . import (browser_proc, browser_pw, crawler_identity, click_listing, dedupe, detail, detail_visit, elapsed, plan_step, shop_progress,
               rounds, single_instance, stop_request, weekly_plan)
from .guard import DenyTracker, RoundDenyExceeded, ShopDenyExceeded, emit_deny_cooldown
from .config import Config, Shop, load_shops
from .db import (
    Database,
    connect,
    utcnow,
    cst_date,
    DayBoundaryReached,
    DetailBudgetExhausted,
    DAY_BOUNDARY_NOTE,
    DETAIL_BUDGET_NOTE,
)
from .delay import Humanizer
from .pacing import Pacing
from .guard import IdentityVerificationTimeout, RoundPauseRequired
from .rounds import Round, RoundRequest, ShopScope, TerminalReason
from .stop_request import StopRequested
from .listing import ListingLoadFailed, save_raw_listing_page

log = logging.getLogger(__name__)

# 用户按暂停打断某家店时，这家店的失败原因。人工介入超时另有文案，不许混用（ADR-0009）。
PAUSE_BY_USER_NOTE = "用户在界面暂停，本店未完成"

class StopScope(str, Enum):
    """这个停止影响谁：整轮，还是只跳过这家店。"""

    ROUND = "round"   # 整轮的停止：该店记为未完成并上抛
    SHOP = "shop"     # 只跳过这家店：该店记为未完成，接着跑下一家


@dataclass(frozen=True)
class StopOutcome:
    """一个停止异常该怎么收尾（ADR-0009）。

    文案与分类放在一起：谁抛出这个异常，谁就该知道「本店怎么记、轮次写不写终态、
    给操作者看哪一句」。模板里的 `{exc}` / `{note}` / `{round_id}` 由收尾处替换。
    """

    round_end: TerminalReason | None = None   # 轮次终态；None = 保持进行中（可续跑）
    round_note: str = ""      # 写终态时的说明
    shop_note: str = ""       # 该店本轮未完成的备注
    notice: str = ""          # 给操作者看的那一句
    log_line: str = ""        # 日志那一行
    ladder_log: str = ""      # 单店阶梯额外要记的那一行（多数异常不需要）
    log_level: int = logging.INFO
    scope: StopScope = StopScope.ROUND
    cool_down: bool = False   # 该店收尾后、换下一家店之前整轮降温一段（ADR-0054）


# 「这个异常代表哪种停止」只有这一处定义；两套阶梯都查它。
# 查法是「自己 → 父类」（见 stop_outcome）：登记了父类就等于登记了它的子类，
# 而子类自己登记的条目优先——RoundDenyExceeded 继承 RoundPauseRequired，
# 两者各占一行，谁也不遮谁，也就不再需要靠 except 的先后顺序来保证。
_STOP_OUTCOMES: dict[type, StopOutcome] = {
    StopRequested: StopOutcome(
        shop_note=PAUSE_BY_USER_NOTE,
        log_line="收到界面暂停请求：本轮停在检查点，已抓取数据已保留。",
        notice="本轮已按界面请求暂停，已抓取数据已保留；请在原界面等待收尾完成后，点击「继续」。",
    ),
    RoundDenyExceeded: StopOutcome(
        round_end=TerminalReason.DENY_EXCEEDED,
        round_note="本轮因整轮 deny 超过阈值而意外中止：{exc}；已抓取数据已保留，不可续跑",
        shop_note="整轮 deny 超过阈值：{exc}",
        ladder_log="整轮 deny 超过阈值，中止本轮：{exc}",
        log_line="本轮意外中止：{note}",
        notice="{note}，请启动新的抓取轮次。",
        log_level=logging.ERROR,
    ),
    DayBoundaryReached: StopOutcome(
        round_end=TerminalReason.DAY_BOUNDARY,
        round_note=DAY_BOUNDARY_NOTE,
        shop_note=DAY_BOUNDARY_NOTE,
        log_line="轮次 #{round_id}：{note}",
        notice="{note}。",
        log_level=logging.WARNING,
    ),
    DetailBudgetExhausted: StopOutcome(
        round_end=TerminalReason.DETAIL_BUDGET_EXHAUSTED,
        round_note=DETAIL_BUDGET_NOTE,
        shop_note=DETAIL_BUDGET_NOTE,
        log_line="轮次 #{round_id}：{note}",
        notice="{note}。",
        log_level=logging.WARNING,
    ),
    IdentityVerificationTimeout: StopOutcome(
        round_end=TerminalReason.IDENTITY_VERIFICATION_TIMEOUT,
        round_note="身份验证等待超时，本轮已自动中止，已保存数据保留，不可续跑",
        shop_note="身份验证等待超时，本店未完成",
        log_line="轮次 #{round_id}：{note}",
        notice="{note}；安全收尾完成后可明确开始新轮。",
        log_level=logging.ERROR,
    ),
    RoundPauseRequired: StopOutcome(
        shop_note="人工介入未完成：{exc}",
        log_line="本轮采集已停止；停止原因：{exc}。",
        notice="本轮采集已停止；停止原因：{exc}；同日、同范围重新运行可续跑尚未结束的本轮；跨天请开始新轮。",
        log_level=logging.ERROR,
    ),
    ShopDenyExceeded: StopOutcome(
        shop_note="deny 超过阈值，这家店本轮到此为止：{exc}",
        scope=StopScope.SHOP,
        cool_down=True,
    ),
}

# 单店那条阶梯要认得的全部：跳过单店那种也在内。
STOP_WITH_OUTCOME = tuple(_STOP_OUTCOMES)


def stop_outcome(exc: BaseException, *, gui_entry: bool = False) -> StopOutcome:
    """查这个异常该怎么收尾：先看它自己，再沿继承链找最近的登记项。

    `InterventionTimeout` 就是靠这条落进「人工介入未完成」——它继承
    `RoundPauseRequired`，不必单独登记。
    """
    for cls in type(exc).__mro__:
        outcome = _STOP_OUTCOMES.get(cls)
        if outcome is not None:
            if isinstance(exc, StopRequested) and exc.kind != stop_request.PAUSE:
                return replace(outcome, shop_note="{exc}",
                               log_line="本轮采集已停止；停止原因：{exc}。",
                               notice="本轮采集已停止；停止原因：{exc}；已抓取数据已保留。")
            if cls is RoundPauseRequired and gui_entry:
                return replace(outcome, notice=("采集已停止，本轮未正常结束；停止原因：{exc}；"
                                                "请确认中止并完成收尾后，再开始新轮。"))
            return outcome
    raise KeyError(f"没有登记这个停止异常：{type(exc).__name__}")


def round_shops(db: Database, round_id: int, cfg: Config) -> list[Shop]:
    """轮次自身的店铺范围，作为本次处理的店铺列表。

    续跑不得增删店铺，所以范围永远取自轮次：配置里已经没有的店铺照样按轮次
    记录的名称与地址跑完，配置只用来补翻页上限这类运行时参数。
    """
    configured: dict[str, Shop] = {}
    shop_csv = getattr(cfg, "shop_csv", None)
    if shop_csv:
        configured = {shop.key: shop for shop in load_shops(
            shop_csv, allow_empty=getattr(cfg, "local_trial", False))}
    shops: list[Shop] = []
    for scope in rounds.scope_shops(db, round_id):
        known = configured.get(scope.key)
        # A changed configured shop is not the original snapshot's navigation.
        if known is not None and known.url != scope.url:
            known = None
        shops.append(Shop(
            key=scope.key,
            name=scope.name,
            url=scope.url,
            home_url=known.home_url if known else None,
            offer_list_url=known.offer_list_url if known else None,
            pages=known.pages if known else None,
        ))
    return shops


def requested_round_shops(cfg: Config, limit_keys: set[str] | None = None, *,
                          week: str | None = None, free: bool = False) -> list[Shop]:
    """本次调用要用的店铺范围。

    limit_keys 给出时是明确的范围请求（命令行 `--limit-shops` 或界面勾选）：
    与今天进行中的轮次不一致就由 open() 拒绝。
    为 None 表示「开始或续跑」：今天已有进行中的轮次就按轮次自身的范围续跑，
    否则取**本周落库计划**里归本机的店（不再从 active 全取，spec §6）；本周还没有
    落库计划（开轮前的准备没做成）就没有可采的店，返回空——默认拒绝开轮由入口定。
    `free=True` 是逃生口放行的自由采集（拉不到计划库、本地也没有本周计划）：这时候
    范围回到本机清单里启用的店（spec §6 降级表那一行，记账见 `plan_step.record_deviations`）。
    `week` 由调用方给（开轮前的准备刚算出的那个）：不给才按今天的北京日期现算，
    免得跨夜时两处各算一周。

    两个读法都经 `plan_step.stored_plan` / `visible_shops`：界面陈列与这里读的是
    同一份落库计划，谁都不解析计划文件。
    """
    conn = connect(cfg.db_file)
    try:
        db = Database(conn)
        plan = plan_step.stored_plan(db, week or weekly_plan.week_label())
        if limit_keys is not None:
            return [shop for shop in plan_step.visible_shops(cfg, plan)
                    if shop.key in limit_keys]
        active = rounds.active_round(db, cst_date())
        if active is not None:
            return round_shops(db, active.id, cfg)
        if plan is None:
            return plan_step.visible_shops(cfg, plan) if free else []
        mine = set(plan.machine_keys(cfg.machine_id))
        return [shop for shop in plan_step.visible_shops(cfg, plan) if shop.key in mine]
    finally:
        conn.close()


def _pending_detail_offers(db: Database, round_id: int, cfg: Config,
                           shop_key: str | None = None):
    rows = list(db.pending_offers(round_id, cfg.max_attempts_per_page, shop_key=shop_key))
    if not cfg.shuffle_within_shop:
        return rows
    grouped: dict[str, list] = defaultdict(list)
    for row in rows:
        grouped[row["shop_key"]].append(row)
    out = []
    for shop_rows in grouped.values():
        random.shuffle(shop_rows)
        out.extend(shop_rows)
    return out


def _record_listing_failure(
    db: Database, cfg: Config, round_id: int, shop: Shop, exc: ListingLoadFailed,
) -> None:
    raw_path = save_raw_listing_page(cfg, round_id, shop.key, exc.html) if exc.html else ""
    note = f"榜单失败：{exc}；原始页面：{raw_path}"
    db.mark_listing_failure(round_id, shop.key, note)
    log.warning("店铺 %s 榜单失败，保留待续跑：%s", shop.key, note)


def _record_incomplete_listing(db: Database, round_id: int, shop: Shop, note: str) -> None:
    """店铺尝试过但没拿到完整榜单：记失败态与原因，已发现的商品原样保留。"""
    db.mark_listing_failure(round_id, shop.key, note)
    log.warning("店铺 %s 榜单未完成（已发现商品保留）：%s", shop.key, note)


class CrawlerAlreadyRunning(RuntimeError):
    """已有采集进程在跑：同一时刻至多一个，由会话锁保证（见 single_instance）。"""


def run_round(cfg: Config, shops: list[Shop], *, deviations=(),
              elapsed_clock: Callable[[], float] | None = None,
              new_intent: rounds.NewRoundIntent | None = None,
              resume_intent: rounds.ResumeRoundIntent | None = None) -> None:
    """开始或续跑一轮。

    shops 是本次调用请求的店铺范围：今天已有进行中的轮次时范围必须一致，否则
    open() 拒绝；跨日则由 open() 先给旧轮按跨天中止收尾再新建。真正交给驱动的
    处理列表永远取自轮次自身，续跑不会因为配置变化而增删店铺。
    GUI 的 new_intent 则只允许新建：取得采集锁后复核日期、完整范围与轮次高水位，
    未结束轮或预检事实变化都拒绝，不沿用普通 CLI 的续跑/跨天新建规则。

    `deviations` 是这次范围相对本周计划的偏离（越权 / 计划外，判定与文案见
    `plan_step.plan_deviations`）：轮次打开后写进轮次备注与本机计划外账——空元组
    就是不偏离（多数情况，什么都不写）。

    「同一时刻至多一个采集进程」在这里守着：界面与命令行共用同一把会话锁，
    抢不到的那一方抛 CrawlerAlreadyRunning，不建轮次、不写快照（命令行入口在读配置
    时会顺手同步一次 shops 表，那不是采集数据）。
    """
    if new_intent is not None and resume_intent is not None:
        raise ScopeMismatch("新建与继续意图不能同时使用")
    lock = single_instance.acquire(single_instance.CRAWLER_LOCK)
    if lock is None:
        raise CrawlerAlreadyRunning(
            "已有采集进程在运行：同一时刻只能跑一轮，等它结束或在界面里中止它。"
        )
    try:
        _run_round_locked(cfg, shops, deviations, elapsed_clock=elapsed_clock,
                          new_intent=new_intent, resume_intent=resume_intent)
    finally:
        lock.release()


def _run_round_locked(cfg: Config, shops: list[Shop], deviations=(), *,
                      elapsed_clock: Callable[[], float] | None = None,
                      new_intent: rounds.NewRoundIntent | None = None,
                      resume_intent: rounds.ResumeRoundIntent | None = None) -> None:
    """拿到采集锁之后真正干活的部分。"""
    from .dedicated_browser import verify_gui_settings
    verify_gui_settings(cfg)
    cfg.ensure_dirs()
    conn = connect(cfg.db_file)
    db = Database(conn)
    started_at: str | None = None
    opened = None
    initializing = True
    try:
        request = RoundRequest(
            run_date=cst_date(),
            shops=tuple(ShopScope(shop.key, shop.url, shop.name) for shop in shops),
        )
        if resume_intent is not None:
            opened = rounds.open_resume(db, request, resume_intent, now=utcnow())
        elif new_intent is not None:
            opened = rounds.open_new(db, request, new_intent)
        else:
            opened = rounds.open(db, request)
        round_id = opened.round.id
        # 放行并上报（spec §6）：越权/计划外的店在轮次打开后立刻留痕（备注 + 本机账）。
        plan_step.record_deviations(db, opened.round, cfg.machine_id, deviations)
        # 身份行只给界面看「谁在跑」；是不是真的还有进程在跑以会话锁为准。
        started_at = db.record_crawler_process(
            pid=os.getpid(), round_id=round_id, note=_command_note(),
            process_os_started=browser_proc.process_creation_proof(os.getpid()),
            browser_state="NOT_STARTED" if cfg.start_browser else "BORROWED",
            browser_port=cfg.attach_port if not cfg.start_browser else None)
        # 长睡眠的切片问的就是这一句：轮次还允许干活吗（ADR-0009）。
        log.info(
            "%s轮次 #%s（%s，%s 家店）",
            "新建" if opened.created else "续跑", round_id, request.run_date,
            len(opened.round.shop_keys),
        )
        if opened.superseded:
            stale = "、".join(f"#{row.id}" for row in opened.superseded)
            note = f"上一轮（{stale}）已跨天，按跨天中止收尾；本轮新建 #{round_id}"
            log.warning("%s", note)
            print(f"\n>>> {note}。\n")
        work_shops = round_shops(db, round_id, cfg)

        # 采集驱动只有一条；别的值在配置加载处就被拦住（ADR-0010），这里不再有分支。
        segment = elapsed.begin(conn, round_id, process_started=started_at,
                                new_round=opened.created, clock=elapsed_clock)

        def check_execution():
            segment.tick()
            rounds.ensure_workable(db, round_id, utcnow())

        stop_request.install(check_execution)
        try:
            initializing = False
            resume_options = ({"resume_intent": resume_intent}
                              if resume_intent is not None else {})
            _run_pwcdp_round(db, cfg, round_id, work_shops,
                             on_execution_end=segment.settle,
                             explicit_new=new_intent is not None,
                             **resume_options)
        finally:
            _settle_execution(segment.settle)
        _finalize_round(db, cfg, opened.round)
    except STOP_WITH_OUTCOME as exc:
        # 停止这一族在这里统一收尾：分类与文案都来自 _STOP_OUTCOMES。
        outcome = stop_outcome(exc, gui_entry=(new_intent is not None or resume_intent is not None))
        note = outcome.round_note.format(exc=exc)
        fields = {"exc": exc, "note": note, "round_id": round_id}
        if outcome.round_end is None:
            # 保持可续跑：数据保留，轮次不写终态。
            db.event_logger(round_id)("collection_interrupted", kind="run", note=str(exc))
            log.log(outcome.log_level, outcome.log_line.format(**fields))
            print(f"\n>>> {outcome.notice.format(**fields)}\n")
        else:
            settled = rounds.finish_if_open(db, opened.round, outcome.round_end, note=note)
            if settled.reason is outcome.round_end:
                log.log(outcome.log_level, outcome.log_line.format(**fields))
                print(f"\n>>> {outcome.notice.format(**fields)}\n")
            else:
                _report_late_stop(settled, outcome.round_end)
    except Exception as exc:
        if new_intent is not None and opened is not None and initializing:
            rounds.finish_if_open(db, opened.round, TerminalReason.STARTUP_FAILED,
                                  note=f"采集初始化失败，未进入采集：{exc}")
        raise  # Collection failures after initialization retain their real semantics.
    finally:
        stop_request.uninstall()
        identity = db.crawler_process()
        cleanup_complete = identity is None or crawler_identity.browser_cleanup_complete(identity["browser_state"])
        if started_at is not None and cleanup_complete:
            db.clear_crawler_process(target_pid=os.getpid(), target_started_at=started_at)
            # Only clean facts published by this invocation.
            db.clear_stop_request(target_pid=os.getpid(), target_started_at=started_at)
        conn.close()


def _command_note() -> str:
    """身份行里的命令行摘要：跨会话看见它时，能认出这是谁起的进程。"""
    return " ".join([Path(sys.argv[0]).name, *sys.argv[1:]])[:200]


def _report_late_stop(settled: Round, reason: TerminalReason) -> None:
    """这一轮早就被别处收掉了：如实说，别把本次的停止原因当成它的原因。

    典型情形：命令行起的采集还在跑，用户在界面里把那一轮人工中止了；采集进程要到
    下一个检查点才停下，那时它以为自己是「跨天中止」，其实这一轮早有终态了。
    """
    log.info("轮次 #%s 已经是 %s，本次的停止原因（%s）不改写它的终态。",
             settled.id, settled.reason.value, reason.value)
    print(f"\n>>> 轮次 #{settled.id} 已经是 {settled.reason.value}，"
          "本次停止不改写它的终态。\n")


def _capture_pending_offers(db: Database, cfg: Config, human: Humanizer, round_id: int,
                            offers, capture) -> int:
    """逐个补采；停止那一族原样抛出，其余异常记为失败后继续。

    兜底失败记录接着本轮的尝试额度编号，初次访问和补采共用同一份额度。
    停止那一族按 `_STOP_OUTCOMES` 的全部登记项放行：注意 `ShopDenyExceeded` 只跳过单店，
    所以它是「放行到这里、由店铺那一层收尾」（候选 04）。

    主动停顿不在这里：它记在详情页真的打开之后，那一处在 `_capture_one_pw` 的观测回调里
    （ADR-0038）——在这里按 offer 记会连「今天采过、页都没开」的那些一起算上。
    """
    processed = 0
    for offer in offers:
        processed += 1
        try:
            capture(offer)
        except STOP_WITH_OUTCOME:
            raise
        except Exception as exc:  # 兜底：异常也记录失败，不中断整轮
            log.exception("详情抓取意外失败：%s", offer["product_url"])
            db.mark_failure(
                round_id, offer["shop_key"], offer["offer_id"],
                dedupe.next_attempt(db, round_id, offer["shop_key"], offer["offer_id"]),
                str(exc),
            )
        if processed % cfg.batch_size == 0:
            human.before_batch_rest()
    return processed


def _finalize_round(db: Database, cfg: Config, run: Round) -> None:
    round_id = run.id
    pending = shop_progress.shops_needing_work(db, round_id, cfg.max_attempts_per_page)
    incomplete = [progress for progress in pending if not progress.listing_complete]
    if incomplete:
        keys = ", ".join(progress.shop_key for progress in incomplete)
        raise RoundPauseRequired(f"榜单阶段未完成：{keys}")
    detail_pending = [progress for progress in pending if progress.listing_complete]
    if detail_pending:
        keys = ", ".join(progress.shop_key for progress in detail_pending)
        raise RoundPauseRequired(f"详情阶段未完成：{keys}")
    tally = db.round_tally(round_id)
    click_fail = tally.click_card_failures        # 点击后未得到商品编号的卡片
    attempted = tally.discovered + click_fail
    failed = tally.failed_offers + click_fail
    fail_rate = failed / attempted if attempted else 0.0
    if attempted and fail_rate > cfg.fail_rate_limit:
        note = (f"失败率 {fail_rate:.1%} 超过阈值 {cfg.fail_rate_limit:.0%}"
                f"（快照失败 {tally.failed_offers}，点击未得商品 {click_fail}），需人工决策")
        settled = rounds.finish_if_open(db, run, TerminalReason.FAIL_RATE_EXCEEDED, note=note)
        if settled.reason is TerminalReason.FAIL_RATE_EXCEEDED:
            log.warning("轮次 #%s：%s", round_id, note)
            print(f"\n>>> {note}。请检查数据库 data/bestseller.db 中的结果后再决定。\n")
        else:
            _report_late_stop(settled, TerminalReason.FAIL_RATE_EXCEEDED)
    else:
        settled = rounds.finish_if_open(db, run, TerminalReason.COMPLETED)
        if settled.reason is TerminalReason.COMPLETED:
            log.info("轮次 #%s 完成（尝试 %s，成功 %s，点击未得商品 %s）",
                     round_id, attempted, tally.handled, click_fail)
        else:
            _report_late_stop(settled, TerminalReason.COMPLETED)
    db.commit()


# ---------- Playwright 连接接管（pw_cdp）路径 ----------

def _settle_execution(callback) -> None:
    """Cleanup must not replace an already classified identity timeout."""
    timeout = isinstance(sys.exc_info()[1], IdentityVerificationTimeout)
    try:
        callback()
    except Exception:
        if not timeout:
            raise
        log.exception("身份验证已超时，时长收尾失败；仍按原超时停止")


def _run_pwcdp_round(db: Database, cfg: Config, round_id: int,
                     shops: list[Shop], started_at: str | None = None, *,
                     on_execution_end: Callable[[], bool] | None = None,
                     explicit_new: bool = False,
                     resume_intent: rounds.ResumeRoundIntent | None = None) -> None:
    def publish(state, port, browser_pid, browser_os_started):
        if started_at is None:
            return False
        return db.publish_browser_state_if_current(
            target_pid=os.getpid(), target_started_at=started_at,
            browser_state=state, browser_port=port, browser_pid=browser_pid,
            browser_os_started=browser_os_started)

    # 先读停机事实，再写本次开始事件，避免新事件把停机时长归零。
    pacing_seed = db.pacing_visits_since_last_pause(
        round_id, idle_reset_sec=cfg.pause_sec[0])
    db.event_logger(round_id)("collection_started", kind="run")
    try:
        if started_at is None:
            row = db.crawler_process()
            started_at = row["started_at"] if row is not None else None
        config_hash = db.record_params(cfg)
        emit = db.event_logger(round_id, config_hash)
        pw, br, page, ctx = browser_pw.open_session(cfg, publish_browser=publish)
    except STOP_WITH_OUTCOME:
        raise  # Preserve explicit stop and intervention semantics.
    except Exception as exc:
        if explicit_new:
            # Retain the failed attempt as a real diagnostic, not an open empty
            # round or a fictional user abort. Browser debt remains independent.
            rounds.finish_if_open(db, rounds.load(db, round_id),
                                  TerminalReason.STARTUP_FAILED,
                                  note=f"采集启动失败，未进入采集：{exc}")
        raise
    identity_timeout = None
    browser_binding = db.crawler_process()
    try:
        # 停顿账本的回读种子必须先于 resume_started 算：那条事件一写，「本轮最后一条
        # 事件」就成了它自己，停机时长会永远算成 0（issue 13）。
        if pacing_seed.idle_reset:
            log.info("距上段已停机 %.0f 分钟（≥ 停顿下限 %.0f 分钟）：停顿配额视为已停过，从 0 重数",
                     (pacing_seed.idle_sec or 0.0) / 60, cfg.pause_sec[0] / 60)
        if resume_intent is not None:
            # Durable execution acknowledgement; unlike diagnostic emit this
            # must commit successfully before consuming GUI pause permission.
            db.append_event(round_id, "resume_started", kind="run", note=resume_intent.attempt)
        _run_listing_pw(db, cfg, round_id, shops, page, emit=emit,
                        pacing_seed=pacing_seed.visits)
    except IdentityVerificationTimeout as exc:
        identity_timeout = exc
        raise
    finally:
        # 采集已结束；浏览器归属清理不再贡献采集段时长。
        # callback 只表达执行结束事件，差值/保存/冻结知识仍属于 elapsed。
        try:
            if on_execution_end is not None:
                _settle_execution(on_execution_end)
        finally:
            try:
                browser_pw.close_session(pw, br, publish_browser=publish)
            except Exception:
                if identity_timeout is None:
                    raise
                # Preserve the classified timeout; cleanup debt is independently
                # visible to the GUI and continues to block a new round.
                publish("UNKNOWN",
                        browser_binding["browser_port"] if browser_binding else cfg.attach_port,
                        browser_binding["browser_pid"] if browser_binding else None,
                        browser_binding["browser_os_started"] if browser_binding else None)
                log.exception("身份验证已超时，浏览器收尾失败；保留收尾门禁")


def _record_shop_stop(db: Database, round_id: int, shop: Shop, exc: BaseException,
                      *, listing_complete: bool) -> bool:
    """Record a classified stop against the stage that actually stopped.

    A detail stop must not downgrade a complete listing.  Listing-stage stops
    retain the existing append-only incomplete-listing semantics.
    """
    outcome = stop_outcome(exc)
    note = outcome.shop_note.format(exc=exc)
    if listing_complete:
        shop_progress.mark_detail_interrupted(db, round_id, shop.key, note)
        log.warning("店铺 %s 详情阶段中断（榜单仍完整）：%s", shop.key, note)
    else:
        _record_incomplete_listing(db, round_id, shop, note)
    if outcome.ladder_log:
        log.log(outcome.log_level, outcome.ladder_log.format(exc=exc))
    return outcome.scope is StopScope.SHOP


def _cool_down_after_shop_skip(human, emit, shop_key: str, *, seconds: float) -> None:
    """跳店后的整轮降温（ADR-0054）：换下一家店之前先把站点侧的火降一降。

    时长与账本同一个 deny 窗口（由账本持有，量纲只写一处）；同样走 `Humanizer.sleep`——
    停止请求、跨天边界、当日截止线都能在分片内打断。事件先写后睡：降温被打断也算
    已发过，续跑靠这条事件不重复触发首次降温。
    """
    log.info("店铺 %s 因 deny 跳店：停 %.0f 分钟再换下一家（ADR-0054）",
             shop_key, seconds / 60)
    emit_deny_cooldown(emit, shop_key, reason="shop_skip", seconds=seconds)
    human.sleep(seconds)


def _deny_window_sec(cfg: Config) -> float:
    """一次 deny 窗口的长度——账本窗口、首次降温与跳店降温共用同一量纲（ADR-0054）。"""
    return float(cfg.deny_window_minutes * 60)


def _run_listing_pw(db: Database, cfg: Config, round_id: int, shops: list[Shop], page,
                    emit=None, deny_tracker=None, pacing_seed=0) -> None:
    done = shop_progress.listing_complete_keys(db, round_id)
    human = Humanizer(cfg)
    # 主动停顿的配额账本也是整轮一个：点击路径与逐店补采共用（ADR-0038）。
    # 种子在续跑入口从事件回读（issue 13）——续跑＝新进程，账本不能从 0 起重数。
    pacing = Pacing(cfg, human, emit=emit, seed=pacing_seed)
    if deny_tracker is None:
        # deny 账本同规（ADR-0054）：窗口内既有 deny 从事件回读、首次降温以事件为记忆；
        # 降温睡的是本阶段这一个可打断的拟人化睡眠。显式传入的账本优先（用例注入）。
        window_sec = _deny_window_sec(cfg)
        deny_state = db.deny_seed(round_id, window_sec)
        if deny_state.hits or deny_state.cooldown_fired:
            log.info("deny 账本接着数：窗口内已有 %s 次 deny；首次降温已发过=%s",
                     len(deny_state.hits), deny_state.cooldown_fired)
        deny_tracker = DenyTracker(window_sec, seed=deny_state.hits,
                                   cooldown_fired=deny_state.cooldown_fired,
                                   emit=emit, cooldown=human.sleep)
    for shop in shops:
        # 每家店开始之前先问轮次：跨天收尾发生在还没动这家店的干净点上。
        rounds.ensure_workable(db, round_id, utcnow())
        listing_complete = shop.key in done
        try:
            if listing_complete:
                log.info("店铺 %s 本轮已完成榜单，跳过列表", shop.key)
            else:
                listing_page = click_listing.PlaywrightListing(page, shop, cfg, human,
                                                               round_id=round_id)
                offers, pages_read = click_listing.crawl_store_by_click(
                    listing_page, shop, cfg, human, db=db, round_id=round_id, emit=emit,
                    deny_tracker=deny_tracker, pacing=pacing,
                )
                log.info("店铺 %s 榜单：%s 个商品（%s 页）",
                         shop.key, len(offers), pages_read)
                db.save_shop_offers(round_id, shop.key, shop.url, shop.name,
                                    offers, pages_read)
                listing_complete = True
            # 补采也在这一层收尾：补采命中 deny 到阈值时同样是「这家店到此为止」。
            _retry_shop_pending_pw(db, cfg, round_id, shop, page, human, emit=emit,
                                   deny_tracker=deny_tracker, pacing=pacing)
        except STOP_WITH_OUTCOME as exc:
            # 停止只影响实际所在阶段；完整榜单不能被详情停止覆盖。
            if not _record_shop_stop(db, round_id, shop, exc,
                                     listing_complete=listing_complete):
                raise
            if stop_outcome(exc).cool_down:
                _cool_down_after_shop_skip(human, emit, shop.key,
                                           seconds=deny_tracker.window_sec)
            continue
        except ListingLoadFailed as exc:
            _record_listing_failure(db, cfg, round_id, shop, exc)
            continue
    log.info("榜单阶段完成")


def _retry_shop_pending_pw(db: Database, cfg: Config, round_id: int, shop: Shop, page,
                           human: Humanizer, emit=None, deny_tracker=None, pacing=None) -> None:
    """某店榜单保存完成后，立即补抓该店本轮尚未成功的商品，再进入下一家店。

    `deny_tracker` 是整轮那一个（与点击路径共用）：补采命中 deny 也计入店铺/整轮阈值
    （候选 04）。`pacing` 同理——它是整轮那一份主动停顿配额（ADR-0038），跟着
    `_capture_one_pw` 走，记在详情页真的打开之后。
    """
    offers = _pending_detail_offers(db, round_id, cfg, shop_key=shop.key)
    if not offers:
        shop_progress.mark_detail_complete(db, round_id, shop.key)
        return
    shop_progress.mark_detail_started(db, round_id, shop.key)
    log.info("店铺 %s 榜单完成后立即补抓 %s 个失败商品", shop.key, len(offers))
    _capture_pending_offers(
        db, cfg, human, round_id, offers,
        lambda offer: _capture_one_pw(db, cfg, human, round_id, offer, page, emit=emit,
                                      deny_tracker=deny_tracker, pacing=pacing),
    )
    if not list(db.pending_offers(round_id, cfg.max_attempts_per_page, shop_key=shop.key)):
        shop_progress.mark_detail_complete(db, round_id, shop.key)


def _capture_one_pw(db: Database, cfg: Config, human: Humanizer, round_id: int, offer, page,
                    emit=None, deny_tracker=None, pacing=None) -> None:
    """逐店补采一个商品：共享详情访问交回验证后的当前观测。

    编号在取观测前就已知，所以「今天采过就不打开页面、额度用尽就不进详情」这条省事的路
    在这里成立（候选 02 / ADR-0013）；访问顺序由 `detail_visit` 统一，规则仍在
    `detail.capture_observation`。补采命中的 deny 与点击路径共用一个账目（候选 04）。

    主动停顿（ADR-0038）跟着 `pacing` 传进共享 seam（`begin_detail_visit`），记在页面真的
    到手之后：上面那条省事的路根本不走观测回调，也就一次都不占配额——这正是它该有的样子。
    """
    def emit_detail(event: str, **kw: object) -> None:
        if emit is not None:
            emit(event, shop_key=offer["shop_key"], **kw)

    def observe() -> detail.Observation:
        """补采的详情访问：adapter 只导航，访问 module 负责当前页面的读取。"""
        visit = detail_visit.begin_detail_visit(
            lambda: browser_pw.navigate_detail(
                page, offer["product_url"], emit=emit_detail),
            cfg, emit=emit_detail, deny_tracker=deny_tracker,
            shop_key=offer["shop_key"], pacing=pacing,
            round_id=round_id, offer_id=offer["offer_id"],
        )
        if isinstance(visit, detail_visit.NotOpenedVisit):
            raise RuntimeError("逐店补采的导航 adapter 不应返回 NotOpenedVisit")
        if isinstance(visit, detail_visit.ReadFailedVisit):
            return visit.observation
        if isinstance(visit, detail_visit.UnavailableVisit):
            # 详情页不可用（404/wrongpage）：按普通失败观测交给尝试额度，不当未知页停轮。
            log.warning("店铺 %s 商品 %s 补采命中详情页不可用（%s）",
                        offer["shop_key"], offer["offer_id"], visit.criterion)
            return visit.observe(offer["product_url"])
        if isinstance(visit, detail_visit.DeniedVisit):
            log.warning("店铺 %s 商品 %s 补采命中 deny 页", offer["shop_key"],
                        offer["offer_id"])
            return detail.Observation.denied(visit.raw_html, visit.evidence)
        observation = visit.observe(offer["product_url"])
        if isinstance(observation, detail_visit.DeniedVisit):
            log.warning("店铺 %s 商品 %s 补采等待中命中 deny 页", offer["shop_key"],
                        offer["offer_id"])
            return detail.Observation.denied(observation.raw_html, observation.evidence)
        if observation.ok:
            emit_detail("detail_parse", phase="detail",
                        note=f"sku_count={observation.sku_count}")
        return observation

    def on_attempt_failed(note: str) -> None:
        emit_detail("detail_fail", offer_id=offer["offer_id"], phase="detail", note=note)

    detail.capture_observation(
        db, cfg, human, round_id,
        detail.DetailTarget(
            shop_key=offer["shop_key"], shop_url=offer["shop_url"],
            shop_name=offer["shop_name"], product_url=offer["product_url"],
            slot_key=offer["offer_id"], list_title=offer["list_title"],
            offer_id=offer["offer_id"],
        ),
        observe, on_attempt_failed=on_attempt_failed)
