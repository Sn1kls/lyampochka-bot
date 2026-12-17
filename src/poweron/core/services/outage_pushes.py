import logging
from collections import defaultdict
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta

from poweron.core.domain.models import (
    AlertKind,
    MessageKind,
    OutageKind,
    OutboxMessage,
    PlannedWork,
    Subscription,
)
from poweron.core.domain.providers import LOE, TOE, VOE
from poweron.core.ports import CurrentOutageSource, Repository, SourceError
from poweron.core.services.alerts import Alerts, report_source_error
from poweron.core.services.polling import never_stop

# Ternopil's planned works are announced ahead by `PlannedWorks`; the others list only started ones.
PUSHED_KINDS = {
    TOE: (OutageKind.EMERGENCY,),
    VOE: (OutageKind.EMERGENCY, OutageKind.PLANNED),
    LOE: (OutageKind.EMERGENCY, OutageKind.PLANNED),
}

# Not every source has a breaker that reports a long failure by itself (Lviv has none).
DOWN_ALERT_AFTER = timedelta(hours=1)

logger = logging.getLogger(__name__)


class OutagePushes:
    """Announces once each outage the oblenergo lists on a subscription's building right now.

    Of several at a time only one is announced: an emergency first, then the one
    that ends last, so the end of a shorter one brings no second push.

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

    async def check(self, now: datetime, should_stop: Callable[[], bool] = never_stop) -> None:
        by_street: dict[tuple[str, int, int], list[Subscription]] = defaultdict(list)
        for subscription in await self._repository.all_subscriptions():
            if subscription.notify_on_update and subscription.provider in self._sources:
                address = subscription.address
                by_street[subscription.provider, address.city_id, address.street_id].append(
                    subscription
                )
        queued = 0
        for (provider, city_id, street_id), subscribers in by_street.items():
            if should_stop():
                break
            try:
                outages = [
                    (kind, outage)
                    for kind in PUSHED_KINDS[provider]
                    for outage in sorted(
                        await self._outages(provider, kind, city_id, street_id, now),
                        key=lambda outage: outage.ends_at,
                        reverse=True,
                    )
                ]
                self._down_since.pop(provider, None)
                queued += await self._repository.enqueue_messages(
                    [
                        _message(subscription, *found)
                        for subscription in subscribers
                        if (found := _first(outages, subscription, now))
                    ]
                )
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

    async def _outages(
        self, provider: str, kind: OutageKind, city_id: int, street_id: int, now: datetime
    ) -> list[PlannedWork]:
        source = self._sources[provider]
        if kind is OutageKind.EMERGENCY:
            return await source.emergency_outages(city_id, street_id)
        return await source.planned_works(city_id, street_id, now)


def _first(
    outages: list[tuple[OutageKind, PlannedWork]], subscription: Subscription, now: datetime
) -> tuple[OutageKind, PlannedWork] | None:
    building = subscription.address.building_name
    return next((found for found in outages if found[1].going_on(building, now)), None)


def _message(subscription: Subscription, kind: OutageKind, outage: PlannedWork) -> OutboxMessage:
    starts_at = outage.starts_at.isoformat()
    return OutboxMessage(
        user_id=subscription.user_id,
        kind=MessageKind.CURRENT_OUTAGE,
        payload={
            "subscription_id": subscription.id,
            "label": subscription.label,
            "outage_kind": kind.value,
            "starts_at": starts_at,
            "ends_at": outage.ends_at.isoformat(),
            "reason": outage.reason,
        },
        # By the start alone: Ternopil's ids change on every request and the promised end moves.
        dedupe_key=f"outage:{subscription.instance_key}:{kind.value}:{starts_at}",
    )
