"""SEC XBRL → 單季財報：單季還原、股票分割、申報日、原始檔併入。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from defusedxml.common import DTDForbidden

from app.data_sources.us.sec_xbrl import (
    _Fact,
    calendar_quarter,
    known_accessions,
    merge_instance,
    parse_company_facts,
    share_basis,
    standalone_quarters,
)

pytestmark = pytest.mark.unit

Q = [("2025-01-01", "2025-03-31"), ("2025-04-01", "2025-06-30"), ("2025-07-01", "2025-09-30")]


def _d(s: str) -> date:
    return date.fromisoformat(s)


def _facts() -> dict[str, Any]:
    """2025 全年：10-Q 只有單季損益與累計現金流，10-K 只有全年數；Q3 前 1 拆 10。"""
    gaap: dict[str, Any] = {}

    def add(concept: str, unit: str, start: str | None, end: str, val: Any, filing: tuple) -> None:
        accn, form, filed = filing
        row = {"end": end, "val": val, "accn": accn, "form": form, "filed": filed}
        if start:
            row["start"] = start
        gaap.setdefault(concept, {}).setdefault("units", {}).setdefault(unit, []).append(row)

    f1 = ("a1", "10-Q", "2025-05-01")
    f2 = ("a2", "10-Q", "2025-08-01")
    f3 = ("a3", "10-Q", "2025-11-01")
    fk = ("a4", "10-K", "2026-02-15")
    y0 = "2025-01-01"
    for (start, end), filing, ni, ytd_cf in zip(
        Q, (f1, f2, f3), (100, 200, 300), (110, 330, 660), strict=True
    ):
        add("NetIncomeLoss", "USD", start, end, ni, filing)
        add("Revenues", "USD", start, end, ni * 10, filing)
        add("NetCashProvidedByUsedInOperatingActivities", "USD", y0, end, ytd_cf, filing)
        add("PaymentsToAcquirePropertyPlantAndEquipment", "USD", y0, end, ytd_cf / 11, filing)
        add("Assets", "USD", None, end, 5000, filing)
        add(
            "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
            "USD",
            None,
            end,
            2000,
            filing,
        )
        add("MinorityInterest", "USD", None, end, 50, filing)
    add("NetIncomeLoss", "USD", y0, "2025-09-30", 600, f3)
    add("Revenues", "USD", y0, "2025-09-30", 6000, f3)
    add("NetIncomeLoss", "USD", y0, "2025-12-31", 1000, fk)
    add("Revenues", "USD", y0, "2025-12-31", 10000, fk)
    add("NetCashProvidedByUsedInOperatingActivities", "USD", y0, "2025-12-31", 1100, fk)
    add("PaymentsToAcquirePropertyPlantAndEquipment", "USD", y0, "2025-12-31", 100, fk)
    add("Assets", "USD", None, "2025-12-31", 6000, fk)
    add("StockholdersEquity", "USD", None, "2025-12-31", 2500, fk)
    eps, shares = "EarningsPerShareDiluted", "WeightedAverageNumberOfDilutedSharesOutstanding"
    # Q1、Q2 分割前：100 股；Q3 起 1000 股，並改寫上半年比較期
    for (start, end), filing, e, s in (
        (Q[0], f1, "1.0", 100),
        (Q[1], f2, "2.0", 100),
        ((y0, "2025-06-30"), f2, "3.0", 100),
        (Q[2], f3, "0.30", 1000),
        ((y0, "2025-09-30"), f3, "0.60", 1000),
        ((y0, "2025-06-30"), f3, "0.30", 1000),
        ((y0, "2025-12-31"), fk, "1.00", 1000),
    ):
        add(eps, "USD/shares", start, end, e, filing)
        add(shares, "shares", start, end, s, filing)
    return {"facts": {"us-gaap": gaap}}


def _by(rows: list[dict[str, Any]], st: str) -> dict[int, dict[str, Any]]:
    return {r["fiscal_quarter"]: r for r in rows if r["statement_type"] == st}


def test_fourth_quarter_is_full_year_minus_nine_months() -> None:
    income = _by(parse_company_facts(_facts()), "IS")
    assert [income[q]["net_income"] for q in (1, 2, 3, 4)] == [100, 200, 300, 400]
    assert income[4]["revenue"] == 4000


def test_cash_flow_is_decumulated() -> None:
    cash = _by(parse_company_facts(_facts()), "CF")
    assert [cash[q]["operating_cashflow"] for q in (1, 2, 3, 4)] == [110, 220, 330, 440]
    assert Decimal(cash[2]["payload"]["capex"]) == 20


def test_eps_before_split_is_restated_to_current_basis() -> None:
    income = _by(parse_company_facts(_facts()), "IS")
    assert [income[q]["eps"] for q in (1, 2, 3, 4)] == [
        Decimal("0.1000"),
        Decimal("0.2000"),
        Decimal("0.3000"),
        Decimal("0.4000"),
    ]


def _shares(rows: list[tuple[str, str, str, int, str]]) -> dict[str, Decimal]:
    return share_basis(
        [((_d(a), _d(b)), _Fact(Decimal(v), _d(f), accn)) for accn, a, b, v, f in rows]
    )


def test_split_counted_once_even_when_next_year_comparatives_are_restated() -> None:
    """分割後一年內，每份申報都會改寫去年同期；不可每次都再乘一次。"""
    basis = _shares(
        [
            ("q1", "2025-01-01", "2025-03-31", 100, "2025-05-01"),
            ("q2", "2025-04-01", "2025-06-30", 100, "2025-08-01"),
            ("q3", "2025-07-01", "2025-09-30", 200, "2025-11-01"),
            ("q3", "2025-01-01", "2025-06-30", 200, "2025-11-01"),
            ("q3", "2025-01-01", "2025-03-31", 200, "2025-11-01"),
            ("n1", "2026-01-01", "2026-03-31", 198, "2026-05-01"),
            ("n2", "2026-04-01", "2026-06-30", 196, "2026-08-01"),
            ("n2", "2025-04-01", "2025-06-30", 200, "2026-08-01"),
        ]
    )
    assert basis == {"q1": 1, "q2": 1, "q3": 2, "n1": 2, "n2": 2}


def test_merger_share_issuance_is_not_a_split() -> None:
    basis = _shares(
        [
            ("q1", "2025-01-01", "2025-03-31", 100, "2025-05-01"),
            ("q2", "2025-04-01", "2025-06-30", 200, "2025-08-01"),
            ("q2", "2025-01-01", "2025-03-31", 100, "2025-08-01"),
        ]
    )
    assert basis["q2"] == 1


def test_fourth_quarter_dropped_when_annual_report_recasts_history() -> None:
    """分拆後年報重編：全年減前九個月會混用兩種基準 → 留空而非給錯數字。"""
    facts = _facts()
    usd = facts["facts"]["us-gaap"]["Revenues"]["units"]["USD"]
    usd.append(
        {
            "start": "2025-01-01",
            "end": "2025-03-31",
            "val": 700,
            "accn": "a4",
            "form": "10-K",
            "filed": "2026-02-15",
        }
    )
    income = _by(parse_company_facts(facts), "IS")
    assert income[4]["revenue"] is None
    assert income[4]["net_income"] == 400


def test_mid_year_recast_drops_derived_cash_flow_only() -> None:
    """HON 型：Q3 申報改用分拆後基準，九個月減半年會得到無意義（甚至負）的值。"""
    facts = _facts()
    concept = "NetCashProvidedByUsedInOperatingActivities"
    facts["facts"]["us-gaap"][concept]["units"]["USD"].append(
        {
            "start": "2025-01-01",
            "end": "2025-03-31",
            "val": 60,
            "accn": "a3",
            "form": "10-Q",
            "filed": "2025-11-01",
        }
    )
    rows = parse_company_facts(facts)
    assert _by(rows, "CF")[3]["operating_cashflow"] is None
    assert _by(rows, "CF")[2]["operating_cashflow"] == 220
    assert _by(rows, "IS")[3]["net_income"] == 300


def test_later_recast_of_nine_months_does_not_corrupt_derived_quarter() -> None:
    """HON 型：一年後的 10-Q 以新基準改寫去年前九個月，去年第四季不可因此變動。"""
    facts = _facts()
    facts["facts"]["us-gaap"]["Revenues"]["units"]["USD"].append(
        {
            "start": "2025-01-01",
            "end": "2025-09-30",
            "val": 3000,
            "accn": "c3",
            "form": "10-Q",
            "filed": "2026-11-01",
        }
    )
    assert _by(parse_company_facts(facts), "IS")[4]["revenue"] == 4000


def test_eps_inconsistent_with_net_income_is_dropped() -> None:
    facts = _facts()
    for row in facts["facts"]["us-gaap"]["EarningsPerShareDiluted"]["units"]["USD/shares"]:
        if row["accn"] == "a3" and row["start"] == "2025-07-01":
            row["val"] = "0.90"
    assert _by(parse_company_facts(facts), "IS")[3]["eps"] is None


def test_announced_at_is_first_filing_date_not_later_restatement() -> None:
    facts = _facts()
    # 次年 10-Q 會再次揭露去年同季；公告日不可被推遲
    facts["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"].append(
        {
            "start": "2025-01-01",
            "end": "2025-03-31",
            "val": 101,
            "accn": "b1",
            "form": "10-Q",
            "filed": "2026-05-01",
        }
    )
    first = _by(parse_company_facts(facts), "IS")[1]
    assert first["announced_at"] == _d("2025-05-01")
    assert first["net_income"] == 101  # 值採最新更正


def test_equity_excludes_minority_and_liabilities_derived() -> None:
    sheet = _by(parse_company_facts(_facts()), "BS")
    assert sheet[1]["total_equity"] == 1950
    assert sheet[1]["total_liabilities"] == 3000


def test_twelve_and_sixteen_week_quarters() -> None:
    """COST 型：前三季 12 週、第四季 16 週。"""
    out = standalone_quarters(
        [
            ((_d("2025-09-01"), _d(end)), _Fact(Decimal(v), _d(filed), filed))
            for end, v, filed in (
                ("2025-11-23", 1, "2025-12-20"),
                ("2026-05-10", 6, "2026-06-05"),
                ("2026-08-30", 10, "2026-10-10"),
            )
        ]
    )
    assert out[_d("2025-11-23")] == 1
    assert out[_d("2026-08-30")] == 4


def test_calendar_quarter_absorbs_week_drift() -> None:
    assert calendar_quarter(_d("2026-04-03")) == (2026, 1)
    assert calendar_quarter(_d("2026-03-28")) == (2026, 1)
    assert calendar_quarter(_d("2027-01-01")) == (2026, 4)
    assert calendar_quarter(_d("2026-01-25")) == (2026, 1)


def test_foreign_ifrs_filer_returns_empty() -> None:
    assert parse_company_facts({"facts": {"ifrs-full": {"Assets": {}}}}) == []


INSTANCE = b"""<xbrl xmlns="http://www.xbrl.org/2003/instance" xmlns:g="http://fasb.org/us-gaap/2026"
 xmlns:x="http://xbrl.org/2006/xbrldi">
