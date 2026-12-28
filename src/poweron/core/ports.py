from collections.abc import Collection, Mapping, Sequence
from datetime import date, datetime
from typing import Any, Protocol, runtime_checkable

from pydantic import ValidationError

from poweron.core.domain.models import (
    Address,
    AlertKind,
    Building,
    City,
    DaySchedule,
    DeliveryTarget,
    FeedbackThread,
    OutboxMessage,
    PlannedWork,
    QueuedMessage,
    ScheduleVersion,
    Street,
    Subscription,
)


class SourceError(Exception):
    """The schedule/catalog source failed; services fall back to cached data."""


class SourceUnavailable(SourceError):
    """Network error, timeout, or an error status after retries."""


class SourcePaused(SourceUnavailable):
    """The source failed repeatedly and is not being called for a while."""


class ApiSchemaError(SourceError):
    """The response no longer matches the expected format."""

    @classmethod
    def from_validation(cls, where: str, error: ValidationError) -> "ApiSchemaError":
        """Field paths and reasons only: the input values can hold street and building names.

        Raise it `from None`: a chained ValidationError would carry those values anyway.
        """
        problems = "; ".join(
            f"{'.'.join(map(str, item['loc']))}: {item['msg']}"
            for item in error.errors(include_input=False, include_url=False)[:5]
        )
        return cls(f"{where}: {error.error_count()} format errors: {problems}")


class DeliveryTargetGone(Exception):
    """The channel will never accept messages for this address again (e.g. bot blocked)."""


class ScheduleSource(Protocol):
    async def fetch_schedules(self, address: Address, cherg_gpv: str) -> list[DaySchedule]:
        """Today's and (if published) tomorrow's schedules for the address, by day."""
        ...


class QueueLookup(Protocol):
    async def building_subqueues(
        self, city_id: int, street_id: int, building_name: str
    ) -> list[str]:
        """All subqueues a building belongs to (a building can have several power sources)."""
        ...


class CatalogSource(QueueLookup, Protocol):
    async def cities(self) -> list[City]: ...

    async def streets(self, city_id: int) -> list[Street]: ...

    async def buildings(self, city_id: int, street_id: int) -> list[Building]: ...


@runtime_checkable
class SearchCatalogSource(QueueLookup, Protocol):
    """A catalogue that only answers searches (YASNO: 20 matches at most).

    Its buildings carry no queue (`cherg_gpv` None): `building_subqueues` tells, once picked.
    """

    async def cities(self) -> list[City]: ...

    async def search_streets(self, city_id: int, query: str) -> list[Street]: ...

    async def search_buildings(
        self, city_id: int, street_id: int, query: str
    ) -> list[Building]: ...


@runtime_checkable
class StreetSearchCatalogSource(QueueLookup, Protocol):
    """Settlements and streets only answer searches; a street's houses come as a list (hoe).

    Its buildings carry no queue (`cherg_gpv` None): `building_subqueues` tells, once picked.
    """

    async def search_cities(self, query: str) -> list[City]: ...

    async def search_streets(self, city_id: int, query: str) -> list[Street]: ...

    async def buildings(self, city_id: int, street_id: int) -> list[Building]: ...


# `buildings` are the street's buildings the caller asks about. A source that lists the whole
# street ignores them; one that answers per building (hoe) asks only about these, so it finds
# nothing when given none.


class PlannedWorkSource(Protocol):
    async def planned_works(
        self, city_id: int, street_id: int, after: datetime, buildings: Collection[str] = ()
    ) -> list[PlannedWork]:
        """Planned works on the street that end after `after`."""
        ...


class EmergencyOutageSource(Protocol):
    async def emergency_outages(
        self, city_id: int, street_id: int, buildings: Collection[str] = ()
    ) -> list[PlannedWork]:
        """Emergency outages the oblenergo lists on the street, including ones it forgot to close."""
        ...


class CurrentOutageSource(EmergencyOutageSource, PlannedWorkSource, Protocol):
    """A region whose oblenergo lists both kinds of outage."""


@runtime_checkable
class LineSwitchingSource(Protocol):
    async def switchings(self, city_id: int, street_id: int) -> list[PlannedWork]:
        """The street's buildings listed as being moved to another line, whatever end they have."""
        ...


class Notifier(Protocol):
    async def send(self, address: str, kind: str, payload: Mapping[str, Any]) -> str | None:
        """An opaque ref of the delivered message, if the channel has one."""
        ...


