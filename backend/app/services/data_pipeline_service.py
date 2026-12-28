"""DataPipelineService — 從 source(fallback) 抓資料、轉換、寫 repo。

依 PLAN.md 第 18.1 章 Service 層 + 第 14.10 章資料管線 + 第 10 章跨市場架構。

設計（P6 升級）：
- 兩種建構方式：
  (a) `DataPipelineService(sources_by_kind, session)`  ← P5 既有單市場（仍可用）
  (b) `DataPipelineService.with_dispatcher(dispatcher, session)` ← P6 跨市場（內部依 market 選 sources）
- sync_* 方法新增 `market` 參數（"TWSE" / "TPEX" / "NASDAQ" / ...）
- 若用 dispatcher 模式，自動依 market 取 region 對應 sources
- TW-only 業務（institutional / margin / monthly_revenue）：US symbol 拋 ValidationError
- 寫入直接 commit（caller 不需自己管理 transaction）
"""

from __future__ import annotations

import contextlib
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.core.errors import AppError, ExternalServiceError, NotFoundError, ValidationError
from app.core.logging_config import get_logger
from app.core.market_dispatcher import (
    TW_MARKETS,
    Market,
    MarketDispatcher,
    detect_region,
    market_to_region,
)
from app.data_sources.base import BaseDataSource, DataKind, MarketRegion
from app.data_sources.fallback import DataSourceFallback
from app.data_sources.tw.finmind_anomaly import FinmindGapTracker
from app.repos.financials_repo import FinancialsRepository
from app.repos.market_repo import MarketRepository
from app.repos.news_repo import NewsRepository
from app.repos.ohlcv_repo import OHLCVRepository
from app.repos.stock_repo import StockRepository

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger(__name__)

# 多源合併「提早結束」的內部缺口守衛：即使 max(merged)>=end，若合併結果在區間中間
# 有 > 此天數的大洞（＝最高優先來源明顯落後/有整段缺漏，如 local 只回補到某日），
# 就不提早結束、續問下一來源補洞。門檻取 15 天（> 台股最長假期農曆年約 9 天含週末），
# 故正常假日不會誤觸；只抓「整段缺漏」的真問題。單日缺口偵測需交易日曆（另設計）。
_MERGE_MAX_GAP_DAYS = 15


def _max_internal_gap_days(sorted_dates: list) -> int:
    """已排序日期序列中，相鄰兩日的最大間隔（日曆天）。空/單筆回 0。"""
    if len(sorted_dates) < 2:
        return 0
    return max((sorted_dates[i] - sorted_dates[i - 1]).days for i in range(1, len(sorted_dates)))


def _merge_complete(merged: dict, end: date, cal_days: set[date] | None) -> bool:
    """判斷多源合併是否「已涵蓋完整」，可提早結束不再問後面來源。

    - 有交易日曆(cal_days)且日曆已延伸到 end：所有「實際交易日」(<=end) 都已在 merged → 精準完整
      （單日缺口都抓得到，且颱風/臨時休市不在日曆內故不誤觸）。
    - ⚠️ 交易日曆落後 end（max(cal_days) < end）：trading_calendar 由 sync_trading_calendar_tw
      寫入、來源是 bronze.taiwan_stock_price（與 finmind_local 同一張表），故本地資料湖落後幾天時
      日曆也同步落後。此時**不能**只憑「補齊日曆已知的交易日」就判定完整——end 與 max(cal_days)
      之間可能還有較新來源（finmind API / twse_openapi）才有的交易日。若在此仍回 True 就會提早結束、
      永遠問不到比本地庫更新的資料（實測：本地/日曆到 08-27、finmind API 已有 08-28，卻整市場漏抓）。
      故日曆落後時退回啟發式（須 merged 自身也達到 end），否則續問下一來源補最新日。
    - 無交易日曆(fallback)：max>=end 且無 >15 天大缺口（啟發式）。
    """
    if not merged:
        return False
    heuristic_ok = (
        max(merged) >= end and _max_internal_gap_days(sorted(merged)) <= _MERGE_MAX_GAP_DAYS
    )
    if cal_days:
        expected = {d for d in cal_days if d <= end}
        cal_covered = expected.issubset(merged.keys())
        # 日曆已涵蓋到 end → 精準判定即足夠（單日缺口都抓得到）
        if max(cal_days) >= end:
            return cal_covered
        # 日曆落後 end → 須日曆已知交易日補齊「且」merged 自身達到 end，否則續問較新來源
        return cal_covered and heuristic_ok
    return heuristic_ok


def _gap_tracker(dataset: str, symbol: str, cal_days: set[date] | None) -> FinmindGapTracker:
    """建 finmind 缺日追蹤器（開關讀設定；關閉時 report 為 no-op）。"""
    from app.core.config import settings

    return FinmindGapTracker(
        dataset=dataset,
        symbol=symbol,
        cal_days=cal_days,
        enabled=bool(getattr(settings, "FINMIND_ANOMALY_REPORT_ENABLED", True)),
    )


def _provided_by(by_source: dict[str, list[dict[str, Any]]]) -> dict[date, str]:
    """{日期: 實際提供該日的來源}（由逐來源分批結構反推）。"""
    return {r["date"]: name for name, batch in by_source.items() for r in batch if r.get("date")}


