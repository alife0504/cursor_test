"""月營收 bulk 同步、成長率衍生 SQL、交易日曆自有資料補足的回歸測試。"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from app.core.config import settings
from app.core.errors import ExternalServiceError
from app.data_sources.tw.finmind_source import FinMindSource
from app.services.data_pipeline_service import DataPipelineService
from app.workers.tasks import financial, sync_ohlcv


def _row(sym: str) -> dict:
    return {
        "date": "2026-12-01",
        "stock_id": sym,
        "country": "Taiwan",
        "revenue": 100,
        "revenue_month": 11,
        "revenue_year": 2026,
    }


async def test_fetch_all_monthly_revenue_one_request_per_month(monkeypatch) -> None:
    src = FinMindSource(settings)
    call = AsyncMock(return_value=[_row("2330")])
    monkeypatch.setattr(src, "_call", call)
    out = await src.fetch_all_monthly_revenue([date(2026, 12, 1), date(2026, 11, 1)])
    assert [c.kwargs["start_date"] for c in call.await_args_list] == ["2026-12-01", "2026-11-01"]
    assert all("data_id" not in c.kwargs for c in call.await_args_list)
    assert (out[0]["symbol"], out[0]["year"], out[0]["month"]) == ("2330", 2026, 11)


async def test_fetch_all_monthly_revenue_all_failed_raises(monkeypatch) -> None:
    src = FinMindSource(settings)
    monkeypatch.setattr(src, "_call", AsyncMock(side_effect=ExternalServiceError(message_zh="x")))
    with pytest.raises(ExternalServiceError):
        await src.fetch_all_monthly_revenue([date(2026, 12, 1)])


async def test_bulk_writes_only_active_symbols(monkeypatch) -> None:
    fetch = AsyncMock(
        return_value=[{"symbol": s, "year": 2026, "month": 11, "revenue": 1} for s in ("2330", "X")]
    )
    monkeypatch.setattr(FinMindSource, "fetch_all_monthly_revenue", fetch)
    upsert = AsyncMock(side_effect=lambda rows, commit: len(rows))
    fake = SimpleNamespace(
        market_repo=SimpleNamespace(get_active_symbols=AsyncMock(return_value=["2330"])),
        financials_repo=SimpleNamespace(upsert_monthly_revenue=upsert),
    )
    assert await DataPipelineService.sync_monthly_revenue_bulk(fake, months_back=3) == 1
    assert upsert.await_args.args[0][0]["symbol"] == "2330"
    assert upsert.await_args.args[0][0]["source"] == "finmind"
    months = fetch.await_args.args[0]
    assert len(months) == 3 and all(m.day == 1 for m in months)
    assert months == sorted(set(months), reverse=True)


def _fake_engine_sm(session):
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=session)
    cm.__aexit__ = AsyncMock(return_value=False)
    return SimpleNamespace(dispose=AsyncMock()), MagicMock(return_value=cm)


async def test_growth_runs_per_year_without_nullable_param(monkeypatch) -> None:
    """裸 NULL 參數會讓 asyncpg 拋 AmbiguousParameterError；全表一次重算會撞 statement_timeout。"""
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(rowcount=5)), commit=AsyncMock()
    )
    monkeypatch.setattr(financial, "_new_engine_sm", lambda: _fake_engine_sm(session))
    res = await financial._async_derive_revenue_growth(None)
    years = [c.args[1]["year"] for c in session.execute.await_args_list]
    assert len(years) == 2 and years[1] == years[0] + 1
    assert res["updated_rows"] == 10


def _calendar_env(monkeypatch, *, lake, index_days, own_days):
    from app.data_sources.tw import finmind_local_source as fl
    from app.data_sources.tw import finmind_source as fs

    monkeypatch.setattr(settings, "FINMIND_LOCAL_ENABLED", True)
    monkeypatch.setattr(settings, "FINMIND_LOCAL_PASSWORD", MagicMock())
    monkeypatch.setattr(fl.FinMindLocalSource, "_query", lake)
    index = pd.DataFrame({"date": index_days, "close": [1] * len(index_days)})
    monkeypatch.setattr(fs.FinMindSource, "fetch_ohlcv", AsyncMock(return_value=index))
    own = MagicMock()
    own.scalars.return_value = own_days
    session = SimpleNamespace(
        execute=AsyncMock(side_effect=[own, SimpleNamespace(rowcount=1)]), commit=AsyncMock()
    )
    engine, sm = _fake_engine_sm(session)
    monkeypatch.setattr(sync_ohlcv, "make_worker_engine", lambda *a, **k: engine)
    monkeypatch.setattr(sync_ohlcv, "async_sessionmaker", lambda *a, **k: sm)
    return session


async def test_calendar_extends_with_own_dates_when_lake_is_stale(monkeypatch) -> None:
    lake = AsyncMock(return_value=[{"date": date(2026, 11, 20)}])
    session = _calendar_env(monkeypatch, lake=lake, index_days=[], own_days=[date(2026, 11, 23)])
    res = await sync_ohlcv._async_sync_trading_calendar()
    assert session.execute.await_args_list[0].args[1] == {"last": date(2026, 11, 20)}
    assert session.execute.await_args_list[1].args[1]["dates"] == [
        date(2026, 11, 20),
        date(2026, 11, 23),
    ]
    assert res == {"trading_days": 2, "inserted": 1}


async def test_calendar_knows_every_day_of_a_long_shutdown(monkeypatch) -> None:
    """關機 16 天：湖未追上、日更只抓得到近 7 天，中間的交易日仍須進日曆。"""
    missed = [date(2026, 12, d) for d in (8, 9, 10, 11, 14, 15, 16, 17, 18, 21, 22)]
    lake = AsyncMock(return_value=[{"date": date(2026, 12, 7)}])
    session = _calendar_env(monkeypatch, lake=lake, index_days=missed, own_days=missed[-4:])
    await sync_ohlcv._async_sync_trading_calendar()
    assert session.execute.await_args_list[1].args[1]["dates"] == [date(2026, 12, 7), *missed]


async def test_calendar_survives_lake_outage(monkeypatch) -> None:
    lake = AsyncMock(side_effect=OSError("refused"))
    days = [date.today()]
    session = _calendar_env(monkeypatch, lake=lake, index_days=days, own_days=[])
    await sync_ohlcv._async_sync_trading_calendar()
    assert session.execute.await_args_list[1].args[1]["dates"] == days
