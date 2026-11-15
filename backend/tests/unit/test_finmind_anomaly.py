"""finmind 本地庫缺日回報（app.data_sources.tw.finmind_anomaly）。零 DB、零網路。"""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from app.data_sources.base import DataKind
from app.data_sources.tw import finmind_anomaly as fa
from app.data_sources.tw.finmind_anomaly import (
    FinmindGapTracker,
    finmind_missing_days,
    report_cutoff,
)

D1, D2, D3, D4 = date(2026, 11, 10), date(2026, 11, 11), date(2026, 11, 12), date(2026, 11, 13)
NOON = datetime(2026, 11, 14, 12, 0, tzinfo=fa.TPE)


@pytest.fixture(autouse=True)
def _clear_cooldown() -> None:
    fa._recent.clear()


class _Local:
    name = "finmind_local"

    def __init__(self, *, fail: Exception | None = None, delay: float = 0.0) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = fail
        self.delay = delay

    async def report_anomaly(self, **kw: Any) -> int:
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise self.fail
        self.calls.append(kw)
        return 42


def _df(days: list[date]) -> pd.DataFrame:
    return pd.DataFrame({"date": days, "close": [1.0] * len(days)})


class TestPure:
    def test_截止日_清晨前不含昨天(self) -> None:
        assert report_cutoff(datetime(2026, 11, 14, 5, 59, tzinfo=fa.TPE)) == date(2026, 11, 12)
        assert report_cutoff(datetime(2026, 11, 14, 6, 0, tzinfo=fa.TPE)) == date(2026, 11, 13)

    def test_只取別的來源補且本地沒有且已公布的交易日(self) -> None:
        provided = {D1: "finmind_local", D2: "finmind", D3: "twse_openapi", D4: "finmind"}
        got = finmind_missing_days(provided, {D1}, {D1, D2, D4}, cutoff=D4)
        assert got == [D2, D4]  # D3 不在交易日曆
        assert finmind_missing_days(provided, {D1}, None, cutoff=D2) == [D2]  # 截止日之後不算

    def test_兩道防線各自獨立有效(self) -> None:
        # 來源排序若讓別的來源先提供 D2,但本地其實也有 D2 → 不是缺資料,不可回報
        assert finmind_missing_days({D2: "finmind"}, {D2}, None, cutoff=D4) == []
        # 本地提供的日子即使沒被記進 local_days(例如日期型別不同)也不可回報成缺
        assert finmind_missing_days({D2: "finmind_local"}, set(), None, cutoff=D4) == []


class TestTracker:
    def _tracker(self, symbol: str = "2330", **kw: Any) -> FinmindGapTracker:
        return FinmindGapTracker(dataset="TaiwanStockPrice", symbol=symbol, cal_days=None, **kw)

    async def test_本地缺日即回報且內容正確(self) -> None:
        loc = _Local()
        t = self._tracker()
        t.saw(loc, _df([D1, D3]))
        t.saw(MagicMock(name="finmind"), _df([D1, D2, D3]))  # 非本地來源不影響 local_days
        rid = await t.report({D1: "finmind_local", D2: "finmind", D3: "finmind_local"}, now=NOON)
        assert rid == 42
        (call,) = loc.calls
        assert call["reporter"] == "tradingagents" and call["dataset"] == "TaiwanStockPrice"
        assert (call["date_from"], call["date_to"], call["kind"]) == (D2, D2, "MISSING_DAYS")
        assert call["detail"]["days"] == ["2026-11-11"]
        assert call["detail"]["symbols"] == ["2330"] and call["detail"]["filled_by"] == ["finmind"]

    async def test_finmind完全沒這檔不回報(self) -> None:
        loc = _Local()
        t = self._tracker()
        t.saw(loc, _df([]))  # 本地 0 列 = 覆蓋範圍不同,不是缺資料
        assert await t.report({D2: "finmind"}, now=NOON) is None
        assert loc.calls == []

    async def test_本地來源連不上不回報(self) -> None:
        t = self._tracker()  # 從未 saw(local) = 本地拋例外被跳過
        assert await t.report({D2: "finmind"}, now=NOON) is None

    async def test_指數等非個股代號不回報(self) -> None:
        loc = _Local()
        t = self._tracker(symbol="TAIEX")
        t.saw(loc, _df([D1]))
        assert await t.report({D2: "finmind"}, now=NOON) is None and loc.calls == []

    async def test_關閉開關不回報(self) -> None:
        loc = _Local()
        t = self._tracker(enabled=False)
        t.saw(loc, _df([D1]))
        assert await t.report({D2: "finmind"}, now=NOON) is None and loc.calls == []

    async def test_同一組缺日冷卻期內只回報一次(self) -> None:
        loc = _Local()
        for sym in ("2330", "2317"):
            t = self._tracker(symbol=sym)
            t.saw(loc, _df([D1]))
            await t.report({D2: "finmind"}, now=NOON)
        assert len(loc.calls) == 1

    async def test_回報失敗或逾時絕不拋例外(self, monkeypatch: pytest.MonkeyPatch) -> None:
        t = self._tracker()
        t.saw(_Local(fail=RuntimeError("permission denied")), _df([D1]))
        assert await t.report({D2: "finmind"}, now=NOON) is None
        monkeypatch.setattr(fa, "REPORT_TIMEOUT_S", 0.01)
        fa._recent.clear()
        t2 = self._tracker()
        t2.saw(_Local(delay=1.0), _df([D1]))
        assert await t2.report({D2: "finmind"}, now=NOON) is None


class _Src:
    def __init__(self, name: str, days: list[date]) -> None:
        self.name = name
        self.days = days
        self.calls: list[dict[str, Any]] = []

    async def fetch_ohlcv(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        return pd.DataFrame(
            {"date": self.days, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}
        )

    async def report_anomaly(self, **kw: Any) -> int:
        self.calls.append(kw)
        return 7


async def test_sync_ohlcv_合併時發現本地缺日即回報(monkeypatch: pytest.MonkeyPatch) -> None:
    """端到端(服務層):finmind_local 缺 D2、finmind API 補上 → 對 finmind 回報 D2,且照常寫入 3 天。"""
    from app.services.data_pipeline_service import DataPipelineService

    monkeypatch.setattr(fa, "report_cutoff", lambda _now: D4)
    local = _Src("finmind_local", [D1, D3])
    api = _Src("finmind", [D1, D2, D3])
    svc = DataPipelineService({DataKind.OHLCV: [local, api]}, MagicMock())
    svc._trading_days = AsyncMock(return_value={D1, D2, D3})  # type: ignore[method-assign]
    svc.ohlcv_repo.upsert_many = AsyncMock(side_effect=lambda batch, **_: len(batch))  # type: ignore[method-assign]
    n = await svc.sync_ohlcv("2330", "TWSE", D1, D3)
    assert n == 3
    (call,) = local.calls
    assert call["detail"]["days"] == ["2026-11-11"] and call["detail"]["filled_by"] == ["finmind"]
