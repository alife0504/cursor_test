"""還原價 API 補尾段：無還原事件接尾巴、有事件整段重抓、重抓失敗不動。"""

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

LAKE, TAIL, SINCE = date(2026, 11, 20), date(2026, 11, 23), date(2021, 11, 29)
D = Decimal


async def test_extend_from_api(monkeypatch) -> None:
    async def fetch(self, *, day=None, symbol=None, start=None):
        if day == LAKE:
            return [("2330", LAKE, D("100")), ("0053", LAKE, D("22.7")), ("9999", LAKE, D("1"))]
        if day == TAIL:
            return [(s, TAIL, D("23")) for s in ("2330", "0053", "9999", "6666", "WARRANT")]
        if symbol == "9999":
            raise ExternalServiceError(message_zh="x")
        assert start == SINCE
        return [(symbol, LAKE, D("22.7")), (symbol, TAIL, D("23"))]

    monkeypatch.setattr(FinMindSource, "fetch_adjusted_close", fetch)
    by_sym = {
        "2330": ([LAKE], [100.0]),
        "0053": ([LAKE], [181.6]),
        "9999": ([LAKE], [2.0]),
    }
    n = await adjusted._extend_from_api(
        by_sym, {"2330", "0053", "9999", "6666"}, LAKE, [TAIL], SINCE
    )
    assert n == 3
    assert by_sym["2330"] == ([LAKE, TAIL], [100.0, D("23")])  # 錨值一致 → 接尾段
    assert by_sym["0053"] == ([LAKE, TAIL], [D("22.7"), D("23")])  # 分割 → 整段取代
    assert "9999" not in by_sym  # 重抓失敗 → 本輪不寫，不混用兩種基準
    assert by_sym["6666"][0] == [LAKE, TAIL]  # 湖無此檔 → 抓整段
    assert "WARRANT" not in by_sym


async def test_extend_from_api_propagates_market_day_failure(monkeypatch) -> None:
    """全市場日抓取失敗必須拋出，否則會以過期湖值蓋回已重算的歷史。"""
    monkeypatch.setattr(
        FinMindSource,
        "fetch_adjusted_close",
        AsyncMock(side_effect=ExternalServiceError(message_zh="x")),
    )
    with pytest.raises(ExternalServiceError):
        await adjusted._extend_from_api({}, {"2330"}, LAKE, [TAIL], SINCE)


@pytest.mark.parametrize("method", ["fetch_financial", "fetch_monthly_revenue"])
async def test_full_history_calls_always_send_start_date(monkeypatch, method) -> None:
    src = FinMindSource(settings)
    call = AsyncMock(return_value=[])
    monkeypatch.setattr(src, "_call", call)
    await getattr(src, method)("8435")
    assert call.await_args.kwargs["start_date"]


def test_preferred_share_series_symbol_is_tw() -> None:
    assert detect_region("2887Z1") is MarketRegion.TW