class Repository(Protocol):
    async def register_user(
        self, provider: str, external_id: str, channel: str, address: str
    ) -> tuple[int, bool]:
        """Return the user id and whether this call created the user."""
        ...

    async def find_user(self, provider: str, external_id: str) -> int | None: ...

    async def add_subscription(
        self,
        user_id: int,
        label: str,
        city: City,
        street: Street,
        building: Building,
        subqueues: Sequence[str],
        tracked: Sequence[str],
        now: datetime,
    ) -> Subscription: ...

    async def remove_subscription(self, user_id: int, subscription_id: int) -> bool: ...

    async def user_subscriptions(self, user_id: int) -> list[Subscription]: ...

    async def subscription(self, user_id: int, subscription_id: int) -> Subscription | None:
        """Only if it belongs to `user_id`."""
        ...

    async def delete_user(self, user_id: int) -> None:
        """Removes the user with identities, delivery targets, subscriptions and outbox."""
        ...

    async def all_subscriptions(self) -> list[Subscription]: ...

    async def update_settings(
        self, user_id: int, subscription_id: int, changes: Mapping[str, Any]
    ) -> None:
        """Set the given settings columns on the subscription, only if it belongs to `user_id`."""
        ...

    async def set_queue_tracked(self, subscription_id: int, cherg_gpv: str, tracked: bool) -> bool:
        """False, changing nothing, if untracking would leave no tracked queue.

        The caller has checked that the subscription belongs to the user.
        """
        ...

    async def stale_subscriptions(self, checked_before: datetime) -> list[Subscription]:
        """Subscriptions whose subqueues were never checked or not since `checked_before`."""
        ...

    async def mark_checked(self, subscription_id: int, now: datetime) -> None: ...

    async def replace_subqueues(
        self,
        subscription_id: int,
        subqueues: Sequence[str],
        tracked: Sequence[str],
        now: datetime,
        messages: list[OutboxMessage],
    ) -> None:
        """Swap the stored queues, mark the subscription checked and enqueue messages atomically."""
        ...

    async def enqueue_messages(self, messages: list[OutboxMessage]) -> int:
        """Enqueue messages, skipping those whose dedupe key is already stored; returns how many were new."""
        ...

    async def queued_keys(self, dedupe_keys: list[str]) -> set[str]:
        """The given dedupe keys that are already in the outbox."""
        ...

    async def last_version_at(self, cherg_gpv: str) -> datetime | None:
        """When the newest stored schedule of the subqueue was fetched."""
        ...

    async def mark_polled(self, cherg_gpv: str, at: datetime) -> None: ...

    async def polled_at(self, cherg_gpv: str) -> datetime | None:
        """When the subqueue was last polled successfully, with or without schedules."""
        ...

    async def latest_schedule_day(self, cherg_gpv: str) -> date | None: ...

    async def latest_version(self, cherg_gpv: str, day: date) -> ScheduleVersion | None: ...

    async def save_version(self, version: ScheduleVersion, messages: list[OutboxMessage]) -> None:
        """Store the version (or mark an identical one as latest) and enqueue messages atomically."""
        ...

    async def due_messages(
        self, now: datetime, limit: int, max_attempts: int
    ) -> list[QueuedMessage]: ...

    async def count_users(self) -> int: ...

    async def snapshot(self) -> bytes:
        """A consistent copy of the whole database, for backups."""
        ...

    async def user_ids_on(self, channel: str) -> list[int]:
        """Users with an active delivery target on `channel`."""
        ...

    async def user_ids_without_address(
        self, channel: str, joined_after: datetime, joined_before: datetime
    ) -> list[int]:
        """Users reachable on `channel` who joined in that window and have no subscription."""
        ...

    async def count_pending_messages(self, max_attempts: int) -> int:
        """Messages not sent and not given up on."""
        ...

    async def delivery_targets(self, user_id: int) -> list[DeliveryTarget]: ...

    async def deactivate_target(self, target_id: int) -> None: ...

    async def add_feedback_messages(
        self, user_id: int, source_message_id: int | None, refs: Sequence[str], now: datetime
    ) -> None: ...

    async def feedback_thread(self, ref: str) -> FeedbackThread | None: ...

    async def mark_sent(self, message_id: int, now: datetime) -> None: ...

    async def mark_failed(self, message_id: int, error: str, retry_at: datetime) -> None: ...

    async def cached_catalog(self, key: str) -> tuple[Any, datetime] | None: ...

    async def store_catalog(self, key: str, value: Any, now: datetime) -> None: ...


class BackupSink(Protocol):
    async def store(self, name: str, content: bytes) -> None:
        """Keep a database backup somewhere off the server; raise if it was not kept."""
        ...


class Heartbeat(Protocol):
    async def beat(self) -> None:
        """Tell an outside monitor the worker is alive; never raises."""
        ...


class AdminAlerter(Protocol):
    async def alert(self, kind: AlertKind, details: str) -> str:
        """Tell the bot owner that something needs attention; returns the sent message's ref.

        `details` is technical, not for users.
        """
        ...
