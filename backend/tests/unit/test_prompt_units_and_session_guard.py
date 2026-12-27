"""籌碼單位（股→張）、盤中休市判斷、未設金鑰來源略過的回歸測試。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.agents.analysts.chip_analyst import (
    _fmt_lots,
    _format_chip_momentum,
    _format_inst_table,
)
from app.agents.prompts_loader import load_prompt
from app.data_sources.us.alpha_vantage_source import AlphaVantageSource
from app.services.market_service import MarketService, _intraday_may_trade

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("shares", "lots"),
    [
        (Decimal("3014681"), "3,015"),  # 2330 於 2026-12-24 的外資淨買超
        ("-3410843", "-3,411"),
        (0, "0"),
        (None, "無資料"),
    ],
)
def test_shares_are_converted_to_lots(shares: object, lots: str) -> None:
    assert _fmt_lots(shares) == lots


def test_institutional_table_and_momentum_use_lots() -> None:
    table = _format_inst_table(
        [
            {
                "date": "2026-12-24",
                "foreign_net": 3014681,
                "trust_net": 134312,
                "dealer_net": 652926,
            }
        ]
    )
    assert "| 2026-12-24 | 3,015 | 134 | 653 | 3,802 |" in table
    assert "外資淨(張)" in table
    text = _format_chip_momentum({"foreign_net_5d": Decimal("5902776")})
    assert text == "外資近5日淨額 5,903 張"


def test_prompt_templates_state_units() -> None:
    assert "單位：張" in load_prompt("chip_analyst_user_template")
    assert "{avg_volume} 股" in load_prompt("market_analyst_user_tw_template")


@pytest.mark.parametrize(
    ("sym", "when", "expected"),
    [
        ("TAIEX", "2026-12-24 09:00", True),
        ("TAIEX", "2026-12-24 13:30", True),
        ("TAIEX", "2026-12-24 15:30", False),
        ("TAIEX", "2026-12-26 10:00", False),  # 週六
        ("TXF", "2026-12-24 08:45", True),
        ("TXF", "2026-12-24 13:45", True),
        ("TXF", "2026-12-24 14:20", False),
        ("TXF", "2026-12-24 15:00", True),
        ("TXF", "2026-12-24 23:59", True),
        ("TXF", "2026-12-25 05:00", True),
        ("TXF", "2026-12-25 06:00", False),
        ("TXF", "2026-12-26 04:59", True),  # 週五夜盤延續到週六凌晨
        ("TXF", "2026-12-26 23:41", False),  # 週六深夜（實際發生空打的時點）
        ("TXF", "2026-12-27 03:00", False),  # 週日凌晨
        ("TXF", "2026-12-28 03:00", False),  # 週一凌晨：週日無夜盤
    ],
)
def test_intraday_may_trade(sym: str, when: str, expected: bool) -> None:
    assert _intraday_may_trade(sym, datetime.fromisoformat(when)) is expected


async def test_accumulate_does_not_fetch_when_closed(monkeypatch) -> None:
    import app.services.market_service as mod

    monkeypatch.setattr(mod, "_intraday_may_trade", lambda *_: False)
    svc = MarketService(None)  # type: ignore[arg-type]

    async def _boom(_sym: str):
        raise AssertionError("休市不應對外抓取")

    monkeypatch.setattr(svc, "_intraday_snapshot", _boom)
    await svc.accumulate_intraday_point("TXF")


def test_alpha_vantage_without_key_is_not_configured() -> None:
    src = AlphaVantageSource(SimpleNamespace(ALPHA_VANTAGE_API_KEY=None))  # type: ignore[arg-type]
    assert src.is_configured is False
