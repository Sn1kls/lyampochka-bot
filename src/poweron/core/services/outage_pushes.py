import logging
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta

from poweron.core.domain.models import (
    AlertKind,
    MessageKind,
    OutageKind,
    OutboxMessage,
    PlannedWork,
    Subscription,
)
from poweron.core.domain.providers import HOE, LOE, TOE, VOE
from poweron.core.ports import CurrentOutageSource, Repository, SourceError
from poweron.core.services.alerts import Alerts, report_source_error
from poweron.core.services.polling import never_stop

# Ternopil's planned works are announced ahead by `PlannedWorks`; the others list only started ones.
PUSHED_KINDS = {
    TOE: (OutageKind.EMERGENCY,),
    VOE: (OutageKind.EMERGENCY, OutageKind.PLANNED),
    LOE: (OutageKind.EMERGENCY, OutageKind.PLANNED),
    HOE: (OutageKind.EMERGENCY, OutageKind.PLANNED),
}

# Not every source has a breaker that reports a long failure by itself (Lviv has none).
DOWN_ALERT_AFTER = timedelta(hours=1)

logger = logging.getLogger(__name__)


class OutagePushes:
    """Announces once each outage the oblenergo lists on a subscription's building right now.

    Several at a time are one loss of power and one push: an emergency if there is one,
    from the earliest start to the last promised end.

    Payload of `current_outage`: {"subscription_id": int, "label": str, "outage_kind": OutageKind,
    "starts_at": ISO, "ends_at": ISO, "reason": str (may be empty)}.
    """

    def __init__(
        self,
        repository: Repository,
        sources: Mapping[str, CurrentOutageSource],
        alerts: Alerts | None = None,
    ) -> None:
        self._repository = repository
        self._sources = sources
        self._alerts = alerts
        self._down_since: dict[str, datetime] = {}
        # Keys of the rows that came with an announced one. ponytail: kept in memory, so a restart
        # in the middle of such an outage may repeat its push; store them if that ever bothers.
        self._covered: set[str] = set()

    async def check(
        self,
        now: datetime,
        should_stop: Callable[[], bool] = never_stop,
        providers: Callable[[str], bool] = lambda provider: True,
    ) -> None:
        by_street: dict[tuple[str, int, int], list[Subscription]] = defaultdict(list)
        for subscription in await self._repository.all_subscriptions():
            provider = subscription.provider
            if subscription.by_queue or not subscription.notify_on_update:
                continue
            if provider in self._sources and providers(provider):
                address = subscription.address
                by_street[provider, address.city_id, address.street_id].append(subscription)
        queued = 0
        for (provider, city_id, street_id), subscribers in by_street.items():
            if should_stop():
                break
            buildings = {subscription.address.building_name for subscription in subscribers}
            try:
                outages = [
                    (kind, outage)
                    for kind in PUSHED_KINDS[provider]
                    for outage in await self._outages(
                        provider, kind, city_id, street_id, buildings, now
                    )
                ]
                self._down_since.pop(provider, None)
                for subscription in subscribers:
                    building = subscription.address.building_name
                    going_on = [found for found in outages if found[1].going_on(building, now)]
                    if going_on:
                        queued += await self._announce(subscription, going_on)
            except SourceError as error:
                logger.warning("outages of %s street %s: %s", provider, street_id, error)
                await report_source_error(self._alerts, error, now, AlertKind.SIDE_API_DOWN)
                down_since = self._down_since.setdefault(provider, now)
                if self._alerts is not None and now - down_since >= DOWN_ALERT_AFTER:
                    details = f"{provider} outages: {error}"
                    await self._alerts.report(AlertKind.SIDE_API_DOWN, details, now)
            except Exception:
                logger.exception("outages check crashed for %s street %s", provider, street_id)
        logger.info("outage_pushes streets=%s messages=%s", len(by_street), queued)

    async def _announce(
        self, subscription: Subscription, going_on: list[tuple[OutageKind, PlannedWork]]
    ) -> int:
        keys = {_key(subscription, kind, outage) for kind, outage in going_on}
        queued = 0
        if not keys & self._covered and not await self._repository.queued_keys(list(keys)):
            main_kind = going_on[0][0]  # emergencies are listed first
            same_kind = [outage for kind, outage in going_on if kind is main_kind]
            first = min(same_kind, key=lambda outage: outage.starts_at)
            last_end = max(outage.ends_at for outage in same_kind)
            message = _message(subscription, main_kind, replace(first, ends_at=last_end))
            queued = await self._repository.enqueue_messages([message])
        self._covered |= keys
        return queued

    async def _outages(
        self,
        provider: str,
        kind: OutageKind,
        city_id: int,
        street_id: int,
        buildings: set[str],
        now: datetime,
    ) -> list[PlannedWork]:
        source = self._sources[provider]
        if kind is OutageKind.EMERGENCY:
            return await source.emergency_outages(city_id, street_id, buildings)
        return await source.planned_works(city_id, street_id, now, buildings)


def _key(subscription: Subscription, kind: OutageKind, outage: PlannedWork) -> str:
    """By the start alone: Ternopil's ids change on every request and the promised end moves."""
    return f"outage:{subscription.instance_key}:{kind.value}:{outage.starts_at.isoformat()}"


def _message(subscription: Subscription, kind: OutageKind, outage: PlannedWork) -> OutboxMessage:
    return OutboxMessage(
        user_id=subscription.user_id,
        kind=MessageKind.CURRENT_OUTAGE,
        payload={
            "subscription_id": subscription.id,
            "label": subscription.label,
            "outage_kind": kind.value,
            "starts_at": outage.starts_at.isoformat(),
            "ends_at": outage.ends_at.isoformat(),
            "reason": outage.reason,
        },
        dedupe_key=_key(subscription, kind, outage),
    )
