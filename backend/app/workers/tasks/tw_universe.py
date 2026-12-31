"""台股名單維護與官方核對。

- sync_stock_list_tw：每日依 FinMind 股票總表新增上市櫃、更新轉板、停用下市。
  2026-12-28 發現名單自建置後從未更新：67 檔新上市完全沒有資料，且沒有任何檢查會發現。
- verify_tw_official：逐個交易日以官方盤後表核對價量、法人、融資券；不符就重抓。
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import redis.asyncio as redis_async
from celery.utils.log import get_task_logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.database import make_worker_engine
from app.core.errors import AppError
from app.core.http_client import get_async_client, request_with_retry
from app.core.redis_client import RedisDB
from app.services.tw_official_check import SQL, TABLES, compare, parse
from app.workers.celery_app import celery_app
from app.workers.quota_retry import run_or_wait

logger = get_task_logger(__name__)

_TASKS = "app.workers.tasks"
Send = Callable[[str, list[Any], dict[str, Any], int], Any]

# ─────────── 名單 ───────────

#: 總表含指數與彙總列，不是可交易標的
NOT_STOCKS = frozenset({"Index", "大盤", "所有證券"})
#: 同一檔有多個產業別時，較不具體者排後面
VAGUE_INDUSTRY = frozenset({"電子工業", "化學生技醫療", "創新板股票", "創新版股票", "其他"})
MARKETS = {"twse": "TWSE", "tpex": "TPEX"}
#: 未出現在總表最新日超過此天數才視為下市（短暫漏列不處理）
DELIST_AFTER = timedelta(days=14)
MIN_LISTED = 2000
MAX_DEACTIVATE = 60
HISTORY_DAYS = 1860


def current_listing(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """總表 → {代號: {market, name, industry, last}}；轉板者取最新一筆的市場。"""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        day = str(r.get("date") or "")
        symbol = str(r.get("stock_id") or "")
        category = r.get("industry_category")
        if (
            not re.fullmatch(r"\d{4}-\d\d-\d\d", day)
            or not re.fullmatch(r"\d{4,6}[A-Z]?", symbol)
            or category in NOT_STOCKS
        ):
            continue
        rank = (day, category not in VAGUE_INDUSTRY)
        if symbol in out and out[symbol]["rank"] >= rank:
            continue
        out[symbol] = {
            "rank": rank,
            "last": date.fromisoformat(day),
            "market": MARKETS.get(str(r.get("type"))),  # 興櫃 → None
            "name": r.get("stock_name") or symbol,
            "industry": category,
        }
    return out


async def _sync_stock_list(session: AsyncSession, rows: list[dict[str, Any]]) -> dict[str, Any]:
    listing = current_listing(rows)
    newest = max((v["last"] for v in listing.values()), default=None)
    listed = {k: v for k, v in listing.items() if v["last"] == newest and v["market"] is not None}
    if len(listed) < MIN_LISTED:
        raise RuntimeError(f"股票總表只有 {len(listed)} 檔，疑似不完整，不更新名單")

    current = {
        r.symbol: r
        for r in await session.execute(
            text(
                "SELECT l.symbol, l.market, l.name, l.is_active, EXISTS ("
                " SELECT 1 FROM stock_prices p WHERE p.symbol = l.symbol AND p.date >= ("
                "  SELECT max(date) FROM stock_prices WHERE symbol = 'TAIEX') - CAST(:d AS integer)) AS trading "
                "FROM stock_list l WHERE l.market IN ('TWSE', 'TPEX')"
            ),
            {"d": DELIST_AFTER.days},
        )
    }
    added = [s for s in listed if s not in current or not current[s].is_active]
    moved = [
        s
        for s, v in listed.items()
        if s in current and current[s].is_active and current[s].market != v["market"]
    ]
    gone = [
        s
        for s, r in current.items()
        if r.is_active
        # 存託憑證在總表的日期停在 2024-12、特別股代號（2887Z1）不合一般格式，兩者都還在交易
        # → 近期仍有行情者一律不停用（以最新行情日回推，長期關機後亦成立）
        and not r.trading
        and s not in listed
        and (s not in listing or listing[s]["last"] < newest - DELIST_AFTER)
    ]
    if len(gone) > MAX_DEACTIVATE:
        raise RuntimeError(f"將停用 {len(gone)} 檔，超過安全上限，不更新名單")
    for s in added:
        v = listed[s]
        await session.execute(
            text(
                "INSERT INTO stock_list (symbol, market, name, industry, is_active) "
                "VALUES (:s, :m, :n, :i, true) ON CONFLICT (symbol) DO UPDATE SET "
                "market = :m, name = :n, industry = COALESCE(stock_list.industry, :i), "
                "is_active = true, updated_at = now()"
            ),
            {"s": s, "m": v["market"], "n": v["name"], "i": v["industry"]},
        )
    for s in moved:
        await session.execute(
            text("UPDATE stock_list SET market = :m, updated_at = now() WHERE symbol = :s"),
            {"s": s, "m": listed[s]["market"]},
        )
    if gone:
        await session.execute(
            text(
                "UPDATE stock_list SET is_active = false, updated_at = now() WHERE symbol = ANY(:s)"
            ),
            {"s": gone},
        )
    await session.commit()
    return {
        "listed": len(listed),
        "added": {s: listed[s]["market"] for s in added},
        "moved": moved,
        "deactivated": gone,
    }


def _send(task: str, args: list[Any], kwargs: dict[str, Any], countdown: int) -> None:
    celery_app.send_task(f"{_TASKS}.{task}", args=args, kwargs=kwargs, countdown=countdown)


def _send_history(added: dict[str, str], send: Send = _send) -> None:
    """新標的的歷史日K、季報、公司資料、月營收；法人/融資券/還原價由各自的全市場任務補。"""
    for i, (symbol, market) in enumerate(added.items()):
        wait = i * 6
        send("tw_universe.backfill_new_symbol", [symbol, market], {}, wait)
        send("financial.sync_quarterly_financial_one", [symbol, market], {}, wait)
        send("financial.sync_company_info_one", [symbol], {}, wait)
        send("financial.sync_monthly_revenue_one", [symbol], {}, wait)
    if added:
        send("financial.sync_institutional_bulk_tw", [], {"days_back": 60}, 60)
        send("financial.sync_margin_bulk_tw", [], {"days_back": 60}, 120)
        send("financial.derive_monthly_revenue_growth_tw", [], {}, 1800)


@celery_app.task(
    name="app.workers.tasks.tw_universe.sync_stock_list_tw",
    soft_time_limit=240,
    time_limit=300,
    max_retries=0,
)
def sync_stock_list_tw() -> dict[str, Any]:
    """更新台股名單；新增者自動補歷史資料。"""
    return asyncio.run(_run_stock_list())


async def _run_stock_list() -> dict[str, Any]:
    from app.data_sources.tw.finmind_source import FinMindSource

    rows = await FinMindSource(settings)._call(dataset="TaiwanStockInfo")
    engine = make_worker_engine(settings.postgres_dsn_rw, name="tw_universe")
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            result = await _sync_stock_list(session, rows)
    finally:
        await engine.dispose()
    _send_history(result["added"])
    logger.info("stock_list.done %s", result)
    return result


@celery_app.task(
    name="app.workers.tasks.tw_universe.backfill_new_symbol",
    autoretry_for=(AppError,),
    retry_backoff=30,
    max_retries=3,
    soft_time_limit=240,
    time_limit=300,
)
def backfill_new_symbol(symbol: str, market: str) -> dict[str, Any]:
    """新標的的完整日K 歷史（FinMind 1 次請求）。

    不走一般的多來源合併：上市前本來就沒有資料，會被當成「未涵蓋」而退到官方站逐日抓 5 年
    （實測單檔 10 分鐘，並擋住整個佇列）。
    """
    return run_or_wait(_backfill(symbol, market))


async def _backfill(symbol: str, market: str) -> dict[str, Any]:
    from app.data_sources.tw.finmind_source import FinMindSource
    from app.repos.ohlcv_repo import OHLCVRepository

    end = datetime.now(UTC).date()
    df = await FinMindSource(settings).fetch_ohlcv(symbol, end - timedelta(days=HISTORY_DAYS), end)
    rows = [r | {"symbol": symbol} for r in df.to_dict(orient="records")]
    engine = make_worker_engine(settings.postgres_dsn_rw, name="tw_backfill")
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            written = await OHLCVRepository(session).upsert_many(
                rows, source="finmind", commit=True
            )
    finally:
        await engine.dispose()
    return {"symbol": symbol, "market": market, "written": written}


# ─────────── 官方核對 ───────────

VERIFY_LOOKBACK_DAYS = 45
#: 融資融券約 21:00 公布
VERIFY_DUE = time(22, 30)
MAX_DAYS_PER_RUN = 4
MAX_RESYNC = 3
#: 官方網站的禮貌間隔
REQUEST_GAP_SECONDS = 4
#: 缺檔超過此比例屬「還沒抓齊」，由 self_heal 回補後再核對
NOT_READY_RATIO = 0.02
VERIFIED_KEY = "official:verified"
#: 官方網站連續幾次（每小時一次）連不上才通報；偶發的 428/逾時下一輪自然恢復
MAX_FETCH_FAILS = 6
FETCH_FAIL_KEY = "official:fetch_fails"

RESYNC = {
    "prices": "sync_ohlcv.sync_ohlcv_bulk_tw",
    "institutional": "financial.sync_institutional_bulk_tw",
    "margin": "financial.sync_margin_bulk_tw",
}


async def _fetch(url: str) -> dict[str, Any]:
    async with get_async_client(name="tw_official") as client:
        resp = await request_with_retry(
            client, "GET", url, source_name="tw_official", raise_on_4xx=False
        )
    await asyncio.sleep(REQUEST_GAP_SECONDS)
    if resp.status_code != 200:
        raise ValueError(f"官方回應 {resp.status_code}")
    return dict(resp.json())


async def check_day(
    session: AsyncSession, day: date, fetch: Callable[[str], Any] = _fetch
) -> dict[str, dict[str, Any]]:
    """單日六張表的核對結果。"""
    active = {
        r.symbol
        for r in await session.execute(
            text("SELECT symbol FROM stock_list WHERE is_active AND market IN ('TWSE', 'TPEX')")
        )
    }
    out: dict[str, dict[str, Any]] = {}
    for dataset, sql in SQL.items():
        ours = {
            r[0]: tuple(None if v is None else +v for v in r[1:])
            for r in await session.execute(text(sql), {"d": day})
        }
        total = {"matched": 0, "mismatched": [], "missing": []}
        for spec in (t for t in TABLES if t.dataset == dataset):
            result = compare(parse(spec, await fetch(spec.url_for(day)), day), ours, active)
            total["matched"] += result.matched
            total["mismatched"] += result.mismatched
            total["missing"] += result.missing
        out[dataset] = total
    await session.commit()
    return out


@celery_app.task(
    name="app.workers.tasks.tw_universe.verify_tw_official",
    soft_time_limit=540,
    time_limit=600,
    max_retries=0,
)
def verify_tw_official() -> dict[str, Any]:
    """核對尚未確認的交易日（新到舊，每次最多 4 天）。"""
    return asyncio.run(_run_verify())


async def _run_verify(
    now: datetime | None = None,
    check: Callable[[AsyncSession, date], Any] = check_day,
    send: Send = _send,
) -> dict[str, Any]:
    from app.workers.tasks.self_heal import TAIPEI

    now = now or datetime.now(TAIPEI)
    engine = make_worker_engine(settings.postgres_dsn_rw, name="tw_verify")
    client = redis_async.Redis.from_url(
        settings.redis_url(db=RedisDB.CACHE), decode_responses=True, socket_timeout=5.0
    )
    report: dict[str, Any] = {"verified": [], "waiting": [], "resync": {}}
    errors: list[str] = []
    resync: dict[str, int] = {}  # 任務 → 最大回補天數；多天不符合併成一次重抓

    def collect(task: str, _args: list[Any], kwargs: dict[str, Any], _wait: int) -> None:
        resync[task] = max(resync.get(task, 0), kwargs["days_back"])

    try:
        done = set(await client.hkeys(VERIFIED_KEY))
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            days = (
                await session.execute(
                    text(
                        "SELECT date FROM trading_calendar WHERE market = 'TW' "
                        "AND date >= :since ORDER BY date DESC"
                    ),
                    {"since": now.date() - timedelta(days=VERIFY_LOOKBACK_DAYS)},
                )
            ).scalars()
            todo = [
                d
                for d in days
                if str(d) not in done and datetime.combine(d, VERIFY_DUE, tzinfo=now.tzinfo) <= now
            ][:MAX_DAYS_PER_RUN]
            await session.commit()
            for day in todo:
                try:
                    result = await check(session, day)
                except Exception as exc:
                    # 官方網站異常不可影響資料；停手留待下一輪，持續失敗才通報
                    fails = await client.incr(FETCH_FAIL_KEY)
                    report["fetch_failed"] = f"{day} {exc}"
                    if fails >= MAX_FETCH_FAILS:
                        errors.append(f"連續 {fails} 次無法核對：{day} {exc}")
                    break
                await client.delete(FETCH_FAIL_KEY)
                await _settle(client, day, result, now, collect, report, errors)
        for task, days_back in resync.items():
            send(task, [], {"days_back": days_back}, 0)
    finally:
        await client.aclose()
        await engine.dispose()
    logger.info("tw_official.done %s", report)
    if errors:
        # 同一天只通報一次
        name = f"official:reported:{now.date()}"
        fresh = redis_async.Redis.from_url(settings.redis_url(db=RedisDB.CACHE))
        try:
            first = await fresh.set(name, "1", nx=True, ex=86400)
        finally:
            await fresh.aclose()
        if first:
            raise RuntimeError("官方核對未通過：" + "；".join(errors)[:1500])
        report["errors"] = errors
    return report


async def _settle(
    client: Any,
    day: date,
    result: dict[str, dict[str, Any]],
    now: datetime,
    send: Send,
    report: dict[str, Any],
    errors: list[str],
) -> None:
    """依單日結果：確認、等待回補、或重抓。"""
    # 少量缺檔且已隔天 → 直接重抓；當天、或大半沒資料（剛開機）→ 由 self_heal 整批回補後再核對
    limit = NOT_READY_RATIO if (now.date() - day).days <= 1 else 0.5
    if any(
        len(r["missing"]) > limit * (r["matched"] + len(r["missing"]) or 1) for r in result.values()
    ):
        report["waiting"].append(str(day))
        return
    bad = {k: r for k, r in result.items() if r["mismatched"] or r["missing"]}
    if not bad:
        summary = {k: r["matched"] for k, r in result.items()}
        await client.hset(VERIFIED_KEY, str(day), json.dumps(summary | {"at": now.isoformat()}))
        report["verified"].append(str(day))
        return
    detail = {
        k: {"mismatched": r["mismatched"][:10], "missing": r["missing"][:10]}
        for k, r in bad.items()
    }
    tries = f"official:resync:{day}"
    n = await client.incr(tries)
    await client.expire(tries, 7 * 86400)
    if n > MAX_RESYNC:
        errors.append(f"{day} 重抓 {MAX_RESYNC} 次仍與官方不符 {detail}")
        return
    for dataset in bad:
        send(RESYNC[dataset], [], {"days_back": (now.date() - day).days + 1}, 0)
    report["resync"][str(day)] = detail
    logger.warning("tw_official.mismatch %s %s", day, detail)


__all__ = ["check_day", "current_listing", "sync_stock_list_tw", "verify_tw_official"]
