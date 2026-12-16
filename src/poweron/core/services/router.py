from dataclasses import dataclass
from datetime import datetime

from poweron.core.ports import Repository
from poweron.core.services.schedules import Schedules


@dataclass(frozen=True)
class RouterState:
    """`offline_from` is when the router is expected to lose power: the start of the nearest
    outage (maybe already past), or the end of the powerbank. `offline_until` is None when not
    known: the schedule is not published that far, or the router waits for the user."""

    label: str
    on_powerbank_since: datetime | None
    offline_from: datetime | None
    offline_until: datetime | None


class RouterPower:
    """Knows only what the user has pressed, not what the router really runs from."""

    def __init__(self, repository: Repository, schedules: Schedules) -> None:
        self._repository = repository
        self._schedules = schedules

    async def watched(self, user_id: int, now: datetime) -> list[RouterState]:
        """Usually one state per watched address; an empty powerbank comes next to the outage
        ahead, as the user may have just forgotten to say the router is back on the mains."""
        states = []
        for subscription in await self._repository.user_subscriptions(user_id):
            if not subscription.watch_router:
                continue
            label, since = subscription.label, subscription.on_powerbank_since
            if since is not None:
                states.append(RouterState(label, since, subscription.powerbank_until, None))
            if not subscription.on_powerbank(now):
                outages = await self._schedules.outages(subscription.tracked_subqueues, now)
                start, end = outages[0] if outages else (None, None)
                states.append(RouterState(label, None, start, end))
        return states
