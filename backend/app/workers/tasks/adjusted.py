"""台股還原權值回填 — 把 FinMind 官方還原價寫入 stock_prices.adjusted_close。

目的：讓 statistics/backtest 的報酬用「含息還原價」計算，除息跳空不再被誤當虧損。

為什麼只信 FinMind API、不讀 finmind-platform 湖：
還原價是「向後還原」，每次除權息/分割都會重算整段歷史；湖的近月資料是逐日以「當天的基準」寫入，
之後的除權息不會回頭更新，回補又會跳著補 → 同一檔混雜多種基準（2026-12-24 實測：
2026-07-01 有 628 檔與官方不符，前後日期卻都正確）。API 每次回的都是現行基準。

不變式：每檔在 DB 內的 adjusted_close 全段同一基準。每日做法：
1. 近 `recent_days` 個交易日整段以 API 覆寫（每日 1 次請求回全市場）；
2. 視窗之前取數個錨點比對 DB 與 API：一致 → 歷史基準仍正確；不一致（期間發生除權息/分割）、
   或無錨可比（新標的）、或歷史大量空值（剛回補過）→ 該檔整段重抓；
3. 整段重抓失敗的檔本輪完全不寫，保留 DB 既有的一致序列。
指數、權證、美股不在範圍；API 無資料的日子維持 NULL，下游 COALESCE 退回 close。
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any

from celery.utils.log import get_task_logger
from sqlalchemy import Date, Numeric, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.database import make_worker_engine
from app.core.errors import AppError
from app.workers.celery_app import celery_app

logger = get_task_logger(__name__)

# 錨點比對容差：還原價最多 6 位小數，基準相同時兩邊應相同（僅容許尾差）
ANCHOR_TOLERANCE = Decimal("0.001")
# 錨點：視窗前一交易日起往回數的交易日數
ANCHOR_OFFSETS = (0, 60, 250, 750)
# 視窗之前的空值達此數 → 視為剛回補過歷史日K，需整段補還原價
MIN_NULLS_FOR_REFETCH = 60

Series = list[tuple[date, Decimal]]


def _new_engine_sm():
    engine = make_worker_engine(settings.postgres_dsn_rw, name="adjusted")
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@celery_app.task(
    name="app.workers.tasks.adjusted.sync_adjusted_close_tw",
    # API 2 秒 1 次：平日約 40 次請求；除息旺季單日上百檔需整段重抓
    soft_time_limit=3000,
    time_limit=3300,
    max_retries=0,
)
def sync_adjusted_close_tw(recent_days: int = 30) -> dict[str, Any]:
    """台股 stock_prices.adjusted_close 每日更新。

    Args:
        recent_days: 以 API 整段覆寫的近期交易日數；修復舊資料時可加大。
    """
    return asyncio.run(_async_sync_adjusted_close(recent_days))


def _needs_full_refetch(
    sym: str,
    db_anchors: dict[date, dict[str, Decimal]],
    api_anchors: dict[date, dict[str, Decimal]],
) -> bool:
    """歷史基準是否過期（任一錨點不符），或無任何錨點可比。"""
    diffs = [
        abs(Decimal(str(db_anchors[day][sym])) - api_day[sym])
        for day, api_day in api_anchors.items()
        if sym in api_day and sym in db_anchors.get(day, {})
    ]
    return not diffs or any(x > ANCHOR_TOLERANCE for x in diffs)


async def _collect(
    our_syms: set[str],
    db_anchors: dict[date, dict[str, Decimal]],
    window: list[date],
    many_nulls: set[str],
    since: date,
) -> tuple[dict[str, Series], int, list[str]]:
    """向 API 取回要寫入的還原價，回傳（各檔序列, 整段重抓檔數, 重抓失敗清單）。"""
    from app.data_sources.tw.finmind_source import FinMindSource

    api = FinMindSource(settings)
    # 全市場日任一次失敗即拋出 → 整個任務不寫入
    api_anchors = {
        day: {s: c for s, _, c in await api.fetch_adjusted_close(day=day)} for day in db_anchors
    }
    out: dict[str, Series] = defaultdict(list)
    for day in window:
        for sym, d, close in await api.fetch_adjusted_close(day=day):
            if sym in our_syms:
                out[sym].append((d, close))

    # 視窗內沒交易、但歷史基準已變（停牌中的除權息）也要納入
    candidates = set(out) | {s for vals in db_anchors.values() for s in vals if s in our_syms}
    rebased = 0
    failed: list[str] = []
    for sym in sorted(candidates):
        if sym not in many_nulls and not _needs_full_refetch(sym, db_anchors, api_anchors):
            continue
        if sym not in out and not any(sym in a for a in api_anchors.values()):
            continue  # API 完全沒有此檔（如已下市）→ 無從核對，保留既有值
        try:
            full = await api.fetch_adjusted_close(symbol=sym, start=since)
        except AppError:
            full = []
        if not full:
            failed.append(sym)
            out.pop(sym, None)
            continue
        out[sym] = [(d, c) for _, d, c in full]
        rebased += 1
    return dict(out), rebased, failed


async def _async_sync_adjusted_close(recent_days: int = 30) -> dict[str, Any]:
    engine, sm = _new_engine_sm()
    try:
        async with sm() as s:
            our_syms = set(
                (
                    await s.execute(
                        text("SELECT symbol FROM stock_list WHERE market IN ('TWSE', 'TPEX')")
                    )
                ).scalars()
            )
            days = list(
                (
                    await s.execute(
                        text("SELECT date FROM stock_prices WHERE symbol = 'TAIEX' ORDER BY date")
                    )
                ).scalars()
            )
            since = await s.scalar(text("SELECT min(date) FROM stock_prices"))
            if not days or not our_syms or since is None:
                return {"skipped": "no_local_prices"}
            window, older = days[-recent_days:], days[:-recent_days]
            db_anchors: dict[date, dict[str, Decimal]] = {}
            for n in ANCHOR_OFFSETS:
                if n < len(older):
                    day = older[-1 - n]
                    rows = await s.execute(
                        text(
                            "SELECT symbol, adjusted_close FROM stock_prices "
                            "WHERE date = :d AND adjusted_close IS NOT NULL"
                        ),
                        {"d": day},
                    )
                    db_anchors[day] = {r[0]: r[1] for r in rows.all() if r[0] in our_syms}
            many_nulls = set(
                (
                    await s.execute(
                        text(
                            "SELECT symbol FROM stock_prices "
                            "WHERE adjusted_close IS NULL AND date < :d "
                            "GROUP BY symbol HAVING count(*) >= :n"
                        ),
                        {"d": window[0], "n": MIN_NULLS_FOR_REFETCH},
                    )
                ).scalars()
            )

        series, rebased, failed = await _collect(our_syms, db_anchors, window, many_nulls, since)

        # 逐標的 unnest 成對陣列批次 UPDATE（只改有變動的列）
        # 顯式 ARRAY bindparam：避免 SQLAlchemy 把 list 當 IN 展開；asyncpg 正確編碼為 PG 陣列。
        upd = text(
            """
                UPDATE stock_prices sp
                SET adjusted_close = v.adj
                FROM unnest(:dates, :adjs) AS v(dt, adj)
                WHERE sp.symbol = :sym AND sp.date = v.dt
                  AND sp.adjusted_close IS DISTINCT FROM v.adj
                """
        ).bindparams(
            bindparam("dates", type_=ARRAY(Date)),
            bindparam("adjs", type_=ARRAY(Numeric)),
        )
        updated = 0
        async with sm() as s:
            for sym, rows in series.items():
                res = await s.execute(
                    upd, {"sym": sym, "dates": [d for d, _ in rows], "adjs": [c for _, c in rows]}
                )
                updated += res.rowcount or 0
            await s.commit()

        if failed:
            logger.warning(
                "adjusted_close.rebase_failed count=%d sample=%s", len(failed), failed[:10]
            )
        result = {
            "symbols": len(series),
            "updated_rows": updated,
            "rebased": rebased,
            "failed": len(failed),
        }
        logger.info("adjusted_close.done %s", result)
        return result
    finally:
        await engine.dispose()
