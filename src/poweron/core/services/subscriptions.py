import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from poweron.core.domain.models import Address, AlertKind, Building, City, Street, Subscription
from poweron.core.domain.providers import provider_of, region_of
from poweron.core.ports import Repository
from poweron.core.services.alerts import Alerts

REMINDER_MINUTES = (0, 15, 30, 60)

logger = logging.getLogger(__name__)


class NoScheduleForAddress(Exception):
    """Outage schedules do not apply to this building."""


class LastTrackedQueue(Exception):
    """An address must keep at least one tracked queue."""


class AddressAlreadyAdded(Exception):
    """The user already has this building."""

    def __init__(self, existing: Subscription) -> None:
        super().__init__(f"already added as subscription {existing.id}")
        self.existing = existing


class Subscriptions:
    def __init__(self, repository: Repository, alerts: Alerts | None = None) -> None:
        self._repository = repository
        self._alerts = alerts

    async def register(
        self,
        provider: str,
        external_id: str,
        channel: str,
        address: str,
        display_name: str = "",
        *,
        now: datetime,
    ) -> int:
        """`display_name` only goes into the admin's new-user alert; it is never stored.

        The admin can answer that alert, like a feedback the user never wrote.
        """
        user_id, created = await self._repository.register_user(
            provider, external_id, channel, address
        )
        if created and self._alerts is not None:
            ref = await self._alerts.send(AlertKind.NEW_USER, display_name)
            if ref is not None:
                try:  # the user is registered already; only the admin's Reply is lost
                    await self._repository.add_feedback_messages(user_id, None, [ref], now)
                except Exception as error:
                    logger.warning(
                        "new-user alert of user %s cannot be answered: %r", user_id, error
                    )
        return user_id

    async def find_user(self, provider: str, external_id: str) -> int | None:
        return await self._repository.find_user(provider, external_id)

    async def add(
        self,
        user_id: int,
        label: str,
        city: City,
        street: Street,
        building: Building,
        subqueues: Sequence[str],
        tracked: Sequence[str],
        now: datetime,
    ) -> Subscription:
        if not subqueues:
            raise NoScheduleForAddress(building.name)
        if not tracked or not set(tracked) <= set(subqueues):
            raise ValueError("tracked must be a non-empty subset of the building's subqueues")
        address = Address(city.id, street.id, building.name)
        region = region_of(provider_of(subqueues[0]))  # regions' catalogue ids overlap
        for existing in await self._repository.user_subscriptions(user_id):
            if existing.address == address and region_of(existing.provider) == region:
                raise AddressAlreadyAdded(existing)
        return await self._repository.add_subscription(
            user_id, label, city, street, building, subqueues, tracked, now
        )

    async def remove(self, user_id: int, subscription_id: int) -> bool:
        return await self._repository.remove_subscription(user_id, subscription_id)

    async def of_user(self, user_id: int) -> list[Subscription]:
        return await self._repository.user_subscriptions(user_id)

    async def get(self, user_id: int, subscription_id: int) -> Subscription | None:
        return await self._repository.subscription(user_id, subscription_id)

    async def forget(self, user_id: int) -> None:
        await self._repository.delete_user(user_id)

    async def update_settings(
        self,
        user_id: int,
        subscription_id: int,
        *,
        notify_on_update: bool | None = None,
        remind_before_off_min: int | None = None,
        remind_before_on_min: int | None = None,
        remind_exact: bool | None = None,
    ) -> Subscription | None:
        """Change only the given settings of the user's own subscription; None if not theirs."""
        for minutes in (remind_before_off_min, remind_before_on_min):
            if minutes is not None and minutes not in REMINDER_MINUTES:
                raise ValueError(f"reminder minutes must be one of {REMINDER_MINUTES}")
        changes = {
            "notify_on_update": notify_on_update,
            "remind_before_off_min": remind_before_off_min,
            "remind_before_on_min": remind_before_on_min,
            "remind_exact": remind_exact,
        }
        await self._repository.update_settings(
            user_id,
            subscription_id,
            {name: value for name, value in changes.items() if value is not None},
        )
        return await self._repository.subscription(user_id, subscription_id)

    async def watch_router(
        self, user_id: int, subscription_id: int, *, enabled: bool
    ) -> Subscription | None:
        """Start or stop the router reminders; stopping forgets the powerbank. None if not theirs."""
        changes: dict[str, Any] = {"watch_router": enabled}
        if not enabled:
            changes["on_powerbank_since"] = None
        await self._repository.update_settings(user_id, subscription_id, changes)
        return await self._repository.subscription(user_id, subscription_id)

    async def set_powerbank(
        self, user_id: int, subscription_id: int, since: datetime | None
    ) -> Subscription | None:
        """The router runs from a powerbank since then, or from the mains again (`since` None).

        A repeated press keeps the first time, as the powerbank drains from then, unless it
        should be empty by now: then it must have been charged since. Nothing changes
        on an address whose router is not watched (an old button). None if not theirs.
        """
        subscription = await self._repository.subscription(user_id, subscription_id)
        if subscription is None or not subscription.watch_router:
            return subscription
        if since is None or not subscription.on_powerbank(since):
            await self._repository.update_settings(
                user_id, subscription_id, {"on_powerbank_since": since}
            )
        return await self._repository.subscription(user_id, subscription_id)

    async def rename(self, user_id: int, subscription_id: int, label: str) -> Subscription | None:
        """Rename the user's own address; None if not theirs."""
        if not label.strip():
            raise ValueError("label must not be blank")
        await self._repository.update_settings(user_id, subscription_id, {"label": label})
        return await self._repository.subscription(user_id, subscription_id)

    async def set_tracked(
        self, user_id: int, subscription_id: int, cherg_gpv: str, *, tracked: bool
    ) -> Subscription | None:
        """Start or stop following one queue of the user's own address; None if not theirs."""
        subscription = await self._repository.subscription(user_id, subscription_id)
        if subscription is None:
            return None
        if cherg_gpv not in subscription.subqueues:
            raise ValueError(f"{cherg_gpv} is not a queue of this address")
        if not await self._repository.set_queue_tracked(subscription_id, cherg_gpv, tracked):
            raise LastTrackedQueue
        return await self._repository.subscription(user_id, subscription_id)
