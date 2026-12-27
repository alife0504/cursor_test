"""Yahoo Finance RSS — 美股個股與大盤新聞主源（公開 RSS，免金鑰）。

端點：https://feeds.finance.yahoo.com/rss/2.0/headline?s=AAPL
每檔約回最近 20 則。symbol=None 時以 S&P 500（^GSPC）代表大盤新聞。
"""

from __future__ import annotations

import html
from datetime import UTC, date, datetime
from typing import Any

import feedparser
import httpx

from app.core.errors import ExternalServiceError, RateLimitError
from app.core.http_client import get_async_client
from app.data_sources.base import BaseDataSource, DataKind, MarketRegion, register_data_source

MARKET_FEED_SYMBOL = "^GSPC"


@register_data_source
class YahooRSSSource(BaseDataSource):
    """Yahoo Finance RSS — 美股新聞主源。"""

    name = "yahoo_rss"
    priority = 5
    supported_regions = (MarketRegion.US,)
    supported_kinds = (DataKind.NEWS,)
    rate_limit_per_sec = 2.0
    base_url = "https://feeds.finance.yahoo.com"
    RSS_PATH = "/rss/2.0/headline"

    async def fetch_news(
        self, symbol: str | None = None, *, since: date | None = None
    ) -> list[dict[str, Any]]:
        params = {"s": symbol or MARKET_FEED_SYMBOL, "region": "US", "lang": "en-US"}
        headers = {"User-Agent": "Mozilla/5.0 (compatible; rss-reader)"}
        if self.limiter is not None:
            async with self.limiter:
                resp = await self._get(params, headers)
        else:
            resp = await self._get(params, headers)
        if resp.status_code == 429:
            raise RateLimitError(message_zh="Yahoo RSS 頻率過高", source=self.name)
        if resp.status_code != 200:
            raise ExternalServiceError(
                message_zh=f"Yahoo RSS 回應錯誤（{resp.status_code}）",
                source=self.name,
                status=resp.status_code,
            )
        out = [self._normalize(e, symbol) for e in feedparser.parse(resp.content).entries]
        return [
            it
            for it in out
            if it is not None and (since is None or it["published_at"].date() >= since)
        ]

    async def _get(self, params: dict[str, str], headers: dict[str, str]) -> httpx.Response:
        async with get_async_client(
            name=self.name, base_url=self.base_url, headers=headers
        ) as client:
            try:
                return await client.get(self.RSS_PATH, params=params)
            except httpx.RequestError as e:
                raise ExternalServiceError(
                    message_zh="Yahoo RSS 連線失敗", source=self.name, error=str(e)
                ) from e

    def _normalize(self, raw: Any, symbol: str | None) -> dict[str, Any] | None:
        title, link, parsed = raw.get("title"), raw.get("link"), raw.get("published_parsed")
        # 沒有發布時間就不收：用抓取時間頂替會讓舊聞看起來像新聞
        if not title or not link or not parsed:
            return None
        return {
            "symbol": symbol,
            "market": "NASDAQ",
            "title": html.unescape(title).strip(),
            "summary": html.unescape(raw.get("summary") or "").strip() or None,
            "url": link.split("?.tsrc=")[0],
            "published_at": datetime(*parsed[:6], tzinfo=UTC),
            "source": self.name,
        }


__all__ = ["MARKET_FEED_SYMBOL", "YahooRSSSource"]