class DataPipelineService:
    """資料管線服務 — orchestrate fallback + repo upsert。"""

    def __init__(
        self,
        sources_by_kind: dict[DataKind, list[BaseDataSource]] | None,
        session: AsyncSession,
        *,
        dispatcher: MarketDispatcher | None = None,
    ) -> None:
        """
        Args:
            sources_by_kind: 既有 P5 用法 — 直接給單市場 source dict
            session: AsyncSession（建議用 RW，因為要寫 DB）
            dispatcher: P6 新增 — 跨市場 dispatcher（若給，sources_by_kind 可為 None）
        """
        if sources_by_kind is None and dispatcher is None:
            raise ValueError("DataPipelineService 至少需要 sources_by_kind 或 dispatcher 一個")
        self.sources_by_kind = sources_by_kind
        self.dispatcher = dispatcher
        self.session = session

        # Repository（共用同一 session）
        self.stock_repo = StockRepository(session)
        self.ohlcv_repo = OHLCVRepository(session)
        self.news_repo = NewsRepository(session)
        self.financials_repo = FinancialsRepository(session)
        self.market_repo = MarketRepository(session)

    async def _trading_days(self, start: date, end: date) -> set[date]:
        """讀 trading_calendar（TW 實際交易日）於 [start, end]；失敗/空回 set()（fallback 啟發式）。"""
        with contextlib.suppress(Exception):
            rows = await self.session.execute(
                text(
                    "SELECT date FROM trading_calendar "
                    "WHERE market = 'TW' AND date >= :s AND date <= :e"
                ),
                {"s": start, "e": end},
            )
            days = {r[0] for r in rows}
            # 立刻結束讀取交易：接下來的外部抓取可能長達數分鐘，交易若一直開著會被
            # idle_in_transaction_session_timeout 切斷 → 寫入時「connection is closed」。
            await self.session.commit()
            return days
        return set()

    @classmethod
    def with_dispatcher(
        cls, dispatcher: MarketDispatcher, session: AsyncSession
    ) -> DataPipelineService:
        """跨市場版本工廠方法。"""
        return cls(sources_by_kind=None, session=session, dispatcher=dispatcher)

    # ── public sync methods ──────────────────────────────

    async def sync_ohlcv(
        self,
        symbol: str,
        market: str,
        start: date,
        end: date,
        *,
        store_as: str | None = None,
    ) -> int:
        """抓 + 寫 OHLCV。

        Args:
            symbol: 上游查詢用代號
            store_as: 寫入 DB 時要用的代號（預設同 symbol）。給指數用：上游 FinMind 的
                櫃買指數是 `TPEx`（大小寫敏感，`TPEX` 會回空），我方統一存 `TPEX`。
        """
        sources = self._sources_for(DataKind.OHLCV, market=market)
        if not sources:
            raise ValueError("DataPipelineService: 無 OHLCV source 註冊")

        # **按優先序合併，而非「第一個有資料就用」**：
        # DataSourceFallback 只要來源回任何資料就採用，但對日期區間查詢「有資料」≠「涵蓋完整」。
        # 實測 finmind_local 只到 2026-07-07（本地庫回補中），卻因 priority 最高而勝出 →
        # 07-08 之後永遠拿不到，個股近期價格長期缺漏（finmind API 與 twse_openapi 都有到 07-15）。
        # 故逐一詢問各來源，每個日期由**優先序最高且有該日資料**的來源提供；
        # 一旦已涵蓋到請求上限即提早結束，本地庫補齊後就會退化成只打第一個來源。
        cal_days = await self._trading_days(start, end)  # 實際交易日曆（精準缺口偵測）
        merged: dict[Any, dict[str, Any]] = {}
        used_names: list[str] = []
        gaps = _gap_tracker("TaiwanStockPrice", symbol, cal_days)
        for src in sources:
            if _merge_complete(merged, end, cal_days):
                break  # 已涵蓋到 end，不必再問後面的來源（省配額）
            if not getattr(src, "is_configured", True):
                continue  # 選配來源未設金鑰：必然失敗，略過以免堆疊訊息淹沒真正的錯誤
            try:
                df = await src.fetch_ohlcv(symbol, start, end)
            except Exception:  # 單一來源失敗不影響其他
                logger.warning(
                    "data_pipeline.sync_ohlcv.source_failed",
                    symbol=symbol,
                    source=src.name,
                    exc_info=True,
                )
                continue
            gaps.saw(src, df)
            if df is None or df.empty:
                continue
            added = 0
            for r in df.to_dict(orient="records"):
                d = r.get("date")
                if d is None or d in merged:
                    continue  # 已有較高優先序來源提供該日
                r["symbol"] = store_as or symbol
                r["_source"] = src.name
                merged[d] = r
                added += 1
            if added:
                used_names.append(src.name)

        if not merged:
            logger.info("data_pipeline.sync_ohlcv.empty", symbol=symbol, market=market)
            return 0

        # finmind_local 缺、別的來源有 → 回報 finmind 自動複查重抓（best-effort，永不拋例外）
        await gaps.report({d: r["_source"] for d, r in merged.items()})

        # 逐來源分批寫入，讓 source 欄位標的是「該列實際的來源」而非整批一個值
        by_source: dict[str, list[dict[str, Any]]] = {}
        for r in merged.values():
            by_source.setdefault(r.pop("_source"), []).append(r)
        n = 0
        for name, batch in by_source.items():
            n += await self.ohlcv_repo.upsert_many(batch, source=name, commit=True)
        logger.info(
            "data_pipeline.sync_ohlcv.done",
            symbol=symbol,
            market=market,
            written=n,
            sources=used_names,
        )
        return n

    async def sync_news_for_symbol(
        self,
        symbol: str | None = None,
        *,
        market: str | None = None,
        since: date | None = None,
    ) -> int:
        """抓 + 寫某股新聞。"""
        sources = self._sources_for(DataKind.NEWS, market=market, symbol=symbol)
        if not sources:
            raise ValueError("DataPipelineService: 無 NEWS source 註冊")
        fb = DataSourceFallback(sources)
        items = await fb.fetch_news(symbol, since=since)
        if not items:
            return 0
        default_market = market or ("TWSE" if symbol and _is_tw_symbol(symbol) else "NASDAQ")
        for it in items:
            it.setdefault("symbol", symbol)
            it.setdefault("market", default_market)
        n = await self.news_repo.upsert_many_by_url(items, commit=True)
        logger.info(
            "data_pipeline.sync_news.done",
            symbol=symbol,
            market=default_market,
            written=n,
        )
        return n

    async def sync_news_us(self, symbols: list[str]) -> dict[str, int]:
        """美股大盤 + 逐檔新聞（Yahoo RSS）。單檔失敗不影響其他；全部失敗則拋出。"""
        from app.core.config import settings
        from app.data_sources.us.yahoo_rss_source import YahooRSSSource

        source = YahooRSSSource(settings)
        written = failed = fetched = 0
        targets: list[str | None] = [None, *symbols]
        for symbol in targets:
            try:
                items = await source.fetch_news(symbol)
            except AppError as exc:
                failed += 1
                logger.warning("data_pipeline.sync_news_us.failed", symbol=symbol, error=str(exc))
                continue
            fetched += len(items)
            written += await self.news_repo.upsert_many_by_url(items, commit=True, per_symbol=True)
        # 半數以上失敗或完全沒內容＝來源異常，不可當成「沒有新聞」回報成功
        if failed * 2 > len(targets) or fetched == 0:
            raise ExternalServiceError(
                message_zh="美股新聞來源異常", failed=failed, total=len(targets), fetched=fetched
            )
        return {"written": written, "fetched": fetched, "failed": failed}

    async def sync_financial_us(self, symbols: list[str], *, force: bool = False) -> dict[str, Any]:
        """美股季報（SEC EDGAR）。只重抓有新 10-Q/10-K 的公司；announced_at = 實際申報日。"""
        from app.core.config import settings
        from app.data_sources.us.sec_edgar_source import SECEdgarSource

        source = SECEdgarSource(settings)
        have: dict[str, date] = {
            r[0]: r[1]
            for r in await self.session.execute(
                text(
                    "SELECT symbol, max(announced_at) FROM financial_statements "
                    "WHERE source = 'sec_edgar' GROUP BY symbol"
                )
            )
        }
        await self.session.commit()  # 外部抓取期間不佔交易
        out: dict[str, Any] = {"written": 0, "updated": 0, "current": 0}
        unsupported: list[str] = []
        failed: list[str] = []
        for symbol in symbols:
            try:
                filed = await source.latest_periodic_filing(symbol)
                if filed is None:
                    unsupported.append(symbol)
                    continue
                if not force and symbol in have and have[symbol] >= filed:
                    out["current"] += 1
                    continue
                rows = await source.fetch_financial(symbol)
            except NotFoundError:
                unsupported.append(symbol)  # 已下市或 SEC 無此代號
                continue
            except (AppError, KeyError, ValueError, SyntaxError) as exc:
                # SyntaxError 含 XML ParseError：單一公司的檔案格式異常不可中斷整批
                failed.append(symbol)
                logger.warning(
                    "data_pipeline.sync_financial_us.failed", symbol=symbol, error=str(exc)
                )
                continue
            if not rows:
                unsupported.append(symbol)
                continue
            out["written"] += await self.financials_repo.upsert_statements(rows, commit=True)
            out["updated"] += 1
        out |= {"unsupported": unsupported, "failed": failed}
        logger.info("data_pipeline.sync_financial_us.done", **out)
        if len(failed) * 5 > len(symbols):
            raise ExternalServiceError(
                message_zh="SEC 財報抓取大量失敗", failed=len(failed), total=len(symbols)
            )
        return out

    async def sync_announcements_twse(self) -> int:
        """官方重大訊息（TWSE OpenAPI t187ap04_L，當日全市場）。

        MOPS 被 WAF 擋、無免費歷史替代，故改抓 TWSE 每日重大訊息、逐日累積（只有當日，
        無法回補過去）。ROC 日期/時間需轉西元。以 (symbol, published_at, title) 去重。
        """
        from datetime import datetime as _dt

        from app.core.http_client import get_async_client, request_with_retry
        from app.repos.news_repo import AnnouncementRepository

        url = "https://openapi.twse.com.tw/v1/opendata/t187ap04_L"
        try:
            async with get_async_client(name="twse_openapi") as client:
                resp = await request_with_retry(
                    client, "GET", url, source_name="twse_openapi", raise_on_4xx=False
                )
            rows = resp.json() if resp.status_code == 200 else []
        except Exception as exc:
            logger.warning("data_pipeline.sync_announcements_twse.fetch_failed", error=str(exc))
            return 0
        if not isinstance(rows, list):
            return 0

        items: list[dict[str, Any]] = []
        for r in rows:
            symbol = (r.get("公司代號") or "").strip()
            title = (r.get("主旨 ") or r.get("主旨") or "").strip()
            if not symbol or not title:
                continue
            pub = _parse_roc_datetime(r.get("發言日期"), r.get("發言時間"))
            if pub is None:
                continue
            items.append(
                {
                    "symbol": symbol,
                    "market": "TWSE",
                    "title": title,
                    "content": (r.get("說明 ") or r.get("說明") or "").strip() or None,
                    "announcement_type": (r.get("符合條款 ") or r.get("符合條款") or "").strip()
                    or None,
                    "published_at": pub,
                    "extra_meta": {"source": "twse_openapi", "fact_date": r.get("事實發生日")},
                }
            )
        if not items:
            return 0
        _ = _dt  # 保留 import 供型別參考
        n = await AnnouncementRepository(self.session).upsert_many(items, commit=True)
        logger.info("data_pipeline.sync_announcements_twse.done", fetched=len(items), written=n)
        return n

    async def sync_margin(self, symbol: str, start: date, end: date) -> int:
        """融資融券 — TW only。按日期合併涵蓋（同 institutional）。"""
        self._ensure_tw_only(symbol, "融資融券")
        sources = self._sources_for(DataKind.MARGIN, market="TWSE")
        if not sources:
            raise ValueError("DataPipelineService: 無 MARGIN source 註冊")

        cal_days = await self._trading_days(start, end)  # 實際交易日曆（精準缺口偵測）
        merged: dict[Any, dict[str, Any]] = {}
        by_source: dict[str, list[dict[str, Any]]] = {}
        gaps = _gap_tracker("TaiwanStockMarginPurchaseShortSale", symbol, cal_days)
        for src in sources:
            if _merge_complete(merged, end, cal_days):
                break
            try:
                df = await src.fetch_margin(symbol, start, end)
            except Exception:
                logger.warning(
                    "data_pipeline.sync_margin.source_failed",
                    symbol=symbol,
                    source=src.name,
                    exc_info=True,
                )
                continue
            gaps.saw(src, df)
            if df is None or df.empty:
                continue
            for r in df.to_dict(orient="records"):
                d = r.get("date")
                if d is None or d in merged:
                    continue
                r["symbol"] = symbol
                merged[d] = r
                by_source.setdefault(src.name, []).append(r)

        if not merged:
            return 0
        await gaps.report(_provided_by(by_source))
        n = 0
        for name, batch in by_source.items():
            n += await self.market_repo.upsert_margin(batch, source=name, commit=True)
        logger.info("data_pipeline.sync_margin.done", symbol=symbol, written=n)
        return n

    async def sync_margin_bulk(self, *, days_back: int = 10) -> int:
        """全市場融資融券（FinMind 不帶 data_id → 單日回整個市場，逐日查）。

        取代逐檔 fan-out：2,375 檔各打一次 API 會在幾秒內爆量 → FinMind 直接「IP ban」
        （實測 403 ip banned，retry_after ~640s），還會波及同 IP 的 realtime/OHLCV。
        改用「每天一次請求」抓整個市場，近日缺口 ~10 天只需 ~10 次請求。只寫 active 個股。
        """
        from app.core.config import settings
        from app.data_sources.tw.finmind_source import FinMindSource

        end = datetime.now(UTC).date()
        start = end - timedelta(days=days_back)
        rows = await FinMindSource(settings).fetch_all_margin(start, end)
        if not rows:
            return 0
        active = set(await self.market_repo.get_active_symbols("TWSE")) | set(
            await self.market_repo.get_active_symbols("TPEX")
        )
        batch = [r for r in rows if r.get("symbol") in active]
        if not batch:
            return 0
        n = await self.market_repo.upsert_margin(batch, source="finmind", commit=True)
        logger.info("data_pipeline.sync_margin_bulk.done", fetched=len(rows), written=n)
        return n

    async def sync_institutional_bulk(self, *, days_back: int = 10) -> int:
        """全市場三大法人（FinMind 不帶 data_id → 單日回整個市場，逐日查）。

        取代逐檔 fan-out（IP ban 風險，同 margin），並修 twse_openapi fallback 存 0 的 bug：
        原本 finmind 沒涵蓋的個股落到 twse_openapi，但那條路徑沒把 T86 中文欄位對映成
        foreign_net/... → 存成 0/0/0，頁面顯示錯。改用 finmind 全市場 bulk 一次覆蓋所有股票。
        """
        from app.core.config import settings
        from app.data_sources.tw.finmind_source import FinMindSource

        end = datetime.now(UTC).date()
        start = end - timedelta(days=days_back)
        rows = await FinMindSource(settings).fetch_all_institutional(start, end)
        if not rows:
            return 0
        active = set(await self.market_repo.get_active_symbols("TWSE")) | set(
            await self.market_repo.get_active_symbols("TPEX")
        )
        batch = [r for r in rows if r.get("symbol") in active]
        if not batch:
            return 0
        n = await self.market_repo.upsert_institutional(batch, source="finmind", commit=True)
        logger.info("data_pipeline.sync_institutional_bulk.done", fetched=len(rows), written=n)
        return n

    async def sync_ohlcv_bulk_tw(self, *, days_back: int = 7) -> dict[str, Any]:
        """全市場日K，每個交易日 1 次請求、逐日提交（舊到新）。

        逐檔 fan-out 補一天要 2,400 個任務：主機忙碌時 10 分鐘只完成 139 個，並擋住其他任務
        （2026-12-28 實測）。關機多日後的回補一律走這裡。
        """
        from app.core.config import settings
        from app.data_sources.tw.finmind_source import FinMindSource

        source = FinMindSource(settings)
        active = set(await self.market_repo.get_active_symbols("TWSE")) | set(
            await self.market_repo.get_active_symbols("TPEX")
        )
        await self.session.commit()  # 外部抓取期間不佔交易
        end = datetime.now(UTC).date()
        written: dict[str, int] = {}
        failed: list[str] = []
        attempted = 0
        for back in range(days_back, -1, -1):
            day = end - timedelta(days=back)
            if day.weekday() >= 5:
                continue
            attempted += 1
            try:
                rows = await source.fetch_all_ohlcv(day)
            except AppError:
                failed.append(day.isoformat())
                continue
            batch = [r for r in rows if r["symbol"] in active]
            n = 0
            for i in range(0, len(batch), 1000):  # PG 單句參數上限
                n += await self.ohlcv_repo.upsert_many(
                    batch[i : i + 1000], source="finmind", commit=False
                )
            await self.session.commit()
            if n:
                written[day.isoformat()] = n
        logger.info("data_pipeline.sync_ohlcv_bulk_tw.done", written=written, failed=failed)
        if failed and len(failed) == attempted:
            raise ExternalServiceError(message_zh="FinMind 全市場日K 每一天都抓取失敗")
        return {"written": written, "failed": failed}

    async def sync_company_info(self, symbol: str) -> int:
        """公司基本資料 — TW only。FinMind 只提供產業別/名稱（無資本額/員工數），填可得者。"""
        self._ensure_tw_only(symbol, "公司基本資料")
        sources = self._sources_for(DataKind.COMPANY_INFO, market="TWSE")
        if not sources:
            raise ValueError("DataPipelineService: 無 COMPANY_INFO source 註冊")
        fb = DataSourceFallback(sources)
        info = await fb.fetch_company_info(symbol)
        if not info or not info.get("symbol"):
            return 0
        n = await self.stock_repo.upsert_stock_info(
            {
                "symbol": info["symbol"],
                "full_name": info.get("name"),
                "sector": info.get("industry"),
                "sub_industry": info.get("type"),
            },
            commit=True,
        )
        logger.info("data_pipeline.sync_company_info.done", symbol=symbol, written=n)
        return n

    async def sync_news_bulk_tw(self, *, days_back: int = 3) -> int:
        """全市場台股新聞（FinMind TaiwanStockNews，一次抓全部，取代 MOPS/稀疏 RSS）。

        逐日抓（含 published_at 過濾無效者），以 url dedupe upsert。回實際寫入筆數。
        """
        from app.core.config import settings
        from app.data_sources.tw.finmind_source import FinMindSource
        from app.domain.sentiment_lexicon import classify_sentiment

        source = FinMindSource(settings)
        end = datetime.now(UTC).date()
        day = end - timedelta(days=days_back)
        fetched = written = 0
        failed: list[str] = []
        # 逐日寫入：長回補時單批過大會超過 PG 參數上限，且中途失敗會整批作廢
        while day <= end:
            try:
                raw = await source.fetch_all_news(day, day)
            except AppError:
                raw = []
                failed.append(day.isoformat())
            items = [it for it in raw if it.get("published_at") is not None]
            # 情緒分類（詞典 net-score，免 LLM）——原本 sentiment 全 unknown、情緒分佈圖恆空
            for it in items:
                label, score = classify_sentiment(it.get("title"), it.get("summary"))
                it["sentiment"] = label
                it["sentiment_score"] = score
            fetched += len(items)
            written += await self.news_repo.upsert_many_by_url(items, commit=True)
            day += timedelta(days=1)
        logger.info(
            "data_pipeline.sync_news_bulk_tw.done", fetched=fetched, written=written, failed=failed
        )
        if len(failed) > days_back:
            raise ExternalServiceError(message_zh="FinMind 新聞每一天都抓取失敗", days=len(failed))
        return written

    async def sync_monthly_revenue(self, symbol: str, *, year: int | None = None) -> int:
        """月營收 — TW only。"""
        self._ensure_tw_only(symbol, "月營收")
        sources = self._sources_for(DataKind.MONTHLY_REVENUE, market="TWSE")
        if not sources:
            raise ValueError("DataPipelineService: 無 MONTHLY_REVENUE source 註冊")
        fb = DataSourceFallback(sources)
        items = await fb.fetch_monthly_revenue(symbol, year=year)
        if not items:
            return 0
        used = getattr(fb, "last_used_source", None) or (sources[0].name if sources else None)
        for it in items:
            it.setdefault("symbol", symbol)
            it.setdefault("source", used)
        n = await self.financials_repo.upsert_monthly_revenue(items, commit=True)
        logger.info(
            "data_pipeline.sync_monthly_revenue.done",
            symbol=symbol,
            year=year,
            written=n,
        )
        return n

    async def sync_monthly_revenue_bulk(self, *, months_back: int = 3) -> int:
        """全市場月營收（FinMind API，每月 1 次請求）。

        逐檔路徑以 finmind_local 為第一順位，只要本地庫「有舊資料」就算成功，不會再問 API；
        上游湖停更時會靜默停在舊月份（2026-12 實例：任務全綠但缺 11 月）。此處直接向 API 取
        最近數月，與本地庫是否落後無關。只寫 active 個股。
        """
        from app.core.config import settings
        from app.data_sources.tw.finmind_source import FinMindSource

        cur = datetime.now(ZoneInfo("Asia/Taipei")).date().replace(day=1)
        months: list[date] = []
        for _ in range(max(1, months_back)):
            months.append(cur)
            cur = (cur - timedelta(days=1)).replace(day=1)
        rows = await FinMindSource(settings).fetch_all_monthly_revenue(months)
        active = set(await self.market_repo.get_active_symbols("TWSE")) | set(
            await self.market_repo.get_active_symbols("TPEX")
        )
        batch = [{**r, "source": "finmind"} for r in rows if r.get("symbol") in active]
        n = 0
        # 每列 11 個綁定參數；分批避開 PostgreSQL 單句 32767 參數上限
        for i in range(0, len(batch), 1000):
            n += await self.financials_repo.upsert_monthly_revenue(batch[i : i + 1000], commit=True)
        logger.info("data_pipeline.sync_monthly_revenue_bulk.done", fetched=len(rows), written=n)
        return n

    async def sync_financial(
        self,
        symbol: str,
        *,
        market: str | None = None,
        year: int | None = None,
        quarter: int | None = None,
    ) -> int:
        """抓財報 → 寫 financial_statements（IS/BS/CF）。

        美股只走 SEC：yfinance / Alpha Vantage 不提供申報日（無法防止偷看未來），
        且年報會被標成季報、覆蓋掉正確的單季數字。
        """
        if not _is_tw_symbol(symbol):
            return int((await self.sync_financial_us([symbol], force=True))["written"])
        sources = self._sources_for(DataKind.FINANCIAL, market=market, symbol=symbol)
        if not sources:
            raise ValueError("DataPipelineService: 無 FINANCIAL source 註冊")
        fb = DataSourceFallback(sources)
        items = await fb.fetch_financial(symbol, year=year, quarter=quarter)
        used = getattr(fb, "last_used_source", None) or (sources[0].name if sources else None)
        rows = self._normalize_financial_rows(symbol, items, source=used)
        if quarter is not None:
            rows = [r for r in rows if r["fiscal_quarter"] == quarter]
        if not rows:
            return 0
        n = await self.financials_repo.upsert_statements(rows, commit=True)
        logger.info(
            "data_pipeline.sync_financial.done",
            symbol=symbol,
            year=year,
            quarter=quarter,
            written=n,
        )
        return n

    async def sync_announcements(
        self,
        symbol: str,
        *,
        market: str | None = None,
        since: date | None = None,
    ) -> list[dict[str, Any]]:
        """抓公告 / filings — 回 list（P7 才寫 DB；P6 只回 raw 供 caller 處理）。"""
        sources = self._sources_for(DataKind.ANNOUNCEMENT, market=market, symbol=symbol)
        if not sources:
            raise ValueError("DataPipelineService: 無 ANNOUNCEMENT source 註冊")
        fb = DataSourceFallback(sources)
        items = await fb.fetch_announcement(symbol, since=since)
        logger.info(
            "data_pipeline.sync_announcements.done",
            symbol=symbol,
            count=len(items),
        )
        return items

    async def sync_institutional(self, symbol: str, start: date, end: date) -> int:
        """三大法人 — TW only（PLAN 10.5）。

        與 sync_ohlcv 同：按優先序「合併涵蓋」而非「第一個有資料就用」。本地庫近期常缺
        （回補中），若讓它因 priority 最高就勝出，07-08 之後的三大法人會拿不到
        （finmind API / twse_openapi 有較新資料卻輪不到）。每個日期由優先序最高且有該日
        資料的來源提供。
        """
        self._ensure_tw_only(symbol, "籌碼資料（三大法人）")
        sources = self._sources_for(DataKind.INSTITUTIONAL, market="TWSE")
        if not sources:
            raise ValueError("DataPipelineService: 無 INSTITUTIONAL source 註冊")

        cal_days = await self._trading_days(start, end)  # 實際交易日曆（精準缺口偵測）
        merged: dict[Any, dict[str, Any]] = {}
        by_source: dict[str, list[dict[str, Any]]] = {}
        gaps = _gap_tracker("TaiwanStockInstitutionalInvestorsBuySell", symbol, cal_days)
        for src in sources:
            if _merge_complete(merged, end, cal_days):
                break  # 已涵蓋到 end
            try:
                df = await src.fetch_institutional(symbol, start, end)
            except Exception:
                logger.warning(
                    "data_pipeline.sync_institutional.source_failed",
                    symbol=symbol,
                    source=src.name,
                    exc_info=True,
                )
                continue
            gaps.saw(src, df)
            if df is None or df.empty:
                continue
            for r in df.to_dict(orient="records"):
                d = r.get("date")
                if d is None or d in merged:
                    continue  # 已有較高優先序來源提供該日
                r["symbol"] = symbol
                merged[d] = r
                by_source.setdefault(src.name, []).append(r)

        if not merged:
            return 0
        await gaps.report(_provided_by(by_source))

        n = 0
        for name, batch in by_source.items():
            n += await self.market_repo.upsert_institutional(batch, source=name, commit=True)
        logger.info(
            "data_pipeline.sync_institutional.done",
            symbol=symbol,
            written=n,
            sources=list(by_source),
        )
        return n

    # ── 內部 helpers ─────────────────────────────────────

    def _sources_for(
        self,
        kind: DataKind,
        *,
        market: str | None = None,
        symbol: str | None = None,
    ) -> list[BaseDataSource]:
        """依 dispatcher / sources_by_kind 拿對應 source list。"""
        if self.dispatcher is not None:
            region = self._resolve_region(market=market, symbol=symbol)
            return self.dispatcher.get_sources_for(region, kind)
        # P5 fallback：直接從 sources_by_kind 拿
        return list((self.sources_by_kind or {}).get(kind, []))

    @staticmethod
    def _resolve_region(*, market: str | None, symbol: str | None) -> MarketRegion:
        """從 market or symbol 推 region。"""
        if market is not None:
            try:
                return market_to_region(Market(market))
            except (ValueError, ValidationError):
                pass
        if symbol is not None:
            return detect_region(symbol)
        raise ValidationError(message_zh="無法決定市場區域：market 與 symbol 都未提供")

    @staticmethod
    def _ensure_tw_only(symbol: str, feature_zh: str) -> None:
        """確保 symbol 是 TW；否則拋 ValidationError。"""
        region = detect_region(symbol)
        if region != MarketRegion.TW:
            raise ValidationError(
                message_zh=f"{feature_zh}僅支援台股",
                symbol=symbol,
                region=region.value,
            )

    @staticmethod
    def _normalize_financial_rows(
        symbol: str, items: list[dict[str, Any]], *, source: str | None
    ) -> list[dict[str, Any]]:
        """P5 + P6 共用：把 source 回的 list 規範成 statements 寫入格式。

        - FinMind（TW）: 一筆 = 單一欄位（type+value）→ groupby (year, quarter) 後合併
        - yfinance / Alpha Vantage（US）: 一筆 = 一張完整 statement，直接 passthrough
        """
        if not items:
            return []

        # 判斷格式：第一筆有 fiscal_year + payload 視為「完整 statement」
        first = items[0]
        if (
            "fiscal_year" in first
            and "fiscal_quarter" in first
            and "statement_type" in first
            and "payload" in first
        ):
            return [
                {
                    "symbol": symbol,
                    "fiscal_year": int(it["fiscal_year"]),
                    "fiscal_quarter": int(it["fiscal_quarter"]),
                    "statement_type": str(it["statement_type"]),
                    "payload": it.get("payload") or {},
                    "source": it.get("source") or source,
                }
                for it in items
            ]

        # FinMind 風格：groupby (year, quarter, statement_type) 後把科目 pivot 進 typed 欄位。
        # statement_type 由 source 標（本地庫拆 IS/BS/CF）；未標者（如 API 損益源）預設 IS。
        groups: dict[tuple[int, int, str], dict[str, Any]] = {}
        for it in items:
            d = it.get("date_parsed") or _try_parse_date(it.get("date"))
            if d is None:
                continue
            yr = d.year
            q = _quarter_from_month(d.month)
            st = str(it.get("statement_type") or "IS")
            key = (yr, q, st)
            g = groups.get(key)
            if g is None:
                g = {
                    "symbol": symbol,
                    "fiscal_year": yr,
                    "fiscal_quarter": q,
                    "statement_type": st,
                    "payload": {"items": []},
                    "_by_type": {},
                    "source": source,
                }
                groups[key] = g
            t = it.get("type")
            v = it.get("value")
            g["payload"]["items"].append(
                {
                    "type": t,
                    "origin_name": it.get("origin_name"),
                    "value": str(v) if v is not None else None,
                }
            )
            # 同 (季, statement, type) 取第一個非空值（避免重複列覆蓋）
            if t is not None and v is not None and t not in g["_by_type"]:
                g["_by_type"][t] = v

        out: list[dict[str, Any]] = []
        for g in groups.values():
            by_type: dict[str, Any] = g.pop("_by_type")
            for candidates, col in _FINMIND_FIELD_MAP.get(g["statement_type"], ()):
                for c in candidates:
                    if c in by_type:
                        g[col] = by_type[c]
                        break
            out.append(g)

        _decumulate_cashflow_rows(out)
        return out


