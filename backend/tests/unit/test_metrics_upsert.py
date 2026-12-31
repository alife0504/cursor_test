"""選股指標寫入：來源失敗保留舊值；公司轉虧（本益比消失）必須清掉舊值。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from app.services.metrics_service import MetricsService

pytestmark = pytest.mark.unit


async def test_stale_pe_is_cleared_only_when_source_responded() -> None:
    session = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())
    await MetricsService(session)._upsert([{"symbol": "5906", "pe_ratio": None}])  # type: ignore[arg-type]
    sql = " ".join(
        str(session.execute.await_args.args[0].compile(dialect=postgresql.dialect())).split()
    )
    fetched = (
        "excluded.pe_ratio IS NOT NULL OR excluded.pbr IS NOT NULL "
        "OR excluded.dividend_yield IS NOT NULL"
    )
    assert (
        f"pe_ratio = CASE WHEN ({fetched}) THEN excluded.pe_ratio ELSE stock_metrics.pe_ratio END"
        in sql
    )
    assert "market_cap = coalesce(excluded.market_cap, stock_metrics.market_cap)" in sql
