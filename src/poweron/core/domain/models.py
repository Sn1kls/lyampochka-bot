from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from poweron.core.domain.providers import TOE, provider_of
from poweron.core.domain.text import normalise

KYIV = ZoneInfo("Europe/Kyiv")
# Kyiv hours when a message that can wait is kept until the morning.
NIGHT_FROM, NIGHT_UNTIL = 22, 8


def is_night(now: datetime) -> bool:
    hour = now.astimezone(KYIV).hour
    return hour >= NIGHT_FROM or hour < NIGHT_UNTIL


class SlotState(StrEnum):
    ON = "on"
    OFF = "off"
    SWITCHING = "switching"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Interval:
    """[start, end) as aware UTC datetimes; display in KYIV."""

    start: datetime
    end: datetime
    state: SlotState


@dataclass(frozen=True)
class Address:
    city_id: int
    street_id: int
    building_name: str


@dataclass(frozen=True)
class City:
    id: int
    name: str
    otg_name: str | None


@dataclass(frozen=True)
class Street:
    id: int
    name: str


@dataclass(frozen=True)
class Building:
    id: int
    name: str
    cherg_gpv: str | None


@dataclass(frozen=True)
class PlannedWork:
    """A planned work or an emergency outage on one street, as the oblenergo lists it.

    Aware UTC instants; an empty `building_names` means the whole street.
    """

    id: int
    street_id: int
    starts_at: datetime
    ends_at: datetime
    reason: str
    building_names: tuple[str, ...]

    def affects(self, building_name: str) -> bool:
        listed = {normalise(name) for name in self.building_names}
        return not listed or normalise(building_name) in listed

    def going_on(self, building_name: str, now: datetime) -> bool:
        """The oblenergo leaves some outages open for days after their planned end."""
        return self.starts_at <= now < self.ends_at and self.affects(building_name)


class OutageKind(StrEnum):
    EMERGENCY = "emergency"
    PLANNED = "planned"
    # The light may go out for minutes while the line is switched: shown when asked, never pushed.
    SWITCHING = "switching"


@dataclass(frozen=True)
class CurrentOutage:
    """An outage going on right now on the subscription's building."""

    kind: OutageKind
    work: PlannedWork


@dataclass(frozen=True)
class DaySchedule:
    """`slots`: Kyiv wall-clock "HH:MM" -> raw value. Show `created_at` without tz conversion."""

    cherg_gpv: str
    day: date
    created_at: datetime
    slots: dict[str, str]


# ponytail: the owner's guess, one for everyone; a per-address setting once others report theirs.
POWERBANK_LIFE = timedelta(hours=4)


class MessageKind(StrEnum):
    SCHEDULE_UPDATED = "schedule_updated"
    SCHEDULE_SUSPENDED = "schedule_suspended"
    REMINDER_OFF = "reminder_off"
    REMINDER_ON = "reminder_on"
    ROUTER_TO_POWERBANK = "router_to_powerbank"
    ROUTER_TO_MAINS = "router_to_mains"
    ROUTER_POWERBANK_LOW = "router_powerbank_low"
    SUBQUEUES_CHANGED = "subqueues_changed"
    PLANNED_WORK = "planned_work"
    CURRENT_OUTAGE = "current_outage"
    MENU_UPDATED = "menu_updated"
    NO_ADDRESS = "no_address"
    FEEDBACK_REPLY = "feedback_reply"


