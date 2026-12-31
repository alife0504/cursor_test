"""逐檔任務遇上游額度用完時延後重試。

FinMind 額度以小時計、且與同機其他專案共用。長期關機後逐檔任務一次數千個，額度用完即判失敗
的話，母任務已記為成功 → 剩下的檔要等到下週才會再抓（2026-12-31 演練：季報 1,527 檔）。
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Coroutine
from typing import Any

from celery import current_task

from app.core.errors import ExternalServiceError, RateLimitError

#: 等待秒數；上限須小於 Redis broker 的 visibility_timeout（預設 3600），否則會被重複投遞
WAIT_SECONDS = (900, 2700)
MAX_WAITS = 6


def run_or_wait(coro: Coroutine[Any, Any, dict[str, Any]]) -> dict[str, Any]:
    try:
        return asyncio.run(coro)
    except (ExternalServiceError, RateLimitError) as exc:
        # 打散重試時間，避免同時湧回再次用完額度
        wait = random.randint(*WAIT_SECONDS)  # noqa: S311 — 非安全用途
        raise current_task.retry(exc=exc, countdown=wait, max_retries=MAX_WAITS) from exc


__all__ = ["MAX_WAITS", "WAIT_SECONDS", "run_or_wait"]
