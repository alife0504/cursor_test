"""finmind 本地庫缺資料 → 回報資料端（2026-11-14）。

## 為什麼
多源合併（`DataPipelineService.sync_ohlcv / sync_institutional / sync_margin`）本來就會發現
「finmind_local 缺某交易日、FinMind API / TWSE 卻有」——這是 finmind 自我稽核看不到的**外部證據**，
過去只是默默用別的來源補上，finmind 永遠不知道自己缺。現在把它投遞到 finmind 的收件匣
（`meta.report_data_anomaly()`），資料端會**複查 → 重抓 → 再複查**並寫回裁決。

## 不誤報的三道過濾（寧缺勿濫）
1. **finmind 必須認得這檔**：finmind_local 對該檔至少回了部分日期。全無資料（如指數、新上市未入庫）
   代表覆蓋範圍不同，不是「缺資料」，不回報。
2. **只回報已過公布時點的日子**：finmind 夜間波次（23:40 起）才入庫當日資料，故當天不算；
   清晨 6 點前連昨天也不算（波次可能還在跑）。
3. **只看交易日曆上的交易日**（有日曆時）。

## 絕不影響本端
回報是 best-effort：逾時 10 秒、任何例外都只記 warning，同步流程照常完成。同一組缺日在本行程
6 小時內只回報一次（finmind 端另有去重，這層只是省連線）。
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.core.logging_config import get_logger

logger = get_logger(__name__)

REPORTER = "tradingagents"
LOCAL_SOURCE = "finmind_local"
TPE = ZoneInfo("Asia/Taipei")
#: 清晨幾點後才把「昨天」算進已公布（finmind 波次 23:40 起、最晚約 05:00 結束）
YESTERDAY_DUE_HOUR = 6
#: 單次回報最多帶幾個缺日（finmind 端單件也有處理上限）
MAX_DAYS_PER_REPORT = 60
#: 本行程內同一組缺日的回報冷卻（秒）
COOLDOWN_S = 6 * 3600
REPORT_TIMEOUT_S = 10.0
#: 台股個股/ETF 代號（2330、00878、006208、00679B）；指數等非個股不回報
_TW_SECURITY = re.compile(r"^\d{4,6}[A-Z]?$")

_recent: dict[tuple[str, tuple[date, ...]], float] = {}


def report_cutoff(now: datetime) -> date:
    """最晚可回報的日子（含）：6 點後為昨天，之前為前天。`now` 應為台北時間。"""
    today = now.date()
    return today - timedelta(days=1 if now.hour >= YESTERDAY_DUE_HOUR else 2)


def finmind_missing_days(
    provided: dict[date, str],
    local_days: set[date],
    cal_days: set[date] | None,
    cutoff: date,
) -> list[date]:
    """合併結果中「由非 finmind_local 來源提供、且 finmind_local 沒有」的已公布交易日。"""
    return sorted(
        d
        for d, src in provided.items()
        if src != LOCAL_SOURCE
        and d not in local_days
        and d <= cutoff
        and (not cal_days or d in cal_days)
    )


def _cooldown_ok(key: tuple[str, tuple[date, ...]], now_ts: float) -> bool:
    last = _recent.get(key)
    if last is not None and now_ts - last < COOLDOWN_S:
        return False
    if len(_recent) > 2048:  # 防無限長大：過期的清掉
        for k in [k for k, t in _recent.items() if now_ts - t >= COOLDOWN_S]:
            _recent.pop(k, None)
    _recent[key] = now_ts
    return True


class FinmindGapTracker:
    """在多源合併迴圈中記下 finmind_local 的實際回傳，合併後找出它缺的日子並回報。"""

    def __init__(
        self, *, dataset: str, symbol: str, cal_days: set[date] | None, enabled: bool = True
    ) -> None:
        self.dataset = dataset
        self.symbol = symbol
        self.cal_days = cal_days
        self.enabled = enabled
        self.local: Any = None
        self.local_days: set[date] = set()

    def saw(self, src: Any, df: Any) -> None:
        """每個來源**成功**回傳後呼叫（拋例外的來源不要呼叫：連不上 ≠ 缺資料）。"""
        if getattr(src, "name", None) != LOCAL_SOURCE:
            return
        self.local = src
        if df is not None and not getattr(df, "empty", True) and "date" in df.columns:
            self.local_days = {d for d in df["date"].tolist() if isinstance(d, date)}

    def missing(self, provided: dict[date, str], *, now: datetime | None = None) -> list[date]:
        if not self.enabled or self.local is None or not self.local_days:
            return []
        if not _TW_SECURITY.match(self.symbol or ""):
            return []
        now = now or datetime.now(TPE)
        return finmind_missing_days(provided, self.local_days, self.cal_days, report_cutoff(now))

    async def report(self, provided: dict[date, str], *, now: datetime | None = None) -> int | None:
        """best-effort 回報；回收件編號，未回報/失敗回 None。**永不拋例外**。"""
        try:
            days = self.missing(provided, now=now)[:MAX_DAYS_PER_REPORT]
            if not days or not hasattr(self.local, "report_anomaly"):
                return None
            if not _cooldown_ok((self.dataset, tuple(days)), time.monotonic()):
                return None
            filled_by = sorted({provided[d] for d in days})
            rid: int | None = await asyncio.wait_for(
                self.local.report_anomaly(
                    reporter=REPORTER,
                    dataset=self.dataset,
                    date_from=days[0],
                    date_to=days[-1],
                    kind="MISSING_DAYS",
                    detail={
                        "days": [d.isoformat() for d in days],
                        "symbols": [self.symbol],
                        "filled_by": filled_by,
                        "note": "finmind_local 缺、其他來源有（多源合併時發現）",
                    },
                ),
                timeout=REPORT_TIMEOUT_S,
            )
            logger.info(
                "finmind_anomaly.reported",
                report_id=rid,
                dataset=self.dataset,
                symbol=self.symbol,
                days=len(days),
                first=str(days[0]),
                last=str(days[-1]),
                filled_by=filled_by,
            )
            return rid
        except Exception as exc:
            logger.warning(
                "finmind_anomaly.report_failed",
                dataset=self.dataset,
                symbol=self.symbol,
                error=f"{type(exc).__name__}: {str(exc)[:160]}",
            )
            return None