# FinMind type → financial_statements typed 欄位對映（依 statement_type 分組）。
# 每個目標欄位給一組候選 FinMind type（依優先序），pivot 時挑第一個存在的；
# 候選含跨股/跨年常見同義字（如 Liabilities vs TotalLiabilities）以提升覆蓋率。
# 數值已用 2330 Q1 會計恒等式驗證：TotalAssets = Liabilities + Equity。
_FINMIND_FIELD_MAP: dict[str, tuple[tuple[tuple[str, ...], str], ...]] = {
    "IS": (
        (("Revenue",), "revenue"),
        (("GrossProfit",), "gross_profit"),
        (("OperatingIncome",), "operating_income"),
        (
            (
                "IncomeAfterTaxes",
                "IncomeAfterTax",
                "NetIncome",
                "TotalConsolidatedProfitForThePeriod",
            ),
            "net_income",
        ),
        (("EPS",), "eps"),
    ),
    "BS": (
        (("TotalAssets",), "total_assets"),
        (("Liabilities", "TotalLiabilities"), "total_liabilities"),
        (("Equity", "TotalEquity"), "total_equity"),
    ),
    "CF": (
        (
            (
                "CashFlowsFromOperatingActivities",
                "NetCashInflowFromOperatingActivities",  # 舊年度用此名（本地庫 35,706 列）
                "NetCashFlowsFromOperatingActivities",
                "CashProvidedByOperatingActivities",
            ),
            "operating_cashflow",
        ),
        (
            (
                "CashProvidedByInvestingActivities",
                "CashFlowsProvidedFromInvestingActivities",
                "CashFlowsFromInvestingActivities",
            ),
            "investing_cashflow",
        ),
        (
            (
                "CashFlowsProvidedFromFinancingActivities",
                "CashProvidedByFinancingActivities",
                "CashFlowsFromFinancingActivities",
            ),
            "financing_cashflow",
        ),
    ),
}


