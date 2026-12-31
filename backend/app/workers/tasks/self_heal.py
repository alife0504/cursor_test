"""資料自動補洞 — 每 10 分鐘逐日檢查各資料集，缺哪天就自動補哪天。

背景：主機會關機（2026-12-07 ~ 12-23 連續 16 天）。各排程只回抓固定 3~10 天，停機超過該天數
就會留下永久缺口，而「最新日期」的新鮮度檢查在恢復更新後立刻轉綠，看不見中間的洞。

做法：以「應有資料的日子」逐日比對筆數，低於近期中位數的一定比例視為缺漏，回補天數動態放大到
最早的缺漏日。同步任務皆為冪等 upsert，重複執行無副作用。
- 沒有外網時不動作，不消耗嘗試次數（剛開機網路常未就緒）。
- 同一資料集 1 小時內只派一次；同一個缺漏日每天最多嘗試 3 次，隔天繼續試。
  美股假日沒有日曆可比，試 3 次仍無資料即視為休市，7 天後才再確認。
- 任何排程任務「該跑而沒成功」（季報、公司資料等非逐日資料）也會補跑，見 _heal_missed_schedules。
- 台股資料（含新聞）試滿仍缺 → 任務失敗進 DLQ，讓人看得到。
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

import redis.asyncio as redis_async
from celery.schedules import crontab
from celery.utils.log import get_task_logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.database import make_worker_engine
from app.core.redis_client import RedisDB
from app.workers.celery_app import celery_app
from app.workers.last_success import OK_PREFIX, SENT_PREFIX, scheduled_tasks

logger = get_task_logger(__name__)

TAIPEI = ZoneInfo("Asia/Taipei")
LOOKBACK_DAYS = 60
#: 略短於 1 小時：每 10 分鐘檢查一次，剛好 3600 秒會差幾秒錯過而多等一輪
COOLDOWN_SECONDS = 3500
MAX_ATTEMPTS = 3
ATTEMPT_TTL_SECONDS = 86400
HOLIDAY_TTL_SECONDS = 7 * 86400
REPORT_TTL_SECONDS = 90 * 86400
#: 排程時間過後多久仍沒成功才算漏跑；也是上次派送後的等待時間
MISSED_GRACE = timedelta(hours=2)
#: 選股指標的行情計算窗（metrics_service rsi_days=40）與最長執行時間
METRICS_WINDOW_DAYS = 40
METRICS_RUNTIME = timedelta(minutes=30)
#: 任一可連即視為有外網
PROBE_HOSTS = ("api.finmindtrade.com", "www.sec.gov")

_TASKS = "app.workers.tasks"
#: 補跑範圍：資料同步任務（不含清理、稽核與本任務）
_DATA_TASKS = tuple(
    f"{_TASKS}.{m}." for m in ("sync_ohlcv", "adjusted", "financial", "news_ingest", "tw_universe")
)


_CALENDAR_TASK = f"{_TASKS}.sync_ohlcv.sync_trading_calendar_tw"
#: 以日K為輸入的任務：日K補齊前不補跑（由 tw_adjusted / tw_metrics 的檢查接手）
_NEEDS_PRICES = (
    f"{_TASKS}.financial.sync_stock_metrics_tw",
    f"{_TASKS}.adjusted.sync_adjusted_close_tw",
)


@dataclass(frozen=True)
class DailyDataset:
    key: str
    task: str
    #: 回傳 (日期, 筆數)，參數 :since
    sql: str
    #: "tw"=台股交易日曆、"weekday"=週一至五、"every"=每天
    calendar: str
    #: 資料日之後第幾天的幾點（台北）應已到齊；須晚於正常排程，避免搶跑
    due_days: int
    due_time: time
    #: 筆數每日極穩定（2026 年第四季日K 2360~2366）；七成門檻會漏掉「少了半個上櫃」
    min_ratio: float = 0.98
    #: 回補天數的參數名
    arg: str = "days_back"
    #: 這些資料集還在補時先不派（只更新既有列的任務若先跑完，後到的列就漏掉）
    after: tuple[str, ...] = ()


DATASETS: tuple[DailyDataset, ...] = (
    DailyDataset(
        "tw_prices",
        f"{_TASKS}.sync_ohlcv.sync_ohlcv_bulk_tw",
        "SELECT date, count(*) FROM stock_prices WHERE date >= :since AND symbol ~ '^[0-9]' "
        "GROUP BY 1",
        "tw",
        0,
        time(18, 0),
    ),
    DailyDataset(
        "tw_index",
        f"{_TASKS}.sync_ohlcv.sync_index_tw",
        "SELECT date, count(*) FROM stock_prices WHERE date >= :since "
        "AND symbol IN ('TAIEX','TPEX') GROUP BY 1",
        "tw",
        0,
        time(18, 0),
        1.0,
    ),
    DailyDataset(
        "tw_adjusted",
        f"{_TASKS}.adjusted.sync_adjusted_close_tw",
        "SELECT date, count(*) FROM stock_prices WHERE date >= :since AND symbol ~ '^[0-9]' "
        "AND adjusted_close IS NOT NULL GROUP BY 1",
        "tw",
        0,
        time(20, 0),
        arg="recent_days",
        after=("tw_prices", "tw_index"),
    ),
    DailyDataset(
        "tw_institutional",
        f"{_TASKS}.financial.sync_institutional_bulk_tw",
        "SELECT date, count(*) FROM institutional_trading WHERE date >= :since GROUP BY 1",
        "tw",
        0,
        time(19, 0),
        # 只含當日有法人進出者，本來就有數個百分點波動
        0.93,
    ),
    DailyDataset(
        "tw_margin",
        f"{_TASKS}.financial.sync_margin_bulk_tw",
        "SELECT date, count(*) FROM margin_trading WHERE date >= :since GROUP BY 1",
        "tw",
        1,
        time(0, 30),
    ),
    DailyDataset(
        "tw_news",
        f"{_TASKS}.news_ingest.ingest_tw_news_bulk",
        "SELECT (published_at AT TIME ZONE 'Asia/Taipei')::date, count(*) FROM news_metadata "
        "WHERE published_at >= :since AND market = 'TWSE' GROUP BY 1",
        "every",
        1,
        time(6, 0),
        # 假日新聞量約平日一成
        0.05,
    ),
    DailyDataset(
        "us_prices",
        f"{_TASKS}.sync_ohlcv.sync_ohlcv_us_all",
        "SELECT p.date, count(*) FROM stock_prices p JOIN stock_list l USING (symbol) "
        "WHERE p.date >= :since AND l.market IN ('NASDAQ','NYSE','AMEX') GROUP BY 1",
        "weekday",
        1,
        time(9, 0),
    ),
)


def expected_days(ds: DailyDataset, tw_days: Iterable[date], now: datetime) -> list[date]:
    """到 now 為止應該已有資料的日子（舊到新）。"""
    today = now.date()
    if ds.calendar == "tw":
        days = sorted(tw_days)
    else:
        days = [today - timedelta(days=i) for i in range(LOOKBACK_DAYS, -1, -1)]
        if ds.calendar == "weekday":
            days = [d for d in days if d.weekday() < 5]
    return [
        d
        for d in days
        if datetime.combine(d + timedelta(days=ds.due_days), ds.due_time, tzinfo=now.tzinfo) <= now
    ]


def find_missing(expected: list[date], counts: dict[date, int], min_ratio: float) -> list[date]:
    """筆數明顯低於中位數的日子。整段完全沒資料時全部視為缺漏。"""
    present = [counts[d] for d in expected if counts.get(d)]
    floor = median(present) * min_ratio if present else 1
    return [d for d in expected if counts.get(d, 0) < floor]


def expected_revenue_month(today: date) -> tuple[int, int]:
    """應已到齊的最新月營收月份：每月 10 日公告、11 日起同步 → 12 日起要有上個月。"""
    back = 1 if today.day >= 12 else 2
    index = today.year * 12 + today.month - 1 - back
    return index // 12, index % 12 + 1


class _Ledger:
    """補洞嘗試紀錄（Redis）。"""

    def __init__(self, client: redis_async.Redis) -> None:
        self.r = client

    async def attempts(self, key: str, day: date) -> int:
        return int(await self.r.get(f"selfheal:try:{key}:{day}") or 0)

    async def acquire(self, key: str) -> bool:
        """冷卻中回 False。"""
        return bool(await self.r.set(f"selfheal:cool:{key}", "1", nx=True, ex=COOLDOWN_SECONDS))

    async def record(self, key: str, days: Iterable[date], ttl: int = ATTEMPT_TTL_SECONDS) -> None:
        for d in days:
            name = f"selfheal:try:{key}:{d}"
            await self.r.incr(name)
            await self.r.expire(name, ttl)

    async def first_report(self, key: str, day: date) -> bool:
        """同一缺漏只回報一次，避免每小時重複進 DLQ。"""
        name = f"selfheal:gaveup:{key}:{day}"
        return bool(await self.r.set(name, "1", nx=True, ex=REPORT_TTL_SECONDS))

    async def last_run(self, task: str, now: datetime) -> tuple[datetime, datetime | None]:
        """(最後成功, 最後派送)。從未記錄過成功者以現在起算。"""
        await self.r.set(OK_PREFIX + task, now.isoformat(), nx=True)
        ok, sent = await self.r.mget(OK_PREFIX + task, SENT_PREFIX + task)
        return datetime.fromisoformat(ok), datetime.fromisoformat(sent) if sent else None


Send = Callable[[str, dict[str, Any]], Any]


async def _heal_daily(
    session: AsyncSession, ledger: _Ledger, send: Send, now: datetime
) -> tuple[dict[str, Any], list[str]]:
    since = now.date() - timedelta(days=LOOKBACK_DAYS)
    tw_days = list(
        (
            await session.execute(
                text("SELECT date FROM trading_calendar WHERE market = 'TW' AND date >= :since"),
                {"since": since},
            )
        ).scalars()
    )
    report: dict[str, Any] = {}
    gave_up: list[str] = []
    healing: set[str] = set()
    for ds in DATASETS:
        rows = (await session.execute(text(ds.sql), {"since": since})).all()
        missing = find_missing(
            expected_days(ds, tw_days, now), {r[0]: int(r[1]) for r in rows}, ds.min_ratio
        )
        todo = []
        for d in missing:
            if await ledger.attempts(ds.key, d) < MAX_ATTEMPTS:
                todo.append(d)
            elif ds.calendar != "weekday" and await ledger.first_report(ds.key, d):
                gave_up.append(f"{ds.key} {d}")
        if not todo:
            continue
        healing.add(ds.key)
        if healing & set(ds.after) or not await ledger.acquire(ds.key):
            continue
        days_back = (now.date() - min(todo)).days + 1
        send(ds.task, {ds.arg: days_back})
        ttl = HOLIDAY_TTL_SECONDS if ds.calendar == "weekday" else ATTEMPT_TTL_SECONDS
        await ledger.record(ds.key, todo, ttl)
        report[ds.key] = {"missing": [str(d) for d in todo], ds.arg: days_back}
    # 仍有缺漏但本輪未派（冷卻中或等前置資料）→ 寫明，空白結果才代表真的沒有缺漏
    if pending := sorted(healing - report.keys()):
        report["pending"] = pending
    return report, gave_up


def _last_weekday(now: datetime) -> date:
    day = now.date() if now.time() >= time(16, 0) else now.date() - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


async def _calendar_unknown(session: AsyncSession, ledger: _Ledger, now: datetime) -> bool:
    """日曆落後且近期沒有成功同步過 → 還看不出日K缺哪些天。

    只看日期會把連假（日曆本來就沒有新日子）誤判成落後，春節期間會一直等下去。
    """
    newest = await session.scalar(
        text("SELECT max(date) FROM trading_calendar WHERE market = 'TW'")
    )
    if newest and newest >= _last_weekday(now):
        return False
    ok = await ledger.r.get(OK_PREFIX + _CALENDAR_TASK)
    return not ok or now - datetime.fromisoformat(ok) > timedelta(hours=12)


async def _metrics_outdated(session: AsyncSession, ledger: _Ledger, now: datetime) -> bool:
    """選股指標算完之後，計算窗內又補進日K → RSI 等數值是用不完整的序列算的。"""
    ok = await ledger.r.get(f"{OK_PREFIX}{_TASKS}.financial.sync_stock_metrics_tw")
    if not ok:
        return False
    last_day = now.date() if now.time() >= time(23, 0) else now.date() - timedelta(days=1)
    newest = await session.scalar(
        text(
            "SELECT max(ingested_at) FROM stock_prices "
            "WHERE date BETWEEN :since AND :until AND symbol ~ '^[0-9]'"
        ),
        {"since": now.date() - timedelta(days=METRICS_WINDOW_DAYS), "until": last_day},
    )
    # 成功時間是「結束」時間；扣掉執行時間，避免把同時進行的補寫當成已納入
    return bool(newest and newest > datetime.fromisoformat(ok) - METRICS_RUNTIME)


async def _heal_snapshots(
    session: AsyncSession, ledger: _Ledger, send: Send, now: datetime, prices_ready: bool
) -> dict[str, Any]:
    """非逐日資料：交易日曆、選股指標、月營收、美股新聞。"""
    row = (
        await session.execute(
            text(
                "SELECT (SELECT max(date) FROM trading_calendar WHERE market = 'TW'),"
                " (SELECT max(date) FROM stock_prices WHERE symbol = 'TAIEX'),"
                " (SELECT max(as_of_date) FROM stock_metrics),"
                " (SELECT max(published_at) FROM news_metadata WHERE market = 'NASDAQ')"
            )
        )
    ).one()
    calendar_day, price_day, metrics_day, us_news_at = row
    jobs: list[tuple[str, str]] = []

    if calendar_day is None or calendar_day < _last_weekday(now):
        jobs.append(("tw_calendar", _CALENDAR_TASK))

    metrics_due = price_day and datetime.combine(price_day, time(23, 0), tzinfo=now.tzinfo) <= now
    if prices_ready and (
        (metrics_due and (metrics_day is None or metrics_day < price_day))
        or await _metrics_outdated(session, ledger, now)
    ):
        jobs.append(("tw_metrics", f"{_TASKS}.financial.sync_stock_metrics_tw"))

    if us_news_at is None or now - us_news_at > timedelta(hours=12):
        jobs.append(("us_news", f"{_TASKS}.news_ingest.ingest_us_news"))

    year, month = expected_revenue_month(now.date())
    counts = {
        r[0]: int(r[1])
        for r in await session.execute(
            text(
                "SELECT year * 12 + month, count(*) FROM monthly_revenue "
                "WHERE year * 12 + month >= :since GROUP BY 1"
            ),
            {"since": year * 12 + month - 1},
        )
    }
    if counts.get(year * 12 + month, 0) < 0.7 * counts.get(year * 12 + month - 1, 1):
        jobs.append(("tw_revenue", f"{_TASKS}.financial.sync_monthly_revenue_bulk_tw"))

    report: dict[str, Any] = {}
    for key, task in jobs:
        if await ledger.acquire(key):
            send(task, {})
            report[key] = "dispatched"
        else:
            report.setdefault("pending", []).append(key)
    return report


def is_missed(schedule: crontab, last_ok: datetime, now: datetime) -> bool:
    """last_ok 之後是否有一次排程時間已過 MISSED_GRACE。"""
    shifted = copy.copy(schedule)
    shifted.nowfun = lambda: now - MISSED_GRACE
    # crontab 以傳入時間自身的時區判斷星期幾 → 必須先轉台北
    return bool(shifted.is_due(last_ok.astimezone(TAIPEI)).is_due)


async def _heal_missed_schedules(
    ledger: _Ledger, send: Send, now: datetime, prices_ready: bool = True
) -> list[str]:
    """補跑「排程時間已過、卻沒有成功」的任務。"""
    out: list[str] = []
    for task, schedule in scheduled_tasks().items():
        if not task.startswith(_DATA_TASKS):
            continue
        if not prices_ready and task in _NEEDS_PRICES:
            continue
        ok, sent = await ledger.last_run(task, now)
        if not is_missed(schedule, ok, now) or (sent and now - sent < MISSED_GRACE):
            continue
        key = f"sched:{task}"
        if await ledger.attempts(key, now.date()) >= MAX_ATTEMPTS:
            continue
        send(task, {})
        await ledger.record(key, [now.date()])
        out.append(task.rsplit(".", 1)[-1])
    return out


#: 主機忙碌、斷線造成的失敗；程式錯誤與「補不齊／核對不符」不在此列，必須留給人看
TRANSIENT_ERRORS = (
    "SoftTimeLimitExceeded",
    "TimeLimitExceeded",
    "WorkerLostError",
    "DBAPIError",
    "InterfaceError",
    "OperationalError",
    "TimeoutError",
    "ConnectionError",
    "ExternalServiceError",
    "RateLimitError",
)


async def _close_recovered_failures(session: AsyncSession, ledger: _Ledger) -> int:
    """暫時性失敗、且同一排程任務之後已成功 → 自動結案，不再掛著觸發警告。"""
    rows = (
        await session.execute(
            text(
                "SELECT id, task_name, failed_at FROM celery_dead_letters "
                "WHERE NOT resolved AND exception_type = ANY(:kinds) "
                "AND COALESCE(args::text, '[]') IN ('[]', 'null')"
            ),
            {"kinds": list(TRANSIENT_ERRORS)},
        )
    ).all()
    recovered = []
    for r in rows:
        ok = await ledger.r.get(OK_PREFIX + r.task_name)
        if ok and datetime.fromisoformat(ok) > r.failed_at:
            recovered.append(r.id)
    if recovered:
        await session.execute(
            text(
                "UPDATE celery_dead_letters SET resolved = true, resolved_at = now(), "
                "resolution_notes = '暫時性失敗，之後同一任務已成功（自動結案）' "
                "WHERE id = ANY(:ids)"
            ),
            {"ids": recovered},
        )
        await session.commit()
    return len(recovered)


async def _online() -> bool:
    for host in PROBE_HOSTS:
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, 443), 8)
        except (OSError, TimeoutError):
            continue
        writer.close()
        return True
    return False


def _send(task: str, kwargs: dict[str, Any]) -> None:
    celery_app.send_task(task, kwargs=kwargs)


async def run_self_heal(now: datetime | None = None, send: Send = _send) -> dict[str, Any]:
    now = now or datetime.now(TAIPEI)
    if not await _online():
        logger.warning("self_heal.offline 無外網，下一輪再檢查")
        return {"offline": True}
    engine = make_worker_engine(settings.postgres_dsn_rw, name="self_heal")
    client = redis_async.Redis.from_url(
        settings.redis_url(db=RedisDB.CACHE), decode_responses=True, socket_timeout=5.0
    )
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            ledger = _Ledger(client)
            report, gave_up = await _heal_daily(session, ledger, send, now)
            busy = {*report, *report.get("pending", [])}
            prices_ready = not busy & {"tw_prices", "tw_index"} and not await _calendar_unknown(
                session, ledger, now
            )
            snapshots = await _heal_snapshots(session, ledger, send, now, prices_ready)
            pending = report.pop("pending", []) + snapshots.pop("pending", [])
            report |= snapshots
            if pending:
                report["pending"] = pending
            if missed := await _heal_missed_schedules(ledger, send, now, prices_ready):
                report["missed_schedules"] = missed
            if closed := await _close_recovered_failures(session, ledger):
                logger.info("self_heal.closed_recovered count=%d", closed)
    finally:
        await client.aclose()
        await engine.dispose()
    if report:
        logger.warning("self_heal.dispatched %s", report)
    if gave_up:
        raise RuntimeError(f"自動補資料 {MAX_ATTEMPTS} 次仍缺：{', '.join(gave_up)}")
    return report


@celery_app.task(
    name="app.workers.tasks.self_heal.self_heal_data",
    soft_time_limit=240,
    time_limit=300,
    max_retries=0,
)
def self_heal_data() -> dict[str, Any]:
    """檢查全部資料集並自動回補缺漏。"""
    return asyncio.run(run_self_heal())


__all__ = ["DATASETS", "DailyDataset", "expected_days", "find_missing", "run_self_heal"]
