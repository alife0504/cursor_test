"""額度用完時逐檔任務必須延後重試，而不是直接失敗等到下週。"""

from __future__ import annotations

from typing import Any

import pytest
from celery._state import _task_stack
from celery.exceptions import Retry

from app.core.errors import ExternalServiceError, RateLimitError
from app.workers import quota_retry
from app.workers.celery_app import celery_app
from app.workers.tasks import financial

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("error", [ExternalServiceError("全部來源失敗"), RateLimitError("402")])
def test_quota_exhaustion_waits_instead_of_failing(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    async def boom(*_a: Any) -> dict[str, Any]:
        raise error

    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(financial, "_async_quarterly_one", boom)
    monkeypatch.setattr(
        "celery.canvas.Signature.apply_async", lambda self, *a, **k: sent.append(self.options)
    )
    task = financial.sync_quarterly_financial_one
    _task_stack.push(task)  # worker 執行任務時的狀態
    task.push_request(args=["2330", "TWSE"], kwargs={}, called_directly=False, retries=0)
    try:
        with pytest.raises(Retry):
            task.run("2330", "TWSE")
    finally:
        task.pop_request()
        _task_stack.pop()
    low, high = quota_retry.WAIT_SECONDS
    assert len(sent) == 1 and low <= sent[0]["countdown"] <= high


def test_wait_is_shorter_than_broker_redelivery() -> None:
    timeout = (celery_app.conf.broker_transport_options or {}).get("visibility_timeout", 3600)
    assert quota_retry.WAIT_SECONDS[1] < timeout
