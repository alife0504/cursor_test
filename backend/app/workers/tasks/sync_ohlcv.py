"""OHLCV 同步 task — 單股 + fan-out 全市場（PLAN 第 14.7、14.8、14.10 章）。

設計：
- 單股 task `sync_ohlcv_one`：呼叫 DataPipelineService.sync_ohlcv()。
  retry：HTTP 錯誤指數退避 3 次；最終失敗 → task_failure signal → DLQ。
- 全市場 fan-out `sync_ohlcv_tw_all` / `sync_ohlcv_us_all`：
  從 stock_list 撈 active symbols，分批 apply_async（避免 1500 個 task 一次擠進 broker）。

每個 task 在自己的 event loop / async engine 中執行（asyncio.run），
避免跨 task 共用 engine 造成的 "Event loop is closed" 問題。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from celery.utils.log import get_task_logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.database import make_worker_engine
from app.core.errors import AppError
from app.data_sources.base import DataKind
from app.data_sources.tw import get_tw_sources
from app.data_sources.us import get_us_sources
from app.models.stock import StockList
from app.repos.ohlcv_repo import OHLCVRepository
from app.services.data_pipeline_service import DataPipelineService
from app.workers.celery_app import celery_app

logger = get_task_logger(__name__)


# fan-out 一批的大小（避免 1500 個 task 一瞬間塞 broker queue）
TW_BATCH_SIZE = 50
US_BATCH_SIZE = 50
# 批次間 countdown（秒）— 拉開時間避免 rate-limit
BATCH_COUNTDOWN_STEP = 5


def _new_async_engine_and_sessionmaker():
    """每個 task 新建 async engine + sessionmaker（避免跨 event loop 衝突）。"""
    engine = make_worker_engine(settings.postgres_dsn_rw, name="sync_ohlcv")
    return engine, async_sessionmaker(engine, expire_on_commit=False)


# ─────────── 單股 task ───────────


@celery_app.task(
    bind=True,
    name="app.workers.tasks.sync_ohlcv.sync_ohlcv_one",
    autoretry_for=(httpx.HTTPError, httpx.TimeoutException),
    retry_backoff=2,
    retry_backoff_max=60,
    retry_jitter=True,
    max_retries=3,
    soft_time_limit=600,
    time_limit=900,
)
def sync_ohlcv_one(
    self: Any,
    symbol: str,
    market: str,
    days_back: int = 7,
) -> dict[str, Any]:
    """同步單支股票最近 N 天的 OHLCV。

    Args:
        symbol: e.g. "2330" / "AAPL"
        market: "TWSE" / "TPEX" / "NASDAQ" / "NYSE" / "AMEX"
        days_back: 抓最近幾天（default 7，足以涵蓋週末 + 節日）

    Returns:
        {"symbol": ..., "market": ..., "written": int}
    """
    logger.info("sync_ohlcv_one.start symbol=%s market=%s days=%d", symbol, market, days_back)
    return asyncio.run(_async_sync_one(symbol, market, days_back))


async def _async_sync_one(symbol: str, market: str, days_back: int) -> dict[str, Any]:
    end = datetime.now(UTC).date()
    start = end - timedelta(days=days_back)

    # 依 market 選 source group
    sources = get_tw_sources(settings) if market in ("TWSE", "TPEX") else get_us_sources(settings)

    engine, sm = _new_async_engine_and_sessionmaker()
    try:
        async with sm() as session:
            service = DataPipelineService(sources_by_kind=sources, session=session)
            written = await service.sync_ohlcv(symbol, market, start, end)
        logger.info("sync_ohlcv_one.done symbol=%s market=%s written=%d", symbol, market, written)
        return {"symbol": symbol, "market": market, "written": int(written)}
    finally:
        await engine.dispose()


# ─────────── fan-out tasks ───────────


@celery_app.task(
    name="app.workers.tasks.sync_ohlcv.sync_ohlcv_tw_all",
    soft_time_limit=1100,
    time_limit=1200,
)
def sync_ohlcv_tw_all(days_back: int = 7) -> dict[str, Any]:
    """盤後例行：fan-out 對所有 active TW 股票排程 sync_ohlcv_one。

    關機後的補跑（不在盤後時段）改走全市場 bulk：此時各專案同時追進度，2,400 個任務會塞住佇列。
    """
    if datetime.now(ZoneInfo("Asia/Taipei")).hour not in (14, 15):
        return asyncio.run(_async_bulk_tw(days_back))
    return asyncio.run(_async_fan_out_market(["TWSE", "TPEX"], TW_BATCH_SIZE, days_back))


@celery_app.task(
    name="app.workers.tasks.sync_ohlcv.sync_ohlcv_bulk_tw",
    soft_time_limit=1100,
    time_limit=1200,
    max_retries=0,
)
def sync_ohlcv_bulk_tw(days_back: int = 7) -> dict[str, Any]:
    """全市場日K 回補（每日 1 次請求）。"""
    return asyncio.run(_async_bulk_tw(days_back))


async def _async_bulk_tw(days_back: int) -> dict[str, Any]:
    engine, sm = _new_async_engine_and_sessionmaker()
    try:
        async with sm() as session:
            service = DataPipelineService(sources_by_kind={}, session=session)
            return await service.sync_ohlcv_bulk_tw(days_back=days_back)
    finally:
        await engine.dispose()


@celery_app.task(
    name="app.workers.tasks.sync_ohlcv.sync_ohlcv_us_all",
    soft_time_limit=120,
    time_limit=180,
)
def sync_ohlcv_us_all(days_back: int = 7) -> dict[str, Any]:
    """fan-out：對所有 active US 股票排程 sync_ohlcv_one。"""
    return asyncio.run(_async_fan_out_market(["NASDAQ", "NYSE", "AMEX"], US_BATCH_SIZE, days_back))


@celery_app.task(
    name="app.workers.tasks.sync_ohlcv.detect_and_fill_ohlcv_gaps_tw",
    soft_time_limit=1100,
    time_limit=1200,
)
def detect_and_fill_ohlcv_gaps_tw() -> dict[str, Any]:
    """長停機自癒：偵測 stock_prices 相對 trading_calendar 的缺口，超過日更窗(7天)就動態放大回補。

    背景：日更 sync_ohlcv_tw_all 只回抓 7 天；若平台停機 >7 個交易日(長假/停電/硬體/與
    finmind-platform 共用 Docker 的長維護)，中間交易日會留永久缺口、日更永遠碰不到。本任務
    每日盤後跑：比對「最新交易日」與「stock_prices 最新個股資料日」，缺口 >7 天則以
    days_back=缺口+5 觸發一次全市場回補（正常無缺口時 no-op、零成本）。
    """
    return asyncio.run(_async_detect_and_fill_gaps_tw())


async def _async_detect_and_fill_gaps_tw() -> dict[str, Any]:
    from sqlalchemy import text

    engine, sm = _new_async_engine_and_sessionmaker()
    try:
        async with sm() as session:
            latest_price = await session.scalar(
                text("SELECT max(date) FROM stock_prices WHERE symbol ~ '^[0-9]'")
            )
            latest_cal = await session.scalar(
                text("SELECT max(date) FROM trading_calendar WHERE market = 'TW'")
            )
        if latest_price is None or latest_cal is None:
            return {"gap_days": None, "action": "skip_no_data"}
        gap_days = (latest_cal - latest_price).days
        # 缺口在日更窗(7天)內 → 日更會自然補上，不動作
        if gap_days <= 7:
            return {"gap_days": gap_days, "action": "no_gap"}
        # 缺口超過日更窗 → 動態放大回補（+5 天緩衝）。上限 400 天避免異常值觸發過重回補。
        days_back = min(gap_days + 5, 400)
        logger.warning(
            "ohlcv.gap_detected latest_price=%s latest_cal=%s gap_days=%d → backfill days_back=%d",
            latest_price,
            latest_cal,
            gap_days,
            days_back,
        )
        result = await _async_bulk_tw(days_back)
        return {"gap_days": gap_days, "action": "backfilled", "days_back": days_back, **result}
    finally:
        await engine.dispose()


# 大盤指數：我方 symbol → 上游查詢用 data_id。
# FinMind 的櫃買指數是 `TPEx`（大小寫敏感，查 `TPEX` 會回空陣列）；我方 stock_prices /
# market_service 統一用 `TPEX`，故查詢與儲存代號需分離。
TW_INDEX_IDS: dict[str, str] = {"TAIEX": "TAIEX", "TPEX": "TPEx"}


@celery_app.task(
    name="app.workers.tasks.sync_ohlcv.sync_index_tw",
    soft_time_limit=600,
    time_limit=900,
)
def sync_index_tw(days_back: int = 30) -> dict[str, Any]:
    """同步大盤指數（加權 TAIEX / 櫃買 TPEX）OHLCV。

    指數在 stock_list 是 market='OTHER' 且 is_active=false，不會被 sync_ohlcv_tw_all 的
    fan-out 選中 → 過去只能靠 seed 腳本塞假資料，dashboard 的指數因此長期凍結。
    本任務直接以 TW source chain 補上（本地庫沒有指數歷史時會自動 fallback 到 FinMind API）。
    """
    return asyncio.run(_async_sync_index_tw(days_back))


async def _async_sync_index_tw(days_back: int) -> dict[str, Any]:
    """對每個指數詢問所有 TW OHLCV source，採用「涵蓋天數最多」的那個。

    不用一般的 DataSourceFallback：它只要第一個 source 回傳**任何**資料就算成功，而本地
    FinMind 庫目前 TAIEX/TPEx 各只有 1 列（2026-07-06），會直接勝出並蓋掉有完整歷史的
    FinMind API → 指數只剩 1 天，畫不出趨勢也算不出漲跌。指數要的是連續序列，
    「拿到 1 列」不該算成功。本地庫補齊後，它自然會因涵蓋最完整而被選中。
    """
    end = datetime.now(UTC).date()
    start = end - timedelta(days=days_back)
    ohlcv_sources = get_tw_sources(settings).get(DataKind.OHLCV, [])

    engine, sm = _new_async_engine_and_sessionmaker()
    out: dict[str, Any] = {}
    try:
        async with sm() as session:
            repo = OHLCVRepository(session)
            for our_symbol, upstream_id in TW_INDEX_IDS.items():
                best_df = None
                best_src: str | None = None
                for src in ohlcv_sources:
                    try:
                        df = await src.fetch_ohlcv(upstream_id, start, end)
                    except Exception:  # 單一 source 掛掉不影響其他
                        logger.warning(
                            "sync_index_tw.source_failed symbol=%s source=%s",
                            our_symbol,
                            src.name,
                            exc_info=True,
                        )
                        continue
                    if df is None or df.empty:
                        continue
                    if best_df is None or len(df) > len(best_df):
                        best_df, best_src = df, src.name

                if best_df is None:
                    logger.warning("sync_index_tw.no_data symbol=%s", our_symbol)
                    out[our_symbol] = {"written": 0, "source": None}
                    continue

                rows = best_df.to_dict(orient="records")
                for r in rows:
                    r["symbol"] = our_symbol
                n = await repo.upsert_many(rows, source=best_src, commit=True)
                out[our_symbol] = {"written": int(n), "source": best_src}
        logger.info("sync_index_tw.done %s", out)
        return {"written": out}
    finally:
        await engine.dispose()


async def _async_fan_out_market(
    markets: list[str], batch_size: int, days_back: int
) -> dict[str, Any]:
    """從 stock_list 撈 active symbols → 分批 apply_async sync_ohlcv_one。"""
    engine, sm = _new_async_engine_and_sessionmaker()
    try:
        async with sm() as session:
            stmt = select(StockList.symbol, StockList.market).where(
                StockList.is_active.is_(True),
                StockList.market.in_(markets),
            )
            rows = (await session.execute(stmt)).all()
        symbols = [(r.symbol, r.market) for r in rows]
    finally:
        await engine.dispose()

    if not symbols:
        logger.warning("sync_ohlcv.fan_out.no_symbols markets=%s", markets)
        return {"markets": markets, "count": 0, "batches": 0}

    n_batches = 0
    for i in range(0, len(symbols), batch_size):
        chunk = symbols[i : i + batch_size]
        countdown = (i // batch_size) * BATCH_COUNTDOWN_STEP
        for sym, mkt in chunk:
            sync_ohlcv_one.apply_async(
                args=[sym, mkt, days_back],
                countdown=countdown,
            )
        n_batches += 1

    logger.info(
        "sync_ohlcv.fan_out.scheduled markets=%s count=%d batches=%d",
        markets,
        len(symbols),
        n_batches,
    )
    return {"markets": markets, "count": len(symbols), "batches": n_batches}


# ─────────── 交易日曆同步（實際交易日）───────────


@celery_app.task(
    name="app.workers.tasks.sync_ohlcv.sync_trading_calendar_tw",
    soft_time_limit=300,
    time_limit=600,
    max_retries=0,
)
def sync_trading_calendar_tw() -> dict[str, Any]:
    """同步台股「實際交易日」到 trading_calendar（颱風/臨時休市自然排除）。

    平時只補最新一段：以 FinMind API 的加權指數有成交日為準（1 次輕量請求）。
    - 不再每次掃描 finmind 湖的整張歷史行情表：忙碌時超過 5 分鐘逾時（2026-12-28 實測），
      日曆一停，所有「應有資料日」的判斷都跟著失準。
    - 也不等湖追上進度：關機多日後湖自己要補數小時，期間缺的交易日會無人知曉。
    API 失敗才問湖（限近期）；另以我方已有的行情（>500 檔有成交）佐證。
    日曆為空（全新建置）時才由湖載入完整歷史。
    """
    return asyncio.run(_async_sync_trading_calendar())


#: 每次重看最近幾天，涵蓋先前漏寫的交易日
CALENDAR_OVERLAP_DAYS = 40


async def _calendar_dates(since: date | None) -> list[date]:
    """since 之後的實際交易日。"""
    from app.data_sources.tw.finmind_local_source import FinMindLocalSource
    from app.data_sources.tw.finmind_source import FinMindSource

    if since is not None:
        try:
            index = await FinMindSource(settings).fetch_ohlcv(
                "TAIEX", since, datetime.now(UTC).date()
            )
            days = [
                r["date"]
                for r in index.to_dict(orient="records")
                if r.get("close") and r["date"] > since
            ]
            if days:
                return days
        except AppError as exc:
            logger.warning("trading_calendar.api_failed error=%s", exc)
    rows = await FinMindLocalSource(settings)._query(
        "SELECT date FROM bronze.taiwan_stock_price WHERE date > $1 "
        "GROUP BY date HAVING count(*) > 500 ORDER BY date",
        since or date(1990, 1, 1),
    )
    return [r["date"] for r in rows]


async def _async_sync_trading_calendar() -> dict[str, Any]:
    from sqlalchemy import Date, bindparam, text
    from sqlalchemy.dialects.postgresql import ARRAY

    ins = text(
        "INSERT INTO trading_calendar (date, market) "
        "SELECT unnest(:dates), 'TW' ON CONFLICT (date, market) DO NOTHING"
    ).bindparams(bindparam("dates", type_=ARRAY(Date)))
    own = text(
        "SELECT p.date FROM stock_prices p JOIN stock_list l ON l.symbol = p.symbol "
        "WHERE l.market IN ('TWSE', 'TPEX') AND p.volume > 0 AND p.date > :last "
        "GROUP BY p.date HAVING count(*) > 500 ORDER BY p.date"
    )
    engine = make_worker_engine(settings.postgres_dsn_rw, name="sync_calendar")
    sm = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sm() as session:
            newest = await session.scalar(
                text("SELECT max(date) FROM trading_calendar WHERE market = 'TW'")
            )
            await session.commit()  # 外部抓取期間不佔交易
            since = newest - timedelta(days=CALENDAR_OVERLAP_DAYS) if newest else None
            dates = set(await _calendar_dates(since))
            if since is not None:
                dates |= set((await session.execute(own, {"last": since})).scalars())
            res = await session.execute(ins, {"dates": sorted(dates)})
            await session.commit()
        inserted = res.rowcount or 0
        logger.info("trading_calendar.done checked=%d inserted=%d", len(dates), inserted)
        return {"checked": len(dates), "inserted": inserted}
    finally:
        await engine.dispose()


__all__ = [
    "BATCH_COUNTDOWN_STEP",
    "TW_BATCH_SIZE",
    "US_BATCH_SIZE",
    "sync_ohlcv_bulk_tw",
    "sync_ohlcv_one",
    "sync_ohlcv_tw_all",
    "sync_ohlcv_us_all",
    "sync_trading_calendar_tw",
]
