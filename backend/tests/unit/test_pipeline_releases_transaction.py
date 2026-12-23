"""外部抓取期間不得持有 DB 交易（否則逾時被切斷 → connection is closed）。"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.services.data_pipeline_service import DataPipelineService


async def test_trading_days_ends_read_transaction() -> None:
    day = date(2026, 12, 23)
    session = SimpleNamespace(execute=AsyncMock(return_value=[(day,)]), commit=AsyncMock())
    svc = SimpleNamespace(session=session)
    assert await DataPipelineService._trading_days(svc, day, day) == {day}
    session.commit.assert_awaited_once()