<context id="c1"><entity><identifier scheme="s">1</identifier></entity>
 <period><instant>2026-09-30</instant></period></context>
<context id="c2"><entity><identifier scheme="s">1</identifier>
 <segment><x:explicitMember dimension="d">m</x:explicitMember></segment></entity>
 <period><instant>2026-09-30</instant></period></context>
<unit id="u"><measure>iso4217:USD</measure></unit>
<g:Assets contextRef="c1" unitRef="u">900</g:Assets>
<g:Assets contextRef="c2" unitRef="u">1</g:Assets></xbrl>"""


def test_merge_instance_ignores_segment_values() -> None:
    facts: dict[str, Any] = {}
    assert merge_instance(facts, INSTANCE, accn="n1", form="10-Q", filed="2026-10-28") == 1
    rows = facts["facts"]["us-gaap"]["Assets"]["units"]["USD"]
    assert [r["val"] for r in rows] == ["900"]
    assert known_accessions(facts) == {"n1"}


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_merge_instance_rejects_dtd(encoding: str) -> None:
    """以解析器判定而非比對位元組，換編碼也不能繞過。"""
    xml = f'<?xml version="1.0" encoding="{encoding}"?><!DOCTYPE a><a/>'.encode(encoding)
    with pytest.raises(DTDForbidden):
        merge_instance({}, xml, accn="n", form="10-Q", filed="2026-10-28")
