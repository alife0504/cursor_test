"""NewsRepository — news_metadata CRUD。

依 PLAN.md 第 ADR-002（向量分離儲存 — 向量在 Qdrant，元資料在 PG）。

P5 範圍：
- list_by_symbol(symbol, since, limit)
- upsert_many_by_url(items): URL 作為自然 dedupe key
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import insert, select

from app.core.logging_config import get_logger
from app.models.news import Announcement, NewsMetadata
from app.repos.base import BaseRepository

logger = get_logger(__name__)


class NewsRepository(BaseRepository):
    async def list_by_symbol(
        self,
        symbol: str | None,
        *,
        since: datetime | None = None,
        limit: int = 50,
    ) -> list[NewsMetadata]:
        stmt = select(NewsMetadata)
        if symbol is not None:
            stmt = stmt.where(NewsMetadata.symbol == symbol)
        if since is not None:
            stmt = stmt.where(NewsMetadata.published_at >= since)
        stmt = stmt.order_by(NewsMetadata.published_at.desc()).limit(limit)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def upsert_many_by_url(
        self, items: list[dict[str, Any]], *, commit: bool = False, per_symbol: bool = False
    ) -> int:
        """以 url 為自然 dedupe key — 同 url 視為同一則新聞。

        因 news_metadata 沒有 url unique constraint（vector point id 在 Qdrant），
        本方法以「查 url 是否存在 → 不存在才 insert」做去重。
        若 caller 想嚴格 atomic，可在 P6 改加 unique index。

        per_symbol=True：同一篇報導可分別掛在多檔股票下（以 symbol+url 去重）。
        美股個股 RSS 用：否則 AAPL 先收到的文章，NVDA 就永遠看不到。

        Returns: 新增筆數（已存在不重複 insert）。
        """
        if not items:
            return 0

        # 先查現有 URL（避免 N+1，批次查一次）
        urls = [it.get("url") for it in items if it.get("url")]
        existing_urls: set[Any] = set()
        if urls:
            stmt = select(NewsMetadata.url, NewsMetadata.symbol).where(NewsMetadata.url.in_(urls))
            result = await self.session.execute(stmt)
            existing_urls = {(u, s) if per_symbol else u for u, s in result.all() if u}

        inserted = 0
        for raw in items:
            url = raw.get("url")
            key = (url, raw.get("symbol")) if per_symbol else url
            if url and key in existing_urls:
                continue
            entry = NewsMetadata(
                id=raw.get("id") or uuid.uuid4(),
                symbol=raw.get("symbol"),
                market=raw.get("market"),
                title=raw.get("title", ""),
                summary=raw.get("summary"),
                source=raw.get("source"),
                url=url,
                author=raw.get("author"),
                published_at=raw.get("published_at"),
                sentiment=raw.get("sentiment", "unknown"),
                sentiment_score=raw.get("sentiment_score"),
                qdrant_collection=raw.get("qdrant_collection"),
                qdrant_point_id=raw.get("qdrant_point_id"),
                word_count=raw.get("word_count"),
                extra_meta=raw.get("extra_meta"),
            )
            self.session.add(entry)
            inserted += 1
            if url:
                existing_urls.add(key)
        if commit:
            await self.session.commit()
        return inserted


class AnnouncementRepository(BaseRepository):
    """announcements 表 — Phase 10 提供「依股票列出近期重大訊息」介面。"""

    async def list_by_symbol(
        self,
        symbol: str,
        *,
        since: datetime | None = None,
        limit: int = 50,
    ) -> list[Announcement]:
        stmt = select(Announcement).where(Announcement.symbol == symbol)
        if since is not None:
            stmt = stmt.where(Announcement.published_at >= since)
        stmt = stmt.order_by(Announcement.published_at.desc()).limit(limit)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def upsert_many(self, items: list[dict[str, Any]], *, commit: bool = False) -> int:
        """重大訊息 upsert。無自然 url → 以 (symbol, published_at, title) 去重
        （announcements 無 unique constraint，故查存在後只 insert 新的）。
        """
        if not items:
            return 0
        clean = [
            it
            for it in items
            if it.get("symbol") and it.get("title") and it.get("published_at") is not None
        ]
        if not clean:
            return 0
        # 查既有 (symbol, published_at, title)
        seen: set[tuple[str, Any, str]] = set()
        symbols = list({it["symbol"] for it in clean})
        existing = await self.session.execute(
            select(Announcement.symbol, Announcement.published_at, Announcement.title).where(
                Announcement.symbol.in_(symbols)
            )
        )
        for s, p, t in existing.all():
            seen.add((s, p, t))

        to_insert = []
        for it in clean:
            key = (it["symbol"], it["published_at"], it["title"])
            if key in seen:
                continue
            seen.add(key)
            to_insert.append(
                {
                    "symbol": it["symbol"],
                    "market": it.get("market", "TWSE"),
                    "announcement_type": it.get("announcement_type"),
                    "title": it["title"],
                    "content": it.get("content"),
                    "url": it.get("url"),
                    "published_at": it["published_at"],
                    "extra_meta": it.get("extra_meta"),
                }
            )
        if not to_insert:
            return 0
        await self.session.execute(insert(Announcement), to_insert)
        if commit:
            await self.session.commit()
        return len(to_insert)


__all__ = ["AnnouncementRepository", "NewsRepository"]
