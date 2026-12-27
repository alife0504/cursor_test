"""SEC companyfacts（XBRL）→ 單季財報。純函式，不連網。

產出與台股同一基準：損益與現金流皆為**單季**、資產負債為期末值，下游四季相加即 TTM。

三個容易「不報錯但錯」的地方：
- 10-K 只有全年數、10-Q 現金流是年初累計 → 必須相減還原單季，不可直接當季值用。
- 股票分割：舊申報的 EPS 是分割前基準，直接相加會差數倍。用「同一期間在不同申報中的
  稀釋股數倍率」判定基準（併購增發不會改寫舊期間股數，不會誤判）。
- 公告日取該期**首次**出現在 10-Q/10-K 的申報日 → 可直接當 point-in-time 邊界。

季別依期末日歸到最接近的**曆年季**（非公司會計年度），同一公司各季不會撞號。
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

FORMS = frozenset({"10-Q", "10-K", "10-Q/A", "10-K/A", "10-QT", "10-KT"})
# 單季天數：COST/PEP 等 52/53 週制公司有 12 週與 16~17 週的季度
QUARTER_MIN_DAYS, QUARTER_MAX_DAYS = 70, 125
SPLIT_RATIOS = tuple(Decimal(x) for x in ("1.5", "2", "3", "4", "5", "6", "7", "8", "10"))
SPLIT_RATIOS += tuple(Decimal(x) for x in ("15", "20", "25", "30", "40", "50"))
SPLIT_TOLERANCE = Decimal("0.03")
# 相鄰兩份申報的當期股數本來就會因回購/增發小幅變動
SPLIT_JUMP_TOLERANCE = Decimal("0.15")
# 重編判定：同一期間在年報中的數字與先前申報相差逾此比例
RECAST_TOLERANCE = Decimal("0.01")
# 淨利 ÷ EPS 反推股數與申報稀釋股數的容許差
IMPLIED_SHARES_TOLERANCE = Decimal("0.12")

# ProfitLoss 含少數股權，排最後（CMI/AEP 等不標 NetIncomeLoss）
NET_INCOME = ("NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "ProfitLoss")
REVENUE = (
    "Revenues",
    "RevenuesNetOfInterestExpense",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "SalesRevenueNet",
)
DURATION_FIELDS: dict[str, tuple[str, ...]] = {
    "revenue": REVENUE,
    "gross_profit": ("GrossProfit",),
    "operating_income": ("OperatingIncomeLoss",),
    "net_income": NET_INCOME,
    "operating_cashflow": (
        "NetCashProvidedByUsedInOperatingActivities",
        "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
    ),
    "investing_cashflow": (
        "NetCashProvidedByUsedInInvestingActivities",
        "NetCashProvidedByUsedInInvestingActivitiesContinuingOperations",
    ),
    "financing_cashflow": (
        "NetCashProvidedByUsedInFinancingActivities",
        "NetCashProvidedByUsedInFinancingActivitiesContinuingOperations",
    ),
    "capex": (
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsToAcquireProductiveAssets",
        "PaymentsForConstructionInProcess",
    ),
}
# 部分公司只標「繼續營業單位」每股盈餘（ABNB/GD/MNST）；與淨利不符者由反推股數檢查剔除
EPS = (
    "EarningsPerShareDiluted",
    "EarningsPerShareBasicAndDiluted",
    "IncomeLossFromContinuingOperationsPerDilutedShare",
)
DILUTED_SHARES = "WeightedAverageNumberOfDilutedSharesOutstanding"
EQUITY = "StockholdersEquity"
EQUITY_WITH_NCI = "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"

Span = tuple[date, date]


@dataclass(frozen=True)
class _Fact:
    value: Decimal
    filed: date
    accn: str


def _entries(gaap: dict[str, Any], concept: str, unit: str) -> list[dict[str, Any]]:
    rows = ((gaap.get(concept) or {}).get("units") or {}).get(unit) or []
    return [r for r in rows if r.get("form") in FORMS and r.get("val") is not None]


def _latest(entries: list[tuple[Any, _Fact]]) -> dict[Any, _Fact]:
    """同一期間多次申報 → 取最後申報（含更正）。"""
    out: dict[Any, _Fact] = {}
    for key, fact in sorted(entries, key=lambda x: x[1].filed):
        out[key] = fact
    return out


def _durations(gaap: dict[str, Any], concept: str, unit: str = "USD") -> list[tuple[Span, _Fact]]:
    return [
        (
            (date.fromisoformat(r["start"]), date.fromisoformat(r["end"])),
            _Fact(Decimal(str(r["val"])), date.fromisoformat(r["filed"]), r["accn"]),
        )
        for r in _entries(gaap, concept, unit)
        if r.get("start")
    ]


def _instants(gaap: dict[str, Any], concept: str) -> dict[date, Decimal]:
    rows = [
        (
            date.fromisoformat(r["end"]),
            _Fact(Decimal(str(r["val"])), date.fromisoformat(r["filed"]), r["accn"]),
        )
        for r in _entries(gaap, concept, "USD")
    ]
    return {end: f.value for end, f in _latest(rows).items()}


def _is_quarter(days: int) -> bool:
    return QUARTER_MIN_DAYS <= days <= QUARTER_MAX_DAYS


def standalone_quarters(entries: list[tuple[Span, _Fact]]) -> dict[date, Decimal]:
    """把「單季 / 半年 / 九個月 / 全年」混合的期間值還原成單季（鍵為期末日）。

    直接揭露的單季取最後申報值（含更正）。需相減者，兩邊都取**該期首次申報當時**的數字：
    日後申報會改寫去年同期（分拆、停業部門），混用不同時點的值會得到無意義的差額。
    """
    latest = _latest(entries)
    out: dict[date, Decimal] = {}
    direct: dict[date, tuple[int, date]] = {}
    for (start, end), fact in latest.items():
        days = (end - start).days
        if _is_quarter(days):
            score = abs(days - 91)
            if end not in direct or score < direct[end][0]:
                direct[end] = (score, start)
                out[end] = fact.value

    first: dict[Span, _Fact] = {}
    for span, fact in sorted(entries, key=lambda x: x[1].filed):
        first.setdefault(span, fact)
    for (start, end), whole in first.items():
        if end in out or (end - start).days <= QUARTER_MAX_DAYS:
            continue
        known = _latest([(k, f) for k, f in entries if f.filed <= whole.filed])
        prev = [e for (s, e) in known if s == start and _is_quarter((end - e).days)]
        if prev:
            out[end] = whole.value - known[(start, max(prev))].value
            continue
        # 沒有累計數可減：全年減去年度內三個單季
        inside = [
            f.value
            for (s, e), f in known.items()
            if s >= start and e < end and _is_quarter((e - s).days)
        ]
        if len(inside) == 3 and 350 <= (end - start).days <= 380:
            out[end] = whole.value - sum(inside, Decimal(0))
    return out


def _snap_split(ratio: Decimal) -> Decimal:
    """股數倍率貼近整數分割比才視為分割；其餘視為一般股數變動（回 1）。"""
    for r in SPLIT_RATIOS:
        for cand in (r, 1 / r):
            if abs(ratio / cand - 1) <= SPLIT_TOLERANCE:
                return cand
    return Decimal(1)


def share_basis(shares: list[tuple[Span, _Fact]]) -> dict[str, Decimal]:
    """每份申報的股數基準（累計分割倍率，依申報順序）。

    分割須兩項同時成立：①與前一份申報相比，當期股數跳升約 N 倍；②同一舊期間的股數也被改寫
    成 N 倍。只有①是併購增發，只有②是前一年就已分割（去年同期比較數），都不可再乘一次。
    """
    by_accn: dict[str, dict[Span, Decimal]] = {}
    filed: dict[str, date] = {}
    for span, fact in shares:
        if fact.value > 0:
            by_accn.setdefault(fact.accn, {})[span] = fact.value
            filed[fact.accn] = fact.filed
    basis: dict[str, Decimal] = {}
    seen: dict[Span, Decimal] = {}
    current, previous = Decimal(1), None
    for accn in sorted(by_accn, key=lambda a: (filed[a], a)):
        spans = by_accn[accn]
        # 當期股數：期末最近、期間最短者
        own = spans[max(spans, key=lambda k: (k[1], k[0]))]
        if previous is not None:
            restated = {_snap_split(v / seen[k]) for k, v in spans.items() if k in seen}
            jump = own / previous
            for ratio in sorted(restated - {Decimal(1)}):
                if abs(jump / ratio - 1) <= SPLIT_JUMP_TOLERANCE:
                    current *= ratio
                    break
        basis[accn] = current
        previous = own
        seen.update(spans)
    return basis


def _eps_quarters(
    gaap: dict[str, Any], net_income: dict[date, Decimal | None]
) -> dict[date, Decimal | None]:
    """單季稀釋 EPS，統一換算到最新股數基準，並以淨利反推股數驗證。"""
    share_facts = _durations(gaap, DILUTED_SHARES, "shares")
    basis = share_basis(share_facts)
    latest_basis = list(basis.values())[-1] if basis else Decimal(1)
    # 同一公司年報與季報可能用不同標籤 → 以（期間, 申報）合併後再還原單季
    merged: dict[tuple[Span, str], _Fact] = {}
    for concept in EPS:
        for span, f in _durations(gaap, concept, "USD/shares"):
            value = f.value * basis.get(f.accn, latest_basis) / latest_basis
            merged.setdefault((span, f.accn), _Fact(value, f.filed, f.accn))
    entries = [(span, f) for (span, _), f in merged.items()]
    out: dict[date, Decimal | None] = {
        end: v.quantize(Decimal("0.0001")) for end, v in standalone_quarters(entries).items()
    }

    # 各期末最接近單季的稀釋股數（最新基準）
    reported: dict[date, tuple[int, Decimal]] = {}
    for (start, end), f in _latest(share_facts).items():
        days = (end - start).days
        if f.accn in basis and (end not in reported or days < reported[end][0]):
            reported[end] = (days, f.value * latest_basis / basis[f.accn])
    for end, eps in out.items():
        ni = net_income.get(end)
        if eps is None or ni is None or end not in reported or abs(eps) < Decimal("0.10"):
            continue  # EPS 太小時四捨五入誤差主導，反推無意義
        expected = reported[end][1]
        if expected > 0 and abs(ni / eps / expected - 1) > IMPLIED_SHARES_TOLERANCE:
            out[end] = None
    return out


def _recast_ends(entries: list[tuple[Span, _Fact]]) -> set[date]:
    """年報把舊期間重編過（分拆/停業部門）的會計年度末。

    此時「全年 − 前九個月」混用兩種基準，相減結果無意義。
    """
    out: set[date] = set()
    history: dict[Span, Decimal] = {}
    for accn_filed in sorted({(f.filed, f.accn) for _, f in entries}):
        batch = {span: f.value for span, f in entries if (f.filed, f.accn) == accn_filed}
        annual = [end for (start, end) in batch if (end - start).days > 340]
        changed = any(
            history.get(span) and abs(v / history[span] - 1) > RECAST_TOLERANCE
            for span, v in batch.items()
        )
        if annual and changed:
            out.add(max(annual))
        history.update(batch)
    return out


def _flow(gaap: dict[str, Any], concept: str) -> dict[date, Decimal | None]:
    """單季流量；第四季因重編而不可相減時為 None。"""
    entries = _durations(gaap, concept)
    recast = _recast_ends(entries)
    direct = {end for (start, end), _ in entries if _is_quarter((end - start).days)}
    return {
        end: None if end in recast and end not in direct else v
        for end, v in standalone_quarters(entries).items()
    }


def calendar_quarter(period_end: date) -> tuple[int, int]:
    """期末日 → 最接近的曆年季。往前推 15 天吸收 52/53 週制的飄移（4/3 結束仍算 Q1）。"""
    d = period_end - timedelta(days=15)
    return d.year, (d.month - 1) // 3 + 1


def _first_filed(gaap: dict[str, Any], concepts: tuple[str, ...]) -> dict[date, date]:
    out: dict[date, date] = {}
    for c in concepts:
        for r in _entries(gaap, c, "USD"):
            end, filed = date.fromisoformat(r["end"]), date.fromisoformat(r["filed"])
            if end not in out or filed < out[end]:
                out[end] = filed
    return out


def _yoy(series: dict[date, Decimal | None], end: date) -> Decimal | None:
    prior = next((v for e, v in series.items() if 350 <= (end - e).days <= 380), None)
    current = series.get(end)
    if prior is None or current is None or prior <= 0:
        return None
    return ((current / prior - 1) * 100).quantize(Decimal("0.01"))


def known_accessions(facts: dict[str, Any]) -> set[str]:
    """companyfacts 已收錄的申報編號（以總資產為準：每份 10-Q/10-K 必有）。"""
    gaap = (facts.get("facts") or {}).get("us-gaap") or {}
    return {r["accn"] for r in _entries(gaap, "Assets", "USD")}


def merge_instance(facts: dict[str, Any], xml: bytes, *, accn: str, form: str, filed: str) -> int:
    """把單份申報的 XBRL 原始檔併入 companyfacts，回併入筆數。

    SEC 的彙總 API 偶爾漏收個別申報（2026-12 實測 AEP/C/CEG/EXC/ROST 缺 1~3 季），
    申報本身是齊的。只取不帶維度（segment/scenario）的合併報表數字。
    """
    if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:  # XBRL 不含 DTD；拒絕以防實體展開攻擊
        raise ValueError("XBRL 檔含 DTD，拒絕解析")
    root = ET.fromstring(xml)  # noqa: S314 - 已排除 DTD/ENTITY
    periods: dict[str, dict[str, str]] = {}
    units: dict[str, str] = {}
    for el in root:
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "context":
            texts = {c.tag.rsplit("}", 1)[-1]: (c.text or "").strip() for c in el.iter()}
            if "segment" in texts or "scenario" in texts:
                continue
            if "instant" in texts:
                periods[el.attrib["id"]] = {"end": texts["instant"]}
            elif "startDate" in texts:
                periods[el.attrib["id"]] = {"start": texts["startDate"], "end": texts["endDate"]}
        elif tag == "unit":
            measures = [
                (m.text or "").rsplit(":", 1)[-1] for m in el.iter() if m.tag.endswith("}measure")
            ]
            units[el.attrib["id"]] = "/".join(measures)
    gaap = facts.setdefault("facts", {}).setdefault("us-gaap", {})
    merged = 0
    for el in root:
        ns, _, concept = el.tag.rpartition("}")
        period = periods.get(el.attrib.get("contextRef", ""))
        unit = units.get(el.attrib.get("unitRef", ""))
        val = (el.text or "").strip()
        if "/us-gaap/" not in ns or period is None or unit is None or not val:
            continue
        row = {**period, "val": val, "accn": accn, "form": form, "filed": filed}
        gaap.setdefault(concept, {}).setdefault("units", {}).setdefault(unit, []).append(row)
        merged += 1
    return merged


def parse_company_facts(facts: dict[str, Any], *, quarters: int = 12) -> list[dict[str, Any]]:
    """companyfacts JSON → financial_statements 列（IS/BS/CF 各一列）。

    以 IFRS 申報的外國發行人（20-F）沒有 us-gaap 季資料 → 回空 list。
    """
    gaap = (facts.get("facts") or {}).get("us-gaap") or {}
    fields: dict[str, dict[date, Decimal | None]] = {}
    for name, concepts in DURATION_FIELDS.items():
        merged: dict[date, Decimal | None] = {}
        for c in concepts:
            for end, v in _flow(gaap, c).items():
                known = merged.setdefault(end, v)
                # 資本支出取最大者：公用事業（AEP）主要列在建工程，其他標籤只是一小部分
                if name == "capex" and v is not None and known is not None:
                    merged[end] = max(known, v)
        fields[name] = merged
    fields["eps"] = _eps_quarters(gaap, fields["net_income"])

    for end, cost in _flow(gaap, "CostOfRevenue").items():
        revenue = fields["revenue"].get(end)
        if revenue is not None and cost is not None:
            fields["gross_profit"].setdefault(end, revenue - cost)

    assets = _instants(gaap, "Assets")
    equity = _instants(gaap, EQUITY)
    equity_all = _instants(gaap, EQUITY_WITH_NCI)
    minority = _instants(gaap, "MinorityInterest")
    liabilities = _instants(gaap, "Liabilities")
    for end, total in assets.items():
        whole = equity_all.get(end, equity.get(end))
        if whole is not None:
            liabilities.setdefault(end, total - whole)
            equity.setdefault(end, whole - minority.get(end, Decimal(0)))
    fields["total_assets"] = dict(assets)
    fields["total_equity"] = dict(equity)
    fields["total_liabilities"] = dict(liabilities)

    filed = {
        "IS": _first_filed(gaap, NET_INCOME),
        "BS": _first_filed(gaap, ("Assets",)),
        "CF": _first_filed(gaap, DURATION_FIELDS["operating_cashflow"]),
    }
    columns = {
        "IS": ("revenue", "gross_profit", "operating_income", "net_income", "eps"),
        "BS": ("total_assets", "total_liabilities", "total_equity"),
        "CF": ("operating_cashflow", "investing_cashflow", "financing_cashflow"),
    }
    key_field = {"IS": "net_income", "BS": "total_assets", "CF": "operating_cashflow"}

    out: dict[tuple[int, int, str], dict[str, Any]] = {}
    for end in sorted(fields["net_income"])[-quarters:]:
        year, quarter = calendar_quarter(end)
        for st, cols in columns.items():
            if end not in fields[key_field[st]] or end not in filed[st]:
                continue
            payload: dict[str, Any] = {"period_end": end.isoformat(), "currency": "USD"}
            if st == "IS" and (yoy := _yoy(fields["revenue"], end)) is not None:
                payload["revenue_yoy_pct"] = str(yoy)
            if st == "CF" and fields["capex"].get(end) is not None:
                payload["capex"] = str(fields["capex"][end])
            out[(year, quarter, st)] = {
                "fiscal_year": year,
                "fiscal_quarter": quarter,
                "statement_type": st,
                "announced_at": filed[st][end],
                "payload": payload,
                "source": "sec_edgar",
                **{c: fields[c].get(end) for c in cols},
            }
    return list(out.values())


__all__ = [
    "calendar_quarter",
    "known_accessions",
    "merge_instance",
    "parse_company_facts",
    "share_basis",
    "standalone_quarters",
]
