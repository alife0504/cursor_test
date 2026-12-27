"""追蹤中標的清單查詢。"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.stock import StockList

US_MARKETS = ("NASDAQ", "NYSE", "AMEX")


async def active_us_symbols(session: AsyncSession) -> list[str]:
    rows = await session.execute(
        select(StockList.symbol)
        .where(StockList.is_active.is_(True), StockList.market.in_(US_MARKETS))
        .order_by(StockList.symbol)
    )
    symbols = list(rows.scalars())
    await session.commit()  # 之後是長時間外部抓取，不佔交易
    return symbols
