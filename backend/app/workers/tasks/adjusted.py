"""台股還原權值回填 — 把 FinMind 官方還原價寫入 stock_prices.adjusted_close。

來源：finmind-platform 的 `bronze.taiwan_stock_price_adj`（含息 back-adjust，最新日錨定＝raw；
權威、零數學風險）。目的：讓 statistics/backtest 的報酬用「含息還原價」計算，除息跳空
不再被誤當虧損（除息旺季 BUY 命中率不再被系統性低估）。

設計：
- 讀本地一次（date >= 我方 stock_prices 最小日），Python 依 stock_id 分組，逐標的用
  `unnest` 成對陣列做批次 UPDATE（只改 adjusted_close 有變動的列，冪等）。
- 上游湖落後時改以 FinMind API 補尾段（見 `_extend_from_api`）；API 失敗則整個任務失敗、
  不寫入，避免以過期湖值蓋掉已重算的歷史。
- 還原價會隨新除權息「回溯重算歷史」→ 本任務排程每日重跑，保持 adjusted_close 最新。
- 指數（TAIEX/TPEX）、權證、美股在 adj 表無對應 → 該欄維持 NULL，下游 COALESCE 退回 close。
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


# 錨點比對容差：還原價最多 6 位小數，未發生還原事件時兩邊應相同（僅容許尾差）
ANCHOR_TOLERANCE = Decimal("0.001")


def _new_engine_sm():
    engine = make_worker_engine(settings.postgres_dsn_rw, name="adjusted")
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@celery_app.task(
    name="app.workers.tasks.adjusted.sync_adjusted_close_tw",
    # 上游湖落後時需向 API 補尾段＋重抓除權息標的（2 秒 1 次，約 170 次請求）
    soft_time_limit=1500,
    time_limit=1800,
    max_retries=0,
)
def sync_adjusted_close_tw(since: str | None = None) -> dict[str, Any]:
    """台股 stock_prices.adjusted_close 回填/更新（every-day 排程 + 一次性 backfill）。

    Args:
        since: 只回填該日（含）之後；None＝我方 stock_prices 最小日（全回填）。
    """
    since_d = date.fromisoformat(since) if since else None
    return asyncio.run(_async_sync_adjusted_close(since_d))


async def _extend_from_api(
    by_sym: dict[str, tuple[list, list]],
    our_syms: set[str],
    lake_last: date,
    tail_days: list[date],
    since: date,
) -> int:
    """就地把 by_sym 補到最新交易日，回傳補齊的標的數。

    還原價是「向後還原」：除權息/分割後整段歷史會重算，直接在舊序列後面接新值會造成假跳空
    （0053 一拆八：181.6 → 22.7）。故以 lake_last 當天為錨：
    - 兩邊錨值一致 → 期間無還原事件，直接接上尾段；
    - 不一致或缺錨 → 向 API 重抓整段取代；重抓失敗則該檔本輪不動（保留 DB 既有的一致序列）。
    """
    from app.data_sources.tw.finmind_source import FinMindSource

    api = FinMindSource(settings)
    anchor = {s: c for s, _, c in await api.fetch_adjusted_close(day=lake_last)}
    tail: dict[str, tuple[list, list]] = defaultdict(lambda: ([], []))
    for day in tail_days:
        for sym, d, close in await api.fetch_adjusted_close(day=day):
            if sym in our_syms:
                tail[sym][0].append(d)
                tail[sym][1].append(close)

    filled = 0
    failed: list[str] = []
    for sym, (dates, closes) in tail.items():
        old_dates, old_closes = by_sym.get(sym, ([], []))
        lake_close = next(
            (c for d, c in zip(old_dates, old_closes, strict=True) if d == lake_last), None
        )
        api_close = anchor.get(sym)
        if (
            lake_close is not None
            and api_close is not None
            and abs(Decimal(str(lake_close)) - api_close) <= ANCHOR_TOLERANCE
        ):
            by_sym[sym] = (old_dates + dates, old_closes + closes)
        else:
            try:
                full = await api.fetch_adjusted_close(symbol=sym, start=since)
            except AppError:
                full = []
            if not full:
                failed.append(sym)
                by_sym.pop(sym, None)
                continue
            by_sym[sym] = ([d for _, d, _ in full], [c for _, _, c in full])
        filled += 1
    if failed:
        logger.warning("adjusted_close.rebase_failed count=%d sample=%s", len(failed), failed[:10])
    return filled


async def _async_sync_adjusted_close(since: date | None) -> dict[str, Any]:
    if not settings.FINMIND_LOCAL_ENABLED or not settings.FINMIND_LOCAL_PASSWORD:
        logger.warning("adjusted_close.skip finmind_local 未啟用")
        return {"skipped": "finmind_local_disabled"}

    from app.data_sources.tw.finmind_local_source import FinMindLocalSource

    fm = FinMindLocalSource(settings)
    engine, sm = _new_engine_sm()
    try:
        # 我方台股標的 + 起始日
        async with sm() as s:
            our_syms = set(
                (
                    await s.execute(
                        # 原為 SELECT DISTINCT ... FROM stock_prices：全表掃描會撞 statement_timeout
                        text("SELECT symbol FROM stock_list WHERE market IN ('TWSE', 'TPEX')")
                    )
                )
                .scalars()
                .all()
            )
            if since is None:
                since = await s.scalar(text("SELECT min(date) FROM stock_prices"))
        if since is None or not our_syms:
            return {"skipped": "no_local_prices"}

        # 本地還原價（一次撈；只保留我方有的標的）
        adj_rows = await fm._query(
            "SELECT stock_id, date, close FROM bronze.taiwan_stock_price_adj WHERE date >= $1",
            since,
        )
        by_sym: dict[str, tuple[list, list]] = defaultdict(lambda: ([], []))
        for r in adj_rows:
            sid = r["stock_id"]
            if sid in our_syms and r["close"] is not None:
                by_sym[sid][0].append(r["date"])
                by_sym[sid][1].append(r["close"])

        # 本地庫落後時，以 FinMind API 補「湖最新日之後」的還原價
        api_filled = 0
        lake_last = max((r["date"] for r in adj_rows), default=None)
        if lake_last is not None:
            async with sm() as s:
                tail_days = list(
                    (
                        await s.execute(
                            text(
                                "SELECT date FROM stock_prices WHERE symbol = 'TAIEX' "
                                "AND date > :last ORDER BY date"
                            ),
                            {"last": lake_last},
                        )
                    ).scalars()
                )
            if tail_days:
                api_filled = await _extend_from_api(by_sym, our_syms, lake_last, tail_days, since)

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
            for sym, (dates, adjs) in by_sym.items():
                res = await s.execute(upd, {"sym": sym, "dates": dates, "adjs": adjs})
                updated += res.rowcount or 0
            await s.commit()

        logger.info(
            "adjusted_close.done since=%s symbols=%d updated_rows=%d api_filled=%d",
            since,
            len(by_sym),
            updated,
            api_filled,
        )
        return {
            "since": str(since),
            "symbols": len(by_sym),
            "updated_rows": updated,
            "api_filled": api_filled,
        }
    finally:
        await engine.dispose()