# 現金流量表三欄為「年度累計(YTD)」基準，需還原成單季
_CF_CUMULATIVE_COLS: tuple[str, ...] = (
    "operating_cashflow",
    "investing_cashflow",
    "financing_cashflow",
)


def _decumulate_cashflow_rows(rows: list[dict[str, Any]]) -> None:
    """把 CF 列的年度累計(YTD)金額就地還原成「單季」，與 IS 的單季基準一致。

    背景（實測 fm-postgres 本地庫）：
    - 損益表是單季：2330 FY2024 Revenue 四季加總 = 2.894兆 = 台積電公告全年營收。
    - 現金流量表是年度累計：2330 FY2024 營業現金流 4363億→8140億→1.206兆→1.826兆，
      單調遞增且 Q4 = 公告全年數。全市場亦然（Q4/Q1 中位數 CF=3.64 vs IS=1.11）。
      這是台灣現金流量表的申報慣例（一律累計期初至期末）。

    不還原的話，Q2~Q4（75% 的列）的現金流會含前幾季，卻與同一 fiscal_quarter 上「只有那一季」
    的營收並列，下游算出的 OCF/營收等比率全錯。

    還原：單季_q = YTD_q − YTD_(q−1)，Q1 本身即單季。
    由大到小處理，確保相減時讀到的前一季仍是未被改寫的原始 YTD 值。
    缺前一季（資料有缺口）時填 None——寧可標示不知道，也不留下錯誤數字。
    """
    by_year: dict[tuple[str, int], dict[int, dict[str, Any]]] = {}
    for r in rows:
        if r.get("statement_type") != "CF":
            continue
        key = (str(r.get("symbol")), int(r["fiscal_year"]))
        by_year.setdefault(key, {})[int(r["fiscal_quarter"])] = r

    for quarters in by_year.values():
        for q in sorted(quarters, reverse=True):
            if q <= 1:
                continue  # Q1 的 YTD 就是單季
            cur = quarters[q]
            prev = quarters.get(q - 1)
            for col in _CF_CUMULATIVE_COLS:
                if cur.get(col) is None:
                    continue
                prev_val = prev.get(col) if prev is not None else None
                cur[col] = (cur[col] - prev_val) if prev_val is not None else None