@dataclass(frozen=True)
class Subscription:
    id: int
    user_id: int
    label: str
    address: Address
    city_name: str
    street_name: str
    building_id: int
    subqueues: tuple[str, ...]  # every queue of the building, tracked ones first
    tracked_subqueues: tuple[str, ...]
    notify_on_update: bool
    remind_before_off_min: int
    remind_before_on_min: int
    created_at: datetime
    remind_exact: bool = False  # outage reminders count down to the sure OFF, not the possible one
    watch_router: bool = False  # the user switches the router to a powerbank by hand
    on_powerbank_since: datetime | None = None  # only while `watch_router`

    @property
    def provider(self) -> str:
        """The first queue's: the repository lists tracked queues first (a Dnipropetrovsk house
        may have queues of both operators)."""
        return provider_of(self.subqueues[0])

    @property
    def by_queue(self) -> bool:
        """The user picked a queue, not an address: there is no street or building to ask about."""
        return not self.street_name

    @property
    def has_switching(self) -> bool:
        """Only Ternopil publishes possible (switching) outages day to day; Kyiv oblast's legend
        has them too, but none was seen, so it gets no setting for them."""
        return self.provider == TOE

    @property
    def powerbank_until(self) -> datetime | None:
        """When the router's powerbank is expected to be empty; None on the mains."""
        since = self.on_powerbank_since
        return None if since is None else since + POWERBANK_LIFE

    def on_powerbank(self, now: datetime) -> bool:
        """False once it should be empty, even if the user never said the router is back."""
        return self.powerbank_until is not None and now < self.powerbank_until

    @property
    def instance_key(self) -> str:
        """Id plus creation time: SQLite may reuse the id of a deleted subscription."""
        return f"{self.id}.{int(self.created_at.timestamp())}"


@dataclass(frozen=True)
class ScheduleVersion:
    cherg_gpv: str
    day: date
    created_at: datetime
    data_hash: str
    slots: dict[str, str]
    fetched_at: datetime


@dataclass(frozen=True)
class OutboxMessage:
    user_id: int
    kind: MessageKind
    payload: dict[str, Any]
    dedupe_key: str


@dataclass(frozen=True)
class FeedbackThread:
    """Who wrote the feedback behind an admin-side message; `user_id` None once they are forgotten.

    `source_message_id` is the message on the other side, for a Reply to it: the user's feedback
    behind an admin-side copy, or the admin's answer behind the reply a user got.
    """

    user_id: int | None
    source_message_id: int | None


@dataclass(frozen=True)
class QueuedMessage:
    id: int
    attempts: int
    message: OutboxMessage


@dataclass(frozen=True)
class DeliveryTarget:
    id: int
    channel: str
    address: str


@dataclass(frozen=True)
class DistrictLimits:
    """The only districts where a day's schedule applies; `spared`: the address is not in them.
    It is False for a subscription whose district is not known, e.g. one by queue."""

    districts: tuple[str, ...]
    spared: bool


@dataclass(frozen=True)
class DayView:
    """One subqueue's schedule for one day; `published_at` is when the source published it.

    `limited_to`: the only districts it applies in, for a subscription not known to be in them.
    A `spared` one is outside them, so its day is all light.
    """

    cherg_gpv: str
    day: date
    intervals: list[Interval]
    published_at: datetime
    checked_at: datetime
    limited_to: tuple[str, ...] = ()
    spared: bool = False

    @property
    def suspended(self) -> bool:
        """Emergency shutdowns: the day's schedule does not apply, so it has no intervals."""
        return not self.intervals


@dataclass(frozen=True)
class NextEvent:
    """The window in which the change happens; `latest` is the guaranteed moment, None if only possible."""

    power_on: bool
    earliest: datetime
    latest: datetime | None


class AlertKind(StrEnum):
    API_SCHEMA = "api_schema"
    API_DOWN = "api_down"
    SIDE_API_DOWN = "side_api_down"
    SCHEDULE_STALE = "schedule_stale"
    NEW_USER = "new_user"
    BACKUP_FAILED = "backup_failed"
    VOE_CATALOG_STALE = "voe_catalog_stale"
    VOE_CATALOG_IMPORTED = "voe_catalog_imported"
    VOE_OUTAGES_STALE = "voe_outages_stale"
    VOE_DISTRICTS_UNREADABLE = "voe_districts_unreadable"
    SCHEDULE_SUSPENDED = "schedule_suspended"


@dataclass(frozen=True)
class SubqueueStatus:
    cherg_gpv: str
    polled_at: datetime | None
    latest_schedule_day: date | None


@dataclass(frozen=True)
class StatusReport:
    version: str
    users: int
    subscriptions: int
    pending_messages: int
    subqueues: tuple[SubqueueStatus, ...]
    stale_after: timedelta
