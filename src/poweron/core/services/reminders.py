import logging
import math
from collections import Counter
from datetime import date, datetime, timedelta

from poweron.core.domain.models import MessageKind, NextEvent, OutboxMessage, Subscription
from poweron.core.ports import Repository
from poweron.core.services.schedules import Schedules

logger = logging.getLogger(__name__)

TO_POWERBANK_MINUTES = (5, 10)
TO_MAINS_MINUTES = (5,)
POWERBANK_LOW_MINUTES = (10,)


class Reminders:
    """Queues "power goes off / comes back in N minutes" messages.

    Payload of `reminder_off` / `reminder_on`: {"subscription_id": int, "label": str,
    "cherg_gpv": str, "queue_count": int (tracked queues), "address_count": int (the user's
    addresses), "minutes": int (left until `earliest`, rounded up), "earliest": ISO datetime,
    "latest": ISO datetime | None} — the event window of NextEvent. In `remind_exact` mode an
    outage window shrinks to its sure moment, and an outage that is only possible is not
    reminded. The return of power is always reminded from its possible moment: power often
    comes back as switching starts, so a countdown to the sure moment would come too late.

    A watched router gets its own messages, `router_to_powerbank` before an outage and, once
    switched, `router_to_mains` before every queue surely has power again (moved back at a
    possible moment, the router could go off once more) and `router_powerbank_low` before the
    powerbank should be empty. Their payload: {"subscription_id":
    int, "label": str, "address_count": int, "minutes": int, "at": ISO datetime}.
    """

    def __init__(self, repository: Repository, schedules: Schedules) -> None:
        self._repository = repository
        self._schedules = schedules

    async def tick(self, now: datetime) -> None:
        """Remind once per event, from `earliest - setting` until the event starts."""
        events_by_queue: dict[tuple[str, frozenset[date], bool], list[NextEvent]] = {}

        async def events(
            cherg_gpv: str, spared_days: frozenset[date], *, exact: bool
        ) -> list[NextEvent]:
            key = (cherg_gpv, spared_days, exact)
            if key not in events_by_queue:
                events_by_queue[key] = await self._schedules.queue_events(
                    cherg_gpv, now, spared_days, exact=exact
                )
            return events_by_queue[key]

        messages = []
        subscriptions = await self._repository.all_subscriptions()
        address_counts = Counter(subscription.user_id for subscription in subscriptions)
        for subscription in subscriptions:
            try:
                spared_days = await self._schedules.spared_days(subscription, now)
                for cherg_gpv in subscription.tracked_subqueues:
                    possible = await events(cherg_gpv, spared_days, exact=False)
                    outages = await events(cherg_gpv, spared_days, exact=subscription.remind_exact)
                    messages += _due_messages(
                        subscription,
                        cherg_gpv,
                        [event for event in outages if not event.power_on]
                        + [event for event in possible if event.power_on],
                        now,
                        address_counts[subscription.user_id],
                    )
                if subscription.watch_router:
                    messages += _router_messages(
                        subscription,
                        await self._schedules.outages(subscription, now),
                        now,
                        address_counts[subscription.user_id],
                    )
            except Exception:
                logger.exception("reminders failed for subscription %s", subscription.id)
        await self._repository.enqueue_messages(messages)
        if messages:
            logger.info("reminders queued=%s", len(messages))


def _due_messages(
    subscription: Subscription,
    cherg_gpv: str,
    events: list[NextEvent],
    now: datetime,
    address_count: int,
) -> list[OutboxMessage]:
    messages = []
    for event in events:
        kind = MessageKind.REMINDER_ON if event.power_on else MessageKind.REMINDER_OFF
        setting = (
            subscription.remind_before_on_min
            if event.power_on
            else subscription.remind_before_off_min
        )
        if setting > 0 and event.earliest - timedelta(minutes=setting) <= now < event.earliest:
            messages.append(_message(subscription, cherg_gpv, event, kind, now, address_count))
    return messages


def _router_messages(
    subscription: Subscription,
    outages: list[tuple[datetime, datetime | None]],
    now: datetime,
    address_count: int,
) -> list[OutboxMessage]:
    """An empty powerbank gets both: the next outage needs it again, and the router may still
    be on it when this one ends."""
    changes: list[tuple[MessageKind, datetime, tuple[int, ...]]] = []
    for start, end in outages:
        if not subscription.on_powerbank(now):
            changes.append((MessageKind.ROUTER_TO_POWERBANK, start, TO_POWERBANK_MINUTES))
        if subscription.on_powerbank_since is not None and end is not None:
            changes.append((MessageKind.ROUTER_TO_MAINS, end, TO_MAINS_MINUTES))
    if subscription.powerbank_until is not None:
        changes.append(
            (
                MessageKind.ROUTER_POWERBANK_LOW,
                subscription.powerbank_until,
                POWERBANK_LOW_MINUTES,
            )
        )
    messages = []
    for kind, moment, steps in changes:
        minutes = math.ceil((moment - now).total_seconds() / 60)
        step = next((step for step in steps if minutes <= step), None)
        if minutes <= 0 or step is None:
            continue
        at = moment.isoformat()
        messages.append(
            OutboxMessage(
                user_id=subscription.user_id,
                kind=kind,
                payload={
                    "subscription_id": subscription.id,
                    "label": subscription.label,
                    "address_count": address_count,
                    "minutes": minutes,
                    "at": at,
                },
                dedupe_key=f"router:{subscription.instance_key}:{at}:{kind.value}:{step}",
            )
        )
    return messages


def _message(
    subscription: Subscription,
    cherg_gpv: str,
    event: NextEvent,
    kind: MessageKind,
    now: datetime,
    address_count: int,
) -> OutboxMessage:
    earliest = event.earliest.isoformat()
    return OutboxMessage(
        user_id=subscription.user_id,
        kind=kind,
        payload={
            "subscription_id": subscription.id,
            "label": subscription.label,
            "cherg_gpv": cherg_gpv,
            "queue_count": len(subscription.tracked_subqueues),
            "address_count": address_count,
            "minutes": math.ceil((event.earliest - now).total_seconds() / 60),
            "earliest": earliest,
            "latest": None if event.latest is None else event.latest.isoformat(),
        },
        dedupe_key=reminder_key(subscription, cherg_gpv, earliest, kind),
    )


def reminder_key(
    subscription: Subscription, cherg_gpv: str, earliest: str, kind: MessageKind
) -> str:
    return f"remind:{subscription.instance_key}:{cherg_gpv}:{earliest}:{kind.value}"
