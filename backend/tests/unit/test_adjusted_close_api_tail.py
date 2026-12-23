"""還原價（API 為準）：基準一致只寫近期、除權息整段重抓、重抓失敗不寫。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.core.errors import ExternalServiceError
from app.core.market_dispatcher import MarketRegion, detect_region
from app.data_sources.tw.finmind_source import FinMindSource
from app.workers.tasks import adjusted

OLD, DAY, SINCE = date(2026, 11, 20), date(2026, 11, 23), date(2021, 11, 29)
D = Decimal
ALL = {"2330", "0053", "9999", "6666", "7777", "8888"}


async def test_collect(monkeypatch) -> None:
    async def fetch(self, *, day=None, symbol=None, start=None):
        if day == OLD:
            return [
                (s, OLD, D(v))
                for s, v in {"2330": "100", "0053": "22.7", "9999": "1", "7777": "5"}.items()
            ]
        if day == DAY:
            return [(s, DAY, D("23")) for s in ("2330", "0053", "9999", "6666", "WARRANT")]
        if symbol == "9999":
            raise ExternalServiceError(message_zh="x")
        assert start == SINCE
        return [(symbol, OLD, D("22.7")), (symbol, DAY, D("23"))]

    monkeypatch.setattr(FinMindSource, "fetch_adjusted_close", fetch)
    db = {OLD: {"2330": D("100"), "0053": D("181.6"), "9999": D("2"), "7777": D("9"), "8888": D(3)}}
    series, rebased, failed = await adjusted._collect(ALL, db, [DAY], set(), SINCE)
    full = [(OLD, D("22.7")), (DAY, D("23"))]
    assert series["2330"] == [(DAY, D("23"))]  # 基準一致 → 只寫近期
    assert series["0053"] == full  # 分割 → 整段
    assert series["6666"] == full  # 新標的無錨 → 整段
    assert series["7777"] == full  # 視窗內停牌但基準已變 → 整段
    assert "9999" not in series and failed == ["9999"]  # 重抓失敗 → 完全不寫
    assert "8888" not in series  # API 已無此檔 → 保留既有值
    assert "WARRANT" not in series
    assert rebased == 3


async def test_collect_refetches_symbols_with_many_nulls(monkeypatch) -> None:
    async def fetch(self, *, day=None, symbol=None, start=None):
        return [(symbol or "2330", day or OLD, D("100"))]

    monkeypatch.setattr(FinMindSource, "fetch_adjusted_close", fetch)
    _, rebased, _ = await adjusted._collect(ALL, {OLD: {"2330": D("100")}}, [DAY], {"2330"}, SINCE)
    assert rebased == 1


async def test_collect_propagates_market_day_failure(monkeypatch) -> None:
    """全市場日抓取失敗必須拋出（任務不寫入），不可寫入不完整的視窗。"""
    monkeypatch.setattr(
        FinMindSource,
        "fetch_adjusted_close",
        AsyncMock(side_effect=ExternalServiceError(message_zh="x")),
    )
    with pytest.raises(ExternalServiceError):
        await adjusted._collect(ALL, {OLD: {}}, [DAY], set(), SINCE)


@pytest.mark.parametrize("method", ["fetch_financial", "fetch_monthly_revenue"])
async def test_full_history_calls_always_send_start_date(monkeypatch, method) -> None:
    src = FinMindSource(settings)
    call = AsyncMock(return_value=[])
    monkeypatch.setattr(src, "_call", call)
    await getattr(src, method)("8435")
    assert call.await_args.kwargs["start_date"]


def test_preferred_share_series_symbol_is_tw() -> None:
    assert detect_region("2887Z1") is MarketRegion.TW
