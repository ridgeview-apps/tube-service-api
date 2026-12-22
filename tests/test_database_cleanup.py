from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.database import Base
from app.line_status.models import LineStatus, LineStatusSnapshot
from app.notifications.models import NotificationDelivery, NotificationEvent
from app.notifications.repository import PENDING_DELIVERY_STATUS, SENT_DELIVERY_STATUS
from app.operations import cleanup
from app.operations.cleanup import CLEANUP_WORKER_NAME, run_database_cleanup_if_due
from app.operations.models import WorkerRun
from app.workers.line_status_snapshot_worker import run_database_cleanup_safely

test_engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
db_session_factory = async_sessionmaker(test_engine, expire_on_commit=False)

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
CUTOFF = NOW - timedelta(days=30)
JUST_EXPIRED = CUTOFF - timedelta(seconds=1)


@pytest.fixture(autouse=True)
async def clean_database():
    async with test_engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)


def worker_run(worker_name: str, finished_at: datetime) -> WorkerRun:
    return WorkerRun(
        worker_name=worker_name,
        started_at=finished_at,
        finished_at=finished_at,
        status="success",
        processed_count=0,
    )


def event(dedupe_key: str, created_at: datetime, *delivery_statuses: str) -> NotificationEvent:
    return NotificationEvent(
        dedupe_key=dedupe_key,
        line_id="central",
        event_type="disruption_started",
        observed_at=created_at,
        severity=6,
        status_description="Severe Delays",
        created_at=created_at,
        deliveries=[
            NotificationDelivery(
                device_id=f"device-{index}",
                platform="ios",
                push_token=f"token-{index}",
                status=status,
                created_at=created_at,
                updated_at=created_at,
            )
            for index, status in enumerate(delivery_statuses)
        ],
    )


async def add(*rows: object) -> None:
    async with db_session_factory() as session:
        session.add_all(rows)
        await session.commit()


async def cleanup_now(now: datetime = NOW) -> cleanup.CleanupResult | None:
    return await run_database_cleanup_if_due(
        session_factory=db_session_factory,
        worker_run_retention_days=30,
        notification_retention_days=30,
        now=now,
    )


async def stored_worker_runs() -> list[tuple[str, int]]:
    async with db_session_factory() as session:
        runs = await session.scalars(select(WorkerRun).order_by(WorkerRun.id))
        return [(run.worker_name, run.id) for run in runs]


async def stored_event_keys() -> list[str]:
    async with db_session_factory() as session:
        return list(
            await session.scalars(
                select(NotificationEvent.dedupe_key).order_by(NotificationEvent.id)
            )
        )


async def stored_delivery_statuses() -> list[str]:
    async with db_session_factory() as session:
        return list(
            await session.scalars(
                select(NotificationDelivery.status).order_by(NotificationDelivery.id)
            )
        )


async def test_rows_older_than_cutoff_are_deleted_and_rows_at_cutoff_kept() -> None:
    await add(
        worker_run("poller", JUST_EXPIRED),
        worker_run("poller", CUTOFF),
        worker_run("poller", NOW),
        event("expired", JUST_EXPIRED, SENT_DELIVERY_STATUS),
        event("at-cutoff", CUTOFF, SENT_DELIVERY_STATUS),
    )

    result = await cleanup_now()

    assert result == cleanup.CleanupResult(
        worker_runs=1,
        notification_deliveries=1,
        notification_events=1,
    )
    assert await stored_worker_runs() == [
        ("poller", 2),
        ("poller", 3),
        (CLEANUP_WORKER_NAME, 4),
    ]
    assert await stored_event_keys() == ["at-cutoff"]
    assert await stored_delivery_statuses() == [SENT_DELIVERY_STATUS]


async def test_each_workers_latest_run_is_kept_however_old() -> None:
    await add(
        worker_run("poller", JUST_EXPIRED - timedelta(days=5)),
        worker_run("poller", JUST_EXPIRED),
        worker_run("sender", JUST_EXPIRED - timedelta(days=90)),
    )

    await cleanup_now()

    assert await stored_worker_runs() == [
        ("poller", 2),
        ("sender", 3),
        (CLEANUP_WORKER_NAME, 4),
    ]


async def test_pending_deliveries_and_their_events_are_kept() -> None:
    await add(
        event("pending", JUST_EXPIRED, SENT_DELIVERY_STATUS, PENDING_DELIVERY_STATUS),
        event("sent", JUST_EXPIRED, SENT_DELIVERY_STATUS),
        event("no-deliveries", JUST_EXPIRED),
    )

    await cleanup_now()

    assert await stored_event_keys() == ["pending"]
    assert await stored_delivery_statuses() == [PENDING_DELIVERY_STATUS]


async def test_line_status_snapshots_are_never_deleted() -> None:
    await add(
        LineStatusSnapshot(
            line_id="central",
            observed_at=JUST_EXPIRED - timedelta(days=365),
            statuses=[LineStatus(status_severity=10, status_description="Good Service")],
        )
    )

    await cleanup_now()

    async with db_session_factory() as session:
        assert len((await session.scalars(select(LineStatusSnapshot))).all()) == 1
        assert len((await session.scalars(select(LineStatus))).all()) == 1


async def test_large_deletes_run_in_batches(monkeypatch) -> None:
    monkeypatch.setattr(cleanup, "DELETE_BATCH_SIZE", 2)
    await add(*(worker_run("poller", JUST_EXPIRED - timedelta(minutes=n)) for n in range(5)))
    await add(worker_run("poller", NOW))

    result = await cleanup_now()

    assert result is not None
    assert result.worker_runs == 5


async def test_cleanup_runs_at_most_once_a_day() -> None:
    assert await cleanup_now() is not None
    assert await cleanup_now(NOW + timedelta(hours=23)) is None
    assert await cleanup_now(NOW + timedelta(days=1)) is not None


async def test_cleanup_is_skipped_when_disabled() -> None:
    await add(worker_run("poller", JUST_EXPIRED), worker_run("poller", NOW))

    await run_database_cleanup_safely(Settings(_env_file=None), session_factory=db_session_factory)

    assert len(await stored_worker_runs()) == 2


async def test_cleanup_failure_does_not_propagate_to_the_poller() -> None:
    broken_engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    settings = Settings(_env_file=None, database_cleanup_enabled=True)

    await run_database_cleanup_safely(
        settings,
        session_factory=async_sessionmaker(broken_engine),
    )
