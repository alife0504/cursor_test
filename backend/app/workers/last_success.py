"""記錄每個排程任務的「最後派送」與「最後成功」時間（Redis）。

beat 只知道自己派送過，不知道任務有沒有成功：每週一次的季報若在剛開機、網路未通時失敗，
下次就是一週後。self_heal 以此判斷「該跑而沒成功」並補跑。
"""

from __future__ import annotations

from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

import redis
from celery import signals
from celery.schedules import crontab

from app.core.config import settings
from app.core.logging_config import get_logger
from app.core.redis_client import RedisDB

logger = get_logger(__name__)

OK_PREFIX = "sched:last_ok:"
SENT_PREFIX = "sched:last_sent:"


@lru_cache(maxsize=1)
def _client() -> redis.Redis:
    return redis.Redis.from_url(
        settings.redis_url(db=RedisDB.CACHE),
        decode_responses=True,
        socket_timeout=3.0,
        socket_connect_timeout=3.0,
    )


@lru_cache(maxsize=1)
def scheduled_tasks() -> dict[str, crontab]:
    """任務名 → crontab（不含每 10 秒的盤中累積）。"""
    from app.workers.celery_app import celery_app

    return {
        e["task"]: e["schedule"]
        for e in celery_app.conf.beat_schedule.values()
        if isinstance(e["schedule"], crontab)
    }


@lru_cache(maxsize=1)
def _tracked() -> frozenset[str]:
    """beat 會派送的全部任務（含盤中累積）。"""
    from app.workers.celery_app import celery_app

    return frozenset(e["task"] for e in celery_app.conf.beat_schedule.values())


def _mark(prefix: str, task: str) -> None:
    if task not in _tracked():
        return
    try:
        _client().set(prefix + task, datetime.now(UTC).isoformat())
    except redis.RedisError as exc:  # 紀錄失敗不可影響任務本身
        logger.warning("last_success.mark_failed", task_name=task, error=str(exc))


@signals.before_task_publish.connect
def _on_publish(sender: Any = None, **_: Any) -> None:
    _mark(SENT_PREFIX, str(sender))


@signals.task_success.connect
def _on_success(sender: Any = None, **_: Any) -> None:
    _mark(OK_PREFIX, str(getattr(sender, "name", "")))
