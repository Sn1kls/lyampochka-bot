import asyncio
import logging
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import cast

from poweron.core.domain.models import (
    Address,
    CurrentOutage,
    OutageKind,
    PlannedWork,
    Subscription,
)
from poweron.core.ports import CurrentOutageSource, LineSwitchingSource, SourceError

CACHE_TTL = timedelta(minutes=5)
# The timeout cuts the client's retries short, so from here its breaker never opens.
FAILURE_TTL = timedelta(minutes=1)
TIMEOUT_SEC = 3.0

logger = logging.getLogger(__name__)


class CurrentOutages:
    """The outage the oblenergo lists on a subscription's building right now; an emergency
    wins, and a line being switched is shown only when there is no outage.

    Best effort, asked while a user waits for an answer: a slow or broken source shows nothing.
    """

    def __init__(
        self,
        sources: Mapping[str, CurrentOutageSource],
        timeout: float = TIMEOUT_SEC,
    ) -> None:
        self._sources = sources
        self._timeout = timeout
        # (region, kind, city id, street id, building) → (expires at, works); per building,
        # because some sources answer per building.
        self._cache: dict[
            tuple[str, OutageKind, int, int, str], tuple[datetime, list[PlannedWork]]
        ] = {}

    async def current(self, subscription: Subscription, now: datetime) -> CurrentOutage | None:
        source = self._sources.get(subscription.provider)
        if source is None or subscription.by_queue:
            return None
        address = subscription.address
        kinds = [OutageKind.EMERGENCY, OutageKind.PLANNED]
        if isinstance(source, LineSwitchingSource):
            kinds.append(OutageKind.SWITCHING)
        # One budget for all requests, so the user never waits longer than the timeout.
        deadline = asyncio.get_running_loop().time() + self._timeout
        for kind in kinds:
            key = (
                subscription.provider,
                kind,
                address.city_id,
                address.street_id,
                address.building_name,
            )
            for work in await self._works(source, key, address, now, deadline):
                # A switching outlives its promised end on the site: it goes on while listed.
                if kind is OutageKind.SWITCHING:
                    going_on = work.starts_at <= now and work.affects(address.building_name)
                else:
                    going_on = work.going_on(address.building_name, now)
                if going_on:
                    return CurrentOutage(kind, work)
        return None

    async def _works(
        self,
        source: CurrentOutageSource,
        key: tuple[str, OutageKind, int, int, str],
        address: Address,
        now: datetime,
        deadline: float,
    ) -> list[PlannedWork]:
        cached = self._cache.get(key)
        if cached and now < cached[0]:
            return cached[1]
        kind = key[1]
        try:
            async with asyncio.timeout_at(deadline):
                buildings = (address.building_name,)
                if kind is OutageKind.EMERGENCY:
                    works = await source.emergency_outages(
                        address.city_id, address.street_id, buildings
                    )
                elif kind is OutageKind.PLANNED:
                    works = await source.planned_works(
                        address.city_id, address.street_id, now, buildings
                    )
                else:
                    works = await cast(LineSwitchingSource, source).switchings(
                        address.city_id, address.street_id
                    )
        except (SourceError, TimeoutError) as error:
            logger.warning("%s outages of street %s: %r", kind, address.street_id, error)
            works, lifetime = [], FAILURE_TTL
        else:
            lifetime = CACHE_TTL
        self._cache[key] = (now + lifetime, works)
        return works
