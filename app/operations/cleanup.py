import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, delete, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.notifications.models import NotificationDelivery, NotificationEvent
from app.notifications.repository import PENDING_DELIVERY_STATUS
from app.operations.models import WorkerRun
from app.operations.repository import (
    record_worker_failure,
    record_worker_success,
    utc_now,
)

logger = logging.getLogger(__name__)
CLEANUP_WORKER_NAME = "database_cleanup"
CLEANUP_INTERVAL = timedelta(days=1)
DELETE_BATCH_SIZE = 10_000


@dataclass(frozen=True)
class CleanupResult:
    worker_runs: int
    notification_deliveries: int
    notification_events: int

    @property
    def total(self) -> int:
        return self.worker_runs + self.notification_deliveries + self.notification_events


async def run_database_cleanup_if_due(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    worker_run_retention_days: int,
    notification_retention_days: int,
    now: datetime | None = None,
) -> CleanupResult | None:
    started_at = now or utc_now()
    if not await _cleanup_due(session_factory, now=started_at):
        return None

    try:
        async with session_factory() as session:
            result = await delete_expired_rows(
                session,
                worker_run_cutoff=started_at - timedelta(days=worker_run_retention_days),
                notification_cutoff=started_at - timedelta(days=notification_retention_days),
            )
    except Exception as error:
        await record_worker_failure(
            session_factory=session_factory,
            worker_name=CLEANUP_WORKER_NAME,
            started_at=started_at,
            error=error,
        )
        raise

    await record_worker_success(
        session_factory=session_factory,
        worker_name=CLEANUP_WORKER_NAME,
        started_at=started_at,
        processed_count=result.total,
    )
    logger.info(
        "Deleted %s worker runs, %s notification deliveries and %s notification events",
        result.worker_runs,
        result.notification_deliveries,
        result.notification_events,
    )
    return result


async def delete_expired_rows(
    session: AsyncSession,
    *,
    worker_run_cutoff: datetime,
    notification_cutoff: datetime,
) -> CleanupResult:
    latest_worker_run_ids = list(
        await session.scalars(select(func.max(WorkerRun.id)).group_by(WorkerRun.worker_name))
    )
    worker_runs = await _delete_in_batches(
        session,
        WorkerRun,
        WorkerRun.finished_at < worker_run_cutoff,
        WorkerRun.id.not_in(latest_worker_run_ids),
    )
    notification_deliveries = await _delete_in_batches(
        session,
        NotificationDelivery,
        NotificationDelivery.created_at < notification_cutoff,
        NotificationDelivery.status != PENDING_DELIVERY_STATUS,
    )
    notification_events = await _delete_in_batches(
        session,
        NotificationEvent,
        NotificationEvent.created_at < notification_cutoff,
        ~exists().where(NotificationDelivery.event_id == NotificationEvent.id),
    )
    return CleanupResult(
        worker_runs=worker_runs,
        notification_deliveries=notification_deliveries,
        notification_events=notification_events,
    )


async def _cleanup_due(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
) -> bool:
    async with session_factory() as session:
        recent_run_id = await session.scalar(
            select(WorkerRun.id)
            .where(
                WorkerRun.worker_name == CLEANUP_WORKER_NAME,
                WorkerRun.started_at > now - CLEANUP_INTERVAL,
            )
            .limit(1)
        )
    return recent_run_id is None


async def _delete_in_batches(
    session: AsyncSession,
    model: type[WorkerRun | NotificationDelivery | NotificationEvent],
    *conditions: ColumnElement[bool],
) -> int:
    deleted_count = 0
    while True:
        batch_ids = select(model.id).where(*conditions).limit(DELETE_BATCH_SIZE)
        result = await session.execute(delete(model).where(model.id.in_(batch_ids)))
        await session.commit()
        deleted_count += result.rowcount
        if result.rowcount < DELETE_BATCH_SIZE:
            return deleted_count
