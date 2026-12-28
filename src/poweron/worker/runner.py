import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime

from poweron.core.domain.providers import LOE, TOE
from poweron.core.ports import Heartbeat
from poweron.core.services.announcements import Announcements
from poweron.core.services.backups import Backups
from poweron.core.services.catalog_age import VoeCatalogAge
from poweron.core.services.districts import DistrictNoticesCheck
from poweron.core.services.groups import SubqueueChecker
from poweron.core.services.notifications import Notifications
from poweron.core.services.outage_pushes import OutagePushes
from poweron.core.services.outages_age import VoeOutagesAge
from poweron.core.services.planned_works import PlannedWorks
from poweron.core.services.polling import Polling
from poweron.core.services.reminders import Reminders

logger = logging.getLogger(__name__)

DISPATCH_INTERVAL = 5.0
NEW_SUBQUEUE_INTERVAL = 10.0
REMINDER_INTERVAL = 60.0
CHECK_SUBQUEUES_INTERVAL = 3600.0
PLANNED_WORKS_INTERVAL = 3600.0
# Ternopil costs a request per subscribed street; Lviv is one request and Volyn a table in the DB.
OUTAGE_PUSHES_INTERVAL = 900.0
FAST_OUTAGE_PUSHES_INTERVAL = 300.0
BACKUP_INTERVAL = 600.0
NUDGE_INTERVAL = 600.0
VOE_CATALOG_AGE_INTERVAL = 86400.0
VOE_OUTAGES_AGE_INTERVAL = 300.0
POLL_JITTER = 20.0
# Lviv's users notice a change within minutes; its source is one cached text, so a minute is cheap.
# No jitter: a pass sooner than the client's 60 s cache would learn nothing.
FAST_POLL_INTERVAL = 60.0
MIN_DELAY = 1.0


async def run_worker(
    polling: Polling,
    notifications: Notifications,
    reminders: Reminders,
    subqueue_checker: SubqueueChecker,
    planned_works: PlannedWorks,
    outage_pushes: OutagePushes,
    poll_interval: float,
    stop: asyncio.Event,
    heartbeat: Heartbeat | None = None,
    backups: Backups | None = None,
    voe_catalog_age: VoeCatalogAge | None = None,
    announcements: Announcements | None = None,
    voe_outages_age: VoeOutagesAge | None = None,
    district_notices: DistrictNoticesCheck | None = None,
) -> None:
    """Runs the jobs until `stop` is set.

    Dispatch finishes its batch; the fetching jobs stop between items.
    """
    async with asyncio.TaskGroup() as group:
        group.create_task(
            repeat(
                lambda: poll_then_beat(polling, heartbeat, stop),
                stop,
                poll_interval,
                POLL_JITTER,
            )
        )
        group.create_task(
            repeat(
                lambda: polling.poll(datetime.now(UTC), stop.is_set, polled_fast),
                stop,
                FAST_POLL_INTERVAL,
            )
        )
        if voe_catalog_age is not None:
            group.create_task(
                repeat(
                    lambda: voe_catalog_age.check(datetime.now(UTC)),
                    stop,
                    VOE_CATALOG_AGE_INTERVAL,
                )
            )
        if voe_outages_age is not None:
            group.create_task(
                repeat(
                    lambda: voe_outages_age.check(datetime.now(UTC)),
                    stop,
                    VOE_OUTAGES_AGE_INTERVAL,
                )
            )
        if district_notices is not None:
            group.create_task(
                repeat(
                    lambda: district_notices.check(datetime.now(UTC)),
                    stop,
                    VOE_OUTAGES_AGE_INTERVAL,
                )
            )
        if announcements is not None:
            group.create_task(
                repeat(
                    lambda: announcements.nudge_without_address(datetime.now(UTC)),
                    stop,
                    NUDGE_INTERVAL,
                )
            )
        if backups is not None:
            group.create_task(repeat(lambda: backups.run(datetime.now(UTC)), stop, BACKUP_INTERVAL))
        group.create_task(
            repeat(
                lambda: polling.poll_new(datetime.now(UTC), stop.is_set),
                stop,
                NEW_SUBQUEUE_INTERVAL,
            )
        )
        group.create_task(
            repeat(lambda: notifications.dispatch(datetime.now(UTC)), stop, DISPATCH_INTERVAL)
        )
        group.create_task(
            repeat(lambda: reminders.tick(datetime.now(UTC)), stop, REMINDER_INTERVAL)
        )
        group.create_task(
            repeat(
                lambda: subqueue_checker.check(datetime.now(UTC), stop.is_set),
                stop,
                CHECK_SUBQUEUES_INTERVAL,
            )
        )
        group.create_task(
            repeat(
                lambda: planned_works.check(datetime.now(UTC), stop.is_set),
                stop,
                PLANNED_WORKS_INTERVAL,
            )
        )
        group.create_task(
            repeat(
                lambda: outage_pushes.check(
                    datetime.now(UTC), stop.is_set, lambda provider: provider == TOE
                ),
                stop,
                OUTAGE_PUSHES_INTERVAL,
            )
        )
        group.create_task(
            repeat(
                lambda: outage_pushes.check(
                    datetime.now(UTC), stop.is_set, lambda provider: provider != TOE
                ),
                stop,
                FAST_OUTAGE_PUSHES_INTERVAL,
            )
        )


async def poll_then_beat(
    polling: Polling, heartbeat: Heartbeat | None, stop: asyncio.Event
) -> None:
    """The heartbeat follows a finished poll: it says the worker runs, not that every fetch worked."""
    await polling.poll(datetime.now(UTC), stop.is_set, lambda provider: not polled_fast(provider))
    if heartbeat is not None:
        await heartbeat.beat()


def polled_fast(provider: str) -> bool:
    return provider == LOE


async def repeat(
    job: Callable[[], Awaitable[object]],
    stop: asyncio.Event,
    interval: float,
    jitter: float = 0.0,
) -> None:
    while not stop.is_set():
        try:
            await job()
        except Exception:
            logger.exception("worker job failed")
        delay = max(MIN_DELAY, interval + random.uniform(-jitter, jitter))
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), delay)
