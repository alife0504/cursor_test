"""以證交所／櫃買中心官方盤後表逐檔核對我方台股資料（第二來源）。

筆數齊全不代表數值正確；FinMind 與官方是兩條獨立路徑，兩邊一致才算確認。
2026-12-28 首次核對 12/10、12/22 六張表共約 1.3 萬檔次：數值零差異。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

Values = tuple[Decimal | None, ...]
Table = dict[str, Values]


@dataclass(frozen=True)
class OfficialTable:
    dataset: str  # prices / institutional / margin
    market: str
    url: str
    #: 用來在回應的多張表中認出目標表的欄名
    marker: str
    #: 各比對值由哪些欄位相加而得（索引）
    columns: tuple[tuple[int, ...], ...]
    #: 欄位數；官方改版時立即失敗，而不是拿錯欄位比對
    width: int

    def url_for(self, day: date) -> str:
        return self.url.format(compact=day.strftime("%Y%m%d"), slash=day.strftime("%Y/%m/%d"))


_TWSE = "https://www.twse.com.tw/rwd/zh"
_TPEX = "https://www.tpex.org.tw/www/zh-tw"

#: 比對值順序 — prices: 開高低收量；institutional: 外資/投信/自營淨額；margin: 資餘/券餘/資買/資賣
TABLES: tuple[OfficialTable, ...] = (
    OfficialTable(
        "prices",
        "TWSE",
        _TWSE + "/afterTrading/MI_INDEX?date={compact}&type=ALLBUT0999&response=json",
        "收盤價",
        ((5,), (6,), (7,), (8,), (2,)),
        16,
    ),
    OfficialTable(
        "prices",
        "TPEX",
        _TPEX + "/afterTrading/dailyQuotes?date={slash}&response=json",
        "收盤",
        ((4,), (5,), (6,), (2,), (8,)),
        19,
    ),
    OfficialTable(
        "institutional",
        "TWSE",
        _TWSE + "/fund/T86?date={compact}&selectType=ALLBUT0999&response=json",
        "投信買賣超股數",
        ((4, 7), (10,), (11,)),
        19,
    ),
    OfficialTable(
        "institutional",
        "TPEX",
        _TPEX + "/insti/dailyTrade?type=Daily&sect=EW&date={slash}&response=json",
        "代號",
        ((10,), (13,), (22,)),
        24,
    ),
    OfficialTable(
        "margin",
        "TWSE",
        _TWSE + "/marginTrading/MI_MARGN?date={compact}&selectType=ALL&response=json",
        "代號",
        ((6,), (12,), (2,), (3,)),
        16,
    ),
    OfficialTable(
        "margin",
        "TPEX",
        _TPEX + "/margin/balance?date={slash}&response=json",
        "代號",
        ((6,), (14,), (3,), (4,)),
        20,
    ),
)

SQL: dict[str, str] = {
    "prices": "SELECT symbol, open, high, low, close, volume FROM stock_prices WHERE date = :d",
    "institutional": "SELECT symbol, foreign_net, trust_net, dealer_net "
    "FROM institutional_trading WHERE date = :d",
    "margin": "SELECT symbol, margin_balance, short_balance, margin_buy, margin_sell "
    "FROM margin_trading WHERE date = :d",
}


def _number(raw: Any) -> Decimal | None:
    """官方以 -- / --- 表示無成交。"""
    try:
        return Decimal(re.sub(r"[,\s]", "", str(raw)))
    except InvalidOperation:
        return None


def parse(spec: OfficialTable, payload: dict[str, Any], day: date) -> Table:
    """官方 JSON → {代號: 比對值}。日期或格式不符即 raise ValueError。"""
    if str(payload.get("date")) != day.strftime("%Y%m%d"):
        raise ValueError(f"官方回應日期不符：{payload.get('date')} != {day}")
    for t in payload.get("tables") or [payload]:
        fields = [str(f) for f in t.get("fields") or []]
        if not t.get("data") or not any(spec.marker in f for f in fields):
            continue
        if len(fields) != spec.width:
            raise ValueError(f"官方欄位數改變：{spec.dataset}/{spec.market} {len(fields)}")
        out: Table = {}
        for row in t["data"]:
            values: list[Decimal | None] = []
            for cols in spec.columns:
                parts = [_number(row[c]) for c in cols]
                known = [p for p in parts if p is not None]
                values.append(sum(known, Decimal(0)) if len(known) == len(parts) else None)
            out[str(row[0]).strip()] = tuple(values)
        return out
    raise ValueError(f"官方回應沒有 {spec.dataset}/{spec.market} 資料表")


@dataclass
class Comparison:
    matched: int = 0
    mismatched: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def compare(official: Table, ours: Table, expected: set[str]) -> Comparison:
    """expected = 我方應涵蓋的代號（名單外的權證、可轉債等不比）。"""
    out = Comparison()
    for symbol in sorted(official.keys() & expected):
        theirs = official[symbol]
        if any(v is None for v in theirs):
            continue  # 當日無成交，官方沒有價格可比
        mine = ours.get(symbol)
        if mine is None:
            if any(theirs):
                out.missing.append(symbol)
        elif mine == theirs:
            out.matched += 1
        else:
            out.mismatched.append(symbol)
    return out
