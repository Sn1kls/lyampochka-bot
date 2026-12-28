from datetime import date, datetime

from poweron.core.domain.models import KYIV, AlertKind, DistrictLimits, Subscription, is_night
from poweron.core.domain.providers import (
    VOE,
    VOE_DISTRICTS_KEY,
    VOE_OUTAGES_MAX_AGE,
    VOE_OUTAGES_SNAPSHOT_KEY,
    VOE_SETTLEMENTS_KEY,
)
from poweron.core.domain.text import normalise
from poweron.core.ports import Repository
from poweron.core.services.alerts import Alerts


class Districts:
    """Whether a day's schedule applies where the subscription is. Volyn only: its oblenergo may
    limit a day to some districts of the oblast."""

    def __init__(self, repository: Repository) -> None:
        self._repository = repository
        # Settlement ids are derived from the names, the district's included, so they never move.
        self._district_of: dict[int, str] = {}

    async def limits(
        self, subscription: Subscription, day: date, now: datetime
    ) -> DistrictLimits | None:
        """None: the schedule applies as published, as far as we know."""
        return (await self._limits_by_day(subscription, now)).get(day)

    async def spared_days(self, subscription: Subscription, now: datetime) -> frozenset[date]:
        """The days whose schedule does not apply to the subscription."""
        limits_by_day = await self._limits_by_day(subscription, now)
        return frozenset(day for day, limits in limits_by_day.items() if limits.spared)

    async def _limits_by_day(
        self, subscription: Subscription, now: datetime
    ) -> dict[date, DistrictLimits]:
        if subscription.provider != VOE:
            return {}
        stored = await self._repository.cached_catalog(VOE_DISTRICTS_KEY)
        if stored is None or now - stored[1] > VOE_OUTAGES_MAX_AGE or not stored[0]["days"]:
            return {}
        own = None if subscription.by_queue else await self._district(subscription.address.city_id)
        return {
            date.fromisoformat(day): DistrictLimits(tuple(districts), spared=own is not None)
            for day, districts in stored[0]["days"].items()
            if own is None or normalise(own) not in map(normalise, districts)
        }

    async def _district(self, settlement_id: int) -> str | None:
        if settlement_id not in self._district_of:
            stored = await self._repository.cached_catalog(VOE_SETTLEMENTS_KEY)
            if stored is not None:
                self._district_of = {found_id: district for found_id, _, district in stored[0]}
        return self._district_of.get(settlement_id)


class DistrictNoticesCheck:
    """Tells the admin once about every notice on districts we could not read, and once per gap
    that the page itself is not read while the outages are; at night it waits for the morning.

    Until it is fixed the schedule stays as published for everyone.
    """

    def __init__(self, repository: Repository, alerts: Alerts) -> None:
        self._repository = repository
        self._alerts = alerts
        self._reported: set[str] = set()

    async def check(self, now: datetime) -> None:
        if is_night(now):
            return
        snapshot = await self._repository.cached_catalog(VOE_OUTAGES_SNAPSHOT_KEY)
        stored = await self._repository.cached_catalog(VOE_DISTRICTS_KEY)
        problems = [] if stored is None else list(stored[0]["unreadable"])
        if snapshot is not None and stored is None:
            problems.append("never read")
        elif snapshot and stored and snapshot[1] - stored[1] > VOE_OUTAGES_MAX_AGE:
            problems.append(f"not read since {stored[1].astimezone(KYIV):%d.%m %H:%M}")
        for problem in problems:
            if (
                problem not in self._reported
                and await self._alerts.send(AlertKind.VOE_DISTRICTS_UNREADABLE, problem) is not None
            ):
                self._reported.add(problem)
