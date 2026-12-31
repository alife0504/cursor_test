"""自動補洞：缺漏判定、停機情境、派工節流。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from app.workers.celery_app import celery_app
from app.workers.tasks import self_heal
from app.workers.tasks.self_heal import (
    DATASETS,
    TAIPEI,
    _heal_daily,
    _heal_missed_schedules,
    expected_days,
    expected_revenue_month,
    find_missing,
    is_missed,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 23, 23, 50, tzinfo=TAIPEI)
TW_DAYS = [d for d in (date(2026, 11, 1) + timedelta(days=i) for i in range(53)) if d.weekday() < 5]


def _ds(key: str):
    return next(d for d in DATASETS if d.key == key)


class FakeLedger:
    def __init__(self) -> None:
        self.tries: dict[tuple[str, date], int] = {}
        self.cooling: set[str] = set()
        self.reported: set[tuple[str, date]] = set()
        self.runs: dict[str, tuple[datetime, datetime | None]] = {}

    async def last_run(self, task: str, now: datetime) -> tuple[datetime, datetime | None]:
        return self.runs.get(task, (now, None))

    async def attempts(self, key: str, day: date) -> int:
        return self.tries.get((key, day), 0)

    async def acquire(self, key: str) -> bool:
        if key in self.cooling:
            return False
        self.cooling.add(key)
        return True

    async def record(self, key: str, days: Any, ttl: int = 0) -> None:
        for d in days:
            self.tries[(key, d)] = self.tries.get((key, d), 0) + 1

    async def first_report(self, key: str, day: date) -> bool:
        if (key, day) in self.reported:
            return False
        self.reported.add((key, day))
        return True


class FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def scalars(self) -> list[Any]:
        return self.rows

    def all(self) -> list[Any]:
        return self.rows


class FakeSession:
    """交易日曆 + 各資料集筆數；outage 期間全部沒有資料。"""

    def __init__(self, outage: set[date]) -> None:
        self.outage = outage

    async def execute(self, stmt: Any, params: dict[str, Any]) -> FakeResult:
        if "trading_calendar" in str(stmt):
            return FakeResult(TW_DAYS)
        days = [NOW.date() - timedelta(days=i) for i in range(61)]
        return FakeResult([(d, 1000) for d in days if d not in self.outage])


def test_today_not_expected_before_publication() -> None:
    noon = datetime(2026, 12, 23, 12, 0, tzinfo=TAIPEI)
    assert expected_days(_ds("tw_prices"), TW_DAYS, noon)[-1] == date(2026, 12, 22)
    assert expected_days(_ds("tw_prices"), TW_DAYS, NOW)[-1] == date(2026, 12, 23)
    # 融資融券晚上才公布，當天不可判缺
    assert expected_days(_ds("tw_margin"), TW_DAYS, NOW)[-1] == date(2026, 12, 22)


def test_partial_day_counts_as_missing() -> None:
    days = TW_DAYS[:5]
    counts = dict.fromkeys(days, 2360) | {days[2]: 900}
    assert find_missing(days, counts, 0.7) == [days[2]]
    assert find_missing(days, {}, 0.7) == days


@pytest.mark.asyncio
async def test_sixteen_day_outage_is_backfilled_from_first_missing_day() -> None:
    outage = {date(2026, 12, 8) + timedelta(days=i) for i in range(15)}
    sent: dict[str, dict[str, Any]] = {}
    ledger = FakeLedger()
    report, gave_up = await _heal_daily(
        FakeSession(outage), ledger, lambda t, k: sent.update({t: k}), NOW
    )
    # 還原價只更新既有列：日K還在補時先不派，但要列為未完成
    assert set(report) == {d.key for d in DATASETS} - {"tw_adjusted"} | {"pending"}
    assert report["pending"] == ["tw_adjusted"]
    assert not any("adjusted" in t for t in sent)
    assert not gave_up
    institutional = sent["app.workers.tasks.financial.sync_institutional_bulk_tw"]
    assert NOW.date() - timedelta(days=institutional["days_back"]) < date(2026, 12, 8)


@pytest.mark.asyncio
async def test_cooldown_then_give_up_reported_once() -> None:
    ledger = FakeLedger()
    session = FakeSession({date(2026, 12, 9)})
    sent: list[str] = []

    async def tick() -> list[str]:
        return (await _heal_daily(session, ledger, lambda t, _k: sent.append(t), NOW))[1]

    await tick()
    first = len(sent)
    report, _ = await _heal_daily(session, ledger, lambda t, _k: sent.append(t), NOW)
    assert len(sent) == first  # 冷卻中不重派
    assert "tw_prices" in report["pending"]  # 也不可回報成「沒有缺漏」
    for _ in range(2):
        ledger.cooling.clear()
        await tick()
    ledger.cooling.clear()
    gave_up = await tick()
    assert "tw_prices 2026-12-09" in gave_up
    assert "tw_news 2026-12-09" in gave_up  # 新聞每天都有，缺漏必須讓人看到
    assert not any(g.startswith("us_prices") for g in gave_up)  # 可能只是美股休市
    assert await tick() == []


@pytest.mark.asyncio
async def test_no_gap_no_dispatch() -> None:
    sent: list[str] = []
    report, gave_up = await _heal_daily(
        FakeSession(set()), FakeLedger(), lambda t, _k: sent.append(t), NOW
    )
    assert (report, gave_up, sent) == ({}, [], [])


def test_expected_revenue_month() -> None:
    assert expected_revenue_month(date(2026, 12, 12)) == (2026, 11)
    assert expected_revenue_month(date(2026, 12, 11)) == (2026, 10)
    assert expected_revenue_month(date(2027, 1, 12)) == (2026, 12)
    assert expected_revenue_month(date(2027, 1, 5)) == (2026, 11)


def test_every_dispatched_task_exists_and_accepts_its_argument() -> None:
    import inspect

    celery_app.loader.import_default_modules()
    for ds in DATASETS:
        assert ds.task in celery_app.tasks, ds.key
        assert ds.arg in inspect.signature(celery_app.tasks[ds.task].run).parameters, ds.key
    assert self_heal.self_heal_data.name in {
        e["task"] for e in celery_app.conf.beat_schedule.values()
    }


def test_all_scheduled_tasks_are_registered() -> None:
    celery_app.loader.import_default_modules()
    missing = {
        k for k, e in celery_app.conf.beat_schedule.items() if e["task"] not in celery_app.tasks
    }
    assert not missing


FIN = "app.workers.tasks.financial."
WEEKLY = FIN + "sync_quarterly_financial_tw"  # 每週日 03:00


def test_missed_schedule_detection() -> None:
    from app.workers.last_success import scheduled_tasks

    weekly = scheduled_tasks()[WEEKLY]
    ok = datetime(2026, 12, 13, 3, 5, tzinfo=TAIPEI)  # 週日成功
    assert not is_missed(weekly, ok, datetime(2026, 12, 20, 2, 0, tzinfo=TAIPEI))
    assert not is_missed(weekly, ok, datetime(2026, 12, 20, 4, 0, tzinfo=TAIPEI))  # 寬限期內
    assert is_missed(weekly, ok, datetime(2026, 12, 20, 6, 0, tzinfo=TAIPEI))
    assert is_missed(weekly, ok.astimezone(UTC), NOW)  # 時區表示法不影響結果
    assert not is_missed(weekly, datetime(2026, 12, 20, 3, 5, tzinfo=TAIPEI), NOW)


@pytest.mark.asyncio
async def test_failed_weekly_job_is_retried_not_left_for_a_week() -> None:
    ledger = FakeLedger()
    sent: list[str] = []
    old = NOW - timedelta(days=16)

    ledger.runs[WEEKLY] = (old, NOW - timedelta(minutes=5))  # 開機後 beat 剛派送，仍在執行
    assert await _heal_missed_schedules(ledger, lambda t, _k: sent.append(t), NOW) == []

    ledger.runs[WEEKLY] = (old, NOW - timedelta(hours=3))  # 派送過但沒成功
    for _ in range(5):
        await _heal_missed_schedules(ledger, lambda t, _k: sent.append(t), NOW)
    assert sent == [WEEKLY] * self_heal.MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_offline_consumes_no_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    async def offline() -> bool:
        return False

    monkeypatch.setattr(self_heal, "_online", offline)
    sent: list[str] = []
    assert await self_heal.run_self_heal(NOW, lambda t, _k: sent.append(t)) == {"offline": True}
    assert sent == []


def test_half_missing_otc_market_is_detected() -> None:
    """2026-12-28 實例：上櫃少 577 檔（1776/2360 = 75%），舊門檻七成視為正常。"""
    days = TW_DAYS[:10]
    counts = dict.fromkeys(days, 2362) | {days[-1]: 1776}
    assert find_missing(days, counts, _ds("tw_prices").min_ratio) == [days[-1]]
    normal = dict.fromkeys(days, 2366) | {days[-1]: 2360}
    assert find_missing(days, normal, _ds("tw_prices").min_ratio) == []


async def test_only_transient_failures_that_later_succeeded_are_closed() -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    t0 = datetime(2026, 12, 30, 18, 0, tzinfo=TAIPEI)
    rows = [
        SimpleNamespace(id=1, task_name="ok_after", failed_at=t0),
        SimpleNamespace(id=2, task_name="ok_before", failed_at=t0),
        SimpleNamespace(id=3, task_name="never", failed_at=t0),
    ]
    oks = {
        "sched:last_ok:ok_after": (t0 + timedelta(minutes=1)).astimezone(UTC).isoformat(),
        "sched:last_ok:ok_before": (t0 - timedelta(minutes=1)).isoformat(),
    }
    ledger = SimpleNamespace(r=SimpleNamespace(get=AsyncMock(side_effect=oks.get)))
    result = MagicMock()
    result.all.return_value = rows
    session = SimpleNamespace(execute=AsyncMock(return_value=result), commit=AsyncMock())
    assert await self_heal._close_recovered_failures(session, ledger) == 1  # type: ignore[arg-type]
    assert session.execute.await_args_list[1].args[1] == {"ids": [1]}
    # 補不齊、核對不符（RuntimeError）與程式錯誤必須留給人看
    assert not {"RuntimeError", "ProgrammingError"} & set(self_heal.TRANSIENT_ERRORS)


async def test_adjusted_runs_once_prices_are_complete() -> None:
    """2026-12-31 演練：還原價與日K同時補，途中才寫入的 8,685 列沒有還原價。"""

    class OnlyAdjustedMissing(FakeSession):
        async def execute(self, stmt: Any, params: dict[str, Any]) -> FakeResult:
            full = "adjusted_close" not in str(stmt)
            return await FakeSession(set() if full else self.outage).execute(stmt, params)

    sent: list[str] = []
    report, _ = await _heal_daily(
        OnlyAdjustedMissing({date(2026, 12, 9)}), FakeLedger(), lambda t, _k: sent.append(t), NOW
    )
    assert set(report) == {"tw_adjusted"} and len(sent) == 1


@pytest.mark.parametrize(
    ("newest_after_ok", "outdated"),
    [(timedelta(hours=1), True), (timedelta(minutes=-5), True), (timedelta(hours=-2), False)],
)
async def test_metrics_recomputed_when_prices_arrive_later(
    newest_after_ok: timedelta, outdated: bool
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    ok = NOW - timedelta(hours=5)
    ledger = SimpleNamespace(r=SimpleNamespace(get=AsyncMock(return_value=ok.isoformat())))
    session = SimpleNamespace(scalar=AsyncMock(return_value=ok + newest_after_ok))
    assert await self_heal._metrics_outdated(session, ledger, NOW) is outdated  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("newest", "synced_hours_ago", "unknown"),
    [
        (NOW.date() - timedelta(days=30), 24 * 30, True),  # 關機一個月剛開機
        (NOW.date() - timedelta(days=30), None, True),
        (NOW.date() - timedelta(days=9), 1, False),  # 春節連假：剛同步過，確實沒有新交易日
        (NOW.date(), 24 * 30, False),
    ],
)
async def test_calendar_unknown(newest: date, synced_hours_ago: int | None, unknown: bool) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    ok = None if synced_hours_ago is None else NOW - timedelta(hours=synced_hours_ago)
    ledger = SimpleNamespace(r=SimpleNamespace(get=AsyncMock(return_value=ok and ok.isoformat())))
    session = SimpleNamespace(scalar=AsyncMock(return_value=newest))
    assert await self_heal._calendar_unknown(session, ledger, NOW) is unknown  # type: ignore[arg-type]


async def test_price_dependent_jobs_wait_for_prices() -> None:
    metrics = FIN + "sync_stock_metrics_tw"
    ledger = FakeLedger()
    old = NOW - timedelta(days=30)
    ledger.runs[metrics] = (old, None)
    sent: list[str] = []
    await _heal_missed_schedules(ledger, lambda t, _k: sent.append(t), NOW, prices_ready=False)
    assert metrics not in sent
    await _heal_missed_schedules(ledger, lambda t, _k: sent.append(t), NOW, prices_ready=True)
    assert metrics in sent