def _parse_roc_datetime(roc_date: Any, roc_time: Any) -> datetime | None:
    """TWSE ROC 日期 '1150715' + 時間 '70004'/'070004' → tz-aware datetime（UTC 存）。

    ROC 年 = 西元 − 1911。時間為 HMMSS/HHMMSS（不足補零）。解析失敗回 None。
    """
    ds = str(roc_date or "").strip()
    if len(ds) < 7 or not ds.isdigit():
        return None
    try:
        year = int(ds[:3]) + 1911
        month = int(ds[3:5])
        day = int(ds[5:7])
        ts = str(roc_time or "0").strip().zfill(6)
        hh, mm, ss = int(ts[-6:-4] or 0), int(ts[-4:-2] or 0), int(ts[-2:] or 0)
        # 台北時間 → 以 UTC 存（台北 = UTC+8）
        return datetime(year, month, day, hh, mm, ss, tzinfo=UTC) - timedelta(hours=8)
    except (ValueError, TypeError):
        return None


def _try_parse_date(v: Any) -> date | None:
    if v is None:
        return None
    if isinstance(v, date):
        return v
    try:
        import pandas as pd

        return pd.to_datetime(str(v)).date()
    except Exception:
        return None


def _quarter_from_month(m: int) -> int:
    if 1 <= m <= 3:
        return 1
    if 4 <= m <= 6:
        return 2
    if 7 <= m <= 9:
        return 3
    return 4


def _is_tw_symbol(symbol: str) -> bool:
    try:
        return detect_region(symbol) == MarketRegion.TW
    except ValidationError:
        return False


# Re-export 給 caller（避免 import 散落）
__all__ = ["TW_MARKETS", "DataPipelineService", "Market", "MarketDispatcher"]
