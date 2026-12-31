from collections.abc import Set
from dataclasses import replace
from datetime import date, datetime, timedelta

from poweron.core.domain.models import KYIV, DayView, Interval, NextEvent, SlotState, Subscription
from poweron.core.domain.providers import TOE
from poweron.core.domain.schedule import ON_CODE, SUSPENDED_DAY, merge, parse_slots, sure
from poweron.core.ports import Repository
from poweron.core.services.districts import Districts

STALE_AFTER = timedelta(minutes=30)
# Where a day without a schedule was seen to mean no outages (docs/api-notes.md).
UNPUBLISHED_MEANS_LIGHT = {TOE}


class Schedules:
    """Callers pass a subscription they have already checked belongs to the user."""

    def __init__(self, repository: Repository) -> None:
        self._repository = repository
        self._districts = Districts(repository)

    async def day(
        self, subscription: Subscription, day: date, now: datetime, subqueue: str | None = None
    ) -> list[DayView]:
        """Tracked subqueues that have data, or just `subqueue` if it is one of the building's."""
        queues = (
            subscription.tracked_subqueues
            if subqueue is None
            else tuple(queue for queue in subscription.subqueues if queue == subqueue)
        )
        limits = await self._districts.limits(subscription, day, now)
        spared = limits is not None and limits.spared
        views = [await self._view(queue, day, spared=spared) for queue in queues]
        limited_to = limits.districts if limits else ()
        return [replace(view, limited_to=limited_to) for view in views if view is not None]

    async def unpublished(
        self, subscription: Subscription, day: date, now: datetime
    ) -> frozenset[str]:
        """The building's subqueues that the oblenergo published no schedule for today."""
        today = now.astimezone(KYIV).date()
        if day != today or subscription.provider not in UNPUBLISHED_MEANS_LIGHT:
            return frozenset()
        queues = set()
        for queue in subscription.subqueues:
            # The poll first: the worker marks it after storing, so a fresh one hides no version.
            polled_at = await self._repository.polled_at(queue)
            if (
                polled_at is not None
                and polled_at >= subscription.created_at
                and polled_at.astimezone(KYIV).date() == today
                and now - polled_at <= STALE_AFTER
                and await self._repository.latest_version(queue, day) is None
            ):
                queues.add(queue)
        return frozenset(queues)

    async def _view(self, cherg_gpv: str, day: date, *, spared: bool) -> DayView | None:
        version = await self._repository.latest_version(cherg_gpv, day)
        if version is None:
            return None
        slots = dict.fromkeys(version.slots, ON_CODE) if spared else version.slots
        return DayView(
            cherg_gpv=cherg_gpv,
            day=day,
            intervals=[] if slots == SUSPENDED_DAY else parse_slots(slots, day),
            published_at=version.created_at,
            checked_at=version.fetched_at,
            spared=spared,
        )

    async def events(
        self, subscription: Subscription, now: datetime
    ) -> list[tuple[str, NextEvent]]:
        """Every change ahead (today and tomorrow) per tracked subqueue, ordered by `earliest`."""
        spared_days = await self.spared_days(subscription, now)
        events = [
            (queue, event)
            for queue in subscription.tracked_subqueues
            for event in await self.queue_events(queue, now, spared_days)
        ]
        return sorted(events, key=lambda queue_event: queue_event[1].earliest)

    async def next_event(
        self, subscription: Subscription, now: datetime
    ) -> list[tuple[str, NextEvent]]:
        """Per tracked subqueue that has one: the next change between power and outage."""
        first: dict[str, NextEvent] = {}
        for queue, event in await self.events(subscription, now):
            first.setdefault(queue, event)
        return [(queue, first[queue]) for queue in subscription.tracked_subqueues if queue in first]

    async def spared_days(self, subscription: Subscription, now: datetime) -> frozenset[date]:
        """The days whose schedule does not apply in the subscription's district."""
        return await self._districts.spared_days(subscription, now)

    async def queue_events(
        self, cherg_gpv: str, now: datetime, spared_days: Set[date], *, exact: bool = False
    ) -> list[NextEvent]:
        """`spared_days` count as all light.

        Switching counts as outage; unknown is skipped; power returns only after a sure OFF.

        `exact` gives only the sure changes, each with `earliest == latest`.
        """
        intervals = await self._intervals(cherg_gpv, now, spared_days)
        if exact:
            intervals = sure(intervals)
        baseline = None
        had_sure_outage = False
        events = []
        for index, interval in enumerate(intervals):
            is_outage = _is_outage(interval.state)
            if interval.start <= now < interval.end:
                baseline = is_outage
            elif interval.start > now and is_outage is not None and is_outage != baseline:
                if is_outage or had_sure_outage:
                    events.append(_event(intervals, index, now))
                baseline = is_outage
            if is_outage is not None:
                had_sure_outage = is_outage and (had_sure_outage or interval.state is SlotState.OFF)
        return events

    async def outages(
        self, subscription: Subscription, now: datetime
    ) -> list[tuple[datetime, datetime | None]]:
        """When any of the tracked subqueues is off, today and tomorrow; a possible outage counts.

        Only outages not over yet. An outage lasts until the schedule says there is power, so
        an unknown time after it belongs to it; the end is None if the schedule never says.
        """
        windows: list[tuple[datetime, datetime | None]] = []
        spared_days = await self.spared_days(subscription, now)
        for subqueue in subscription.tracked_subqueues:
            off_since = None
            for interval in await self._intervals(subqueue, now, spared_days):
                if _is_outage(interval.state):
                    off_since = off_since or interval.start
                elif interval.state is SlotState.ON and off_since is not None:
                    windows.append((off_since, interval.start))
                    off_since = None
            if off_since is not None:
                windows.append((off_since, None))
        merged: list[tuple[datetime, datetime | None]] = []
        for start, end in sorted(windows, key=lambda window: window[0]):
            if merged:
                previous_start, previous_end = merged[-1]
                if previous_end is None:
                    break
                if start <= previous_end:
                    end = None if end is None else max(end, previous_end)
                    merged[-1] = (previous_start, end)
                    continue
            merged.append((start, end))
        return [(start, end) for start, end in merged if end is None or end > now]

    async def _intervals(
        self, cherg_gpv: str, now: datetime, spared_days: Set[date]
    ) -> list[Interval]:
        today = now.astimezone(KYIV).date()
        views = [
            await self._view(cherg_gpv, day, spared=day in spared_days)
            for day in (today, today + timedelta(days=1))
        ]
        return merge(interval for view in views if view for interval in view.intervals)


def _event(intervals: list[Interval], index: int, now: datetime) -> NextEvent:
    if intervals[index].state is SlotState.ON:
        first = index
        while first > 0 and intervals[first - 1].state is SlotState.SWITCHING:
            first -= 1
        return NextEvent(True, max(intervals[first].start, now), intervals[index].start)
    after = index
    while after < len(intervals) and intervals[after].state is SlotState.SWITCHING:
        after += 1
    guaranteed = after < len(intervals) and intervals[after].state is SlotState.OFF
    return NextEvent(False, intervals[index].start, intervals[after].start if guaranteed else None)


def _is_outage(state: SlotState) -> bool | None:
    return None if state is SlotState.UNKNOWN else state is not SlotState.ON
