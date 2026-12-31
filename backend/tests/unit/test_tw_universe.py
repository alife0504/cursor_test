"""台股名單維護與官方核對。"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.tw_official_check import TABLES, compare, parse
from app.workers.tasks import tw_universe as U
from app.workers.tasks.self_heal import TAIPEI

pytestmark = pytest.mark.unit

DAY = date(2026, 12, 22)
TODAY = "2026-12-28"


def _info(symbol: str, kind: str, day: str = TODAY, cat: str = "半導體業") -> dict[str, Any]:
    return {
        "stock_id": symbol,
        "stock_name": f"N{symbol}",
        "type": kind,
        "date": day,
        "industry_category": cat,
    }


def test_listing_uses_latest_market_and_skips_non_stocks() -> None:
    out = U.current_listing(
        [
            _info("8908", "tpex", "2026-10-18"),
            _info("8908", "twse"),
            _info("7855", "emerging", "2026-08-11"),
            _info("7855", "twse", cat="電子工業"),
            _info("7855", "twse", cat="航運業"),
            _info("6999", "emerging"),
            _info("0000", "twse", cat="大盤"),
            _info("2330", "twse", "None"),
        ]
    )
    assert set(out) == {"8908", "7855", "6999"}
    assert out["8908"]["market"] == "TWSE"
    assert (out["7855"]["market"], out["7855"]["industry"]) == ("TWSE", "航運業")
    assert out["6999"]["market"] is None  # 興櫃不納入


class _Session:
    def __init__(self, current: list[Any]) -> None:
        self.current, self.writes, self.commit = current, [], AsyncMock()

    async def execute(self, stmt: Any, params: Any = None) -> Any:
        if str(stmt).startswith("SELECT"):
            return self.current
        self.writes.append((str(stmt).split()[0], params))
        return None


def _row(symbol: str, market: str = "TWSE", trading: bool = False) -> Any:
    return SimpleNamespace(symbol=symbol, market=market, name="x", is_active=True, trading=trading)


@pytest.mark.asyncio
async def test_stock_list_add_move_delist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(U, "MIN_LISTED", 1)
    session = _Session([_row("2330"), _row("8908", "TPEX"), _row("5371"), _row("4130")])
    session.current += [_row("9103", trading=True), _row("2887Z1", trading=True)]
    rows = [
        _info("2330", "twse"),
        _info("8908", "twse"),
        _info("7855", "twse"),
        _info("5371", "tpex", "2026-08-21"),  # 早已下市
        _info("4130", "tpex", "2026-12-24"),  # 剛漏列，暫不處理
        _info("9103", "twse", "2024-12-04"),  # 存託憑證：總表日期不更新，但仍在交易
    ]
    out = await U._sync_stock_list(session, rows)  # type: ignore[arg-type]
    assert out["added"] == {"7855": "TWSE"}
    assert out["moved"] == ["8908"]
    assert out["deactivated"] == ["5371"]


@pytest.mark.asyncio
async def test_truncated_listing_never_touches_the_list() -> None:
    session = _Session([_row("2330")])
    with pytest.raises(RuntimeError, match="不完整"):
        await U._sync_stock_list(session, [_info("2330", "twse")])  # type: ignore[arg-type]
    assert session.writes == []


def _margin_payload(day: str = "20261222", width: int = 16) -> dict[str, Any]:
    row = ["2330", "台積電", "1,522", "767", "0", "13,069", "12,824", "9", "0", "0", "0", "5", "7"]
    return {
        "date": day,
        "tables": [
            {"fields": ["項目"], "data": [["融資"]]},
            {"fields": ["代號", *["x"] * (width - 1)], "data": [[*row, "9", "0", " "]]},
        ],
    }


def test_parse_official_margin_and_reject_changed_format() -> None:
    spec = next(t for t in TABLES if (t.dataset, t.market) == ("margin", "TWSE"))
    values = tuple(map(Decimal, (12824, 7, 1522, 767)))
    assert parse(spec, _margin_payload(), DAY) == {"2330": values}
    with pytest.raises(ValueError, match="欄位數改變"):
        parse(spec, _margin_payload(width=17), DAY)
    with pytest.raises(ValueError, match="日期不符"):
        parse(spec, _margin_payload(day="20261221"), DAY)


def test_compare_reports_wrong_and_missing_but_not_untraded() -> None:
    d = Decimal
    official = {"A": (d(1),), "B": (d(2),), "C": (d(3),), "D": (None,), "W": (d(9),)}
    out = compare(official, {"A": (d("1.000000"),), "B": (d(5),)}, {"A", "B", "C", "D"})
    assert (out.matched, out.mismatched, out.missing) == (1, ["B"], ["C"])


@pytest.mark.asyncio
async def test_mismatch_is_refetched_then_reported() -> None:
    now = datetime(2026, 12, 28, 23, 0, tzinfo=TAIPEI)
    client = SimpleNamespace(
        incr=AsyncMock(side_effect=[1, 2, 3, 4]), expire=AsyncMock(), hset=AsyncMock()
    )
    ok = {"matched": 1000, "mismatched": [], "missing": []}
    bad = {"prices": ok | {"mismatched": ["2330"]}, "margin": ok}
    sent: list[Any] = []
    errors: list[str] = []
    for _ in range(4):
        report: dict[str, Any] = {"verified": [], "waiting": [], "resync": {}}
        await U._settle(client, DAY, bad, now, lambda *a: sent.append(a), report, errors)
    assert [a[0] for a in sent] == ["sync_ohlcv.sync_ohlcv_bulk_tw"] * 3
    assert sent[0][2] == {"days_back": 7}
    assert len(errors) == 1 and "2330" in errors[0]
    client.hset.assert_not_awaited()  # 不符的日子絕不標為已確認

    report = {"verified": [], "waiting": [], "resync": {}}
    half = {"prices": ok | {"missing": ["x"] * 500}}
    same_day = datetime(2026, 12, 22, 23, 0, tzinfo=TAIPEI)
    await U._settle(client, DAY, half, same_day, lambda *a: sent.append(a), report, errors)
    assert report["waiting"] == [str(DAY)]
    client.incr = AsyncMock(return_value=1)
    empty = {"prices": {"matched": 0, "mismatched": [], "missing": ["x"] * 900}}
    await U._settle(client, DAY, empty, now, lambda *a: sent.append(a), report, errors)
    assert len(sent) == 3 and report["waiting"].pop() == str(DAY)  # 剛開機整天空白 → 交給補洞
    # 拖了好幾天仍缺一部分 → 不再等，主動重抓
    await U._settle(client, DAY, half, now, lambda *a: sent.append(a), report, errors)
    assert len(sent) == 4 and report["waiting"] == [str(DAY)]
    await U._settle(client, DAY, {"prices": ok}, now, lambda *a: sent.append(a), report, errors)
    assert report["verified"] == [str(DAY)]


@pytest.mark.asyncio
async def test_official_site_hiccup_is_silent_until_it_persists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fails = iter(range(1, 10))
    client = SimpleNamespace(
        hkeys=AsyncMock(return_value=[]),
        incr=AsyncMock(side_effect=lambda _k: next(fails)),
        set=AsyncMock(return_value=True),
        aclose=AsyncMock(),
    )
    monkeypatch.setattr(U.redis_async.Redis, "from_url", lambda *a, **k: client)
    session = MagicMock()
    session.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: [DAY]))
    session.commit = AsyncMock()
    maker = MagicMock()
    maker.return_value.__aenter__ = AsyncMock(return_value=session)
    maker.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(U, "async_sessionmaker", lambda *a, **k: maker)
    monkeypatch.setattr(U, "make_worker_engine", lambda *a, **k: MagicMock(dispose=AsyncMock()))
    check = AsyncMock(side_effect=ValueError("官方回應 428"))
    now = datetime(2026, 12, 28, 23, 0, tzinfo=TAIPEI)
    for _ in range(U.MAX_FETCH_FAILS - 1):
        report = await U._run_verify(now, check)
        assert "428" in report["fetch_failed"] and report["verified"] == []
    with pytest.raises(RuntimeError, match="連續 6 次"):
        await U._run_verify(now, check)


def test_dispatched_tasks_exist() -> None:
    U.celery_app.loader.import_default_modules()
    sent: list[str] = []
    U._send_history({"7855": "TWSE"}, lambda t, *_: sent.append(t))
    for name in [*sent, *U.RESYNC.values()]:
        assert f"app.workers.tasks.{name}" in U.celery_app.tasks
