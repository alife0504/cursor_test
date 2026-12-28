"""全市場新聞長回補：逐日寫入、單日失敗不影響其他日。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.errors import ExternalServiceError
from app.data_sources.tw.finmind_source import FinMindSource
from app.services.data_pipeline_service import DataPipelineService

pytestmark = pytest.mark.unit


def _service(monkeypatch: pytest.MonkeyPatch, bad: set[date] | None) -> DataPipelineService:
    async def fetch(_self: Any, start: date, end: date) -> list[dict[str, Any]]:
        assert start == end  # 一次一天，批次大小才有上限
        if bad is None or start in bad:
            raise ExternalServiceError(message_zh="x")
        return [{"title": "台積電大漲", "url": str(start), "published_at": datetime.now(UTC)}]

    monkeypatch.setattr(FinMindSource, "fetch_all_news", fetch)
    service = DataPipelineService(sources_by_kind={}, session=MagicMock())
    service.news_repo = MagicMock()
    service.news_repo.upsert_many_by_url = AsyncMock(side_effect=lambda items, **_: len(items))
    return service


@pytest.mark.asyncio
async def test_failed_day_does_not_abort_backfill(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(monkeypatch, {datetime.now(UTC).date() - timedelta(days=30)})
    assert await service.sync_news_bulk_tw(days_back=61) == 61  # 62 天中 1 天失敗


@pytest.mark.asyncio
async def test_all_days_failed_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ExternalServiceError):
        await _service(monkeypatch, None).sync_news_bulk_tw(days_back=3)


@pytest.mark.asyncio
async def test_bulk_prices_one_request_per_weekday_and_only_listed_symbols(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    days: list[date] = []

    async def fetch(_self: Any, day: date) -> list[dict[str, Any]]:
        days.append(day)
        if len(days) == 1:
            raise ExternalServiceError(message_zh="x")
        return [{"symbol": s, "date": day} for s in ("2330", "030001")]  # 後者為權證

    monkeypatch.setattr(FinMindSource, "fetch_all_ohlcv", fetch)
    session = MagicMock()
    session.commit = AsyncMock()
    service = DataPipelineService(sources_by_kind={}, session=session)
    service.market_repo = MagicMock()
    service.market_repo.get_active_symbols = AsyncMock(return_value={"2330"})
    service.ohlcv_repo = MagicMock()
    service.ohlcv_repo.upsert_many = AsyncMock(side_effect=lambda rows, **_: len(rows))
    out = await service.sync_ohlcv_bulk_tw(days_back=16)
    assert all(d.weekday() < 5 for d in days) and len(days) == len(set(days)) >= 11
    assert out["failed"] == [days[0].isoformat()]  # 單日失敗不中斷其他日
    assert set(out["written"].values()) == {1} and len(out["written"]) == len(days) - 1
