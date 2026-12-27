"""美股基本面比率：四季連續、自由現金流、營收年增。"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from app.agents.analysts.fundamental_analyst import _compute_ratios

pytestmark = pytest.mark.unit


def _rows(quarters: list[tuple[int, int]], capex: str | None = "10") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for y, q in quarters:
        base = {"fiscal_year": y, "fiscal_quarter": q}
        cf = {"period_end": "x"} | ({"capex": capex} if capex else {})
        out += [
            base | {"statement_type": "BS", "total_equity": "1000"},
            base | {"statement_type": "CF", "operating_cashflow": "50", "payload": cf},
            base
            | {
                "statement_type": "IS",
                "eps": "1.5",
                "net_income": "100",
                "revenue": "500",
                "payload": {"revenue_yoy_pct": "12.34"},
            },
        ]
    return out


FOUR = [(2026, 2), (2026, 1), (2025, 4), (2025, 3)]


def test_us_ratios() -> None:
    r = _compute_ratios(_rows(FOUR), [])
    assert r["eps_ttm"] == Decimal("6.0")
    assert r["roe_pct"] == 40
    assert r["fcf_ttm"] == 160
    assert r["revenue_yoy_pct"] == Decimal("12.34")


@pytest.mark.parametrize("quarters", [FOUR[:3], [(2026, 3), (2026, 2), (2025, 3), (2025, 2)]])
def test_no_ttm_when_quarters_missing(quarters: list[tuple[int, int]]) -> None:
    r = _compute_ratios(_rows(quarters), [])
    assert "eps_ttm" not in r
    assert r.get("roe_pct") is None
    assert "fcf_ttm" not in r


def test_operating_cash_flow_is_not_passed_off_as_free_cash_flow() -> None:
    assert "fcf_ttm" not in _compute_ratios(_rows(FOUR, capex=None), [])
