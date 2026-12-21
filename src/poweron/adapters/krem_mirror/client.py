import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from importlib.metadata import version
from typing import Any

import httpx
from pydantic import AwareDatetime, BaseModel, Field, ValidationError, field_validator

from poweron.adapters.paced_http import PacedHttp
from poweron.core.domain.models import KYIV, Address, DaySchedule
from poweron.core.domain.providers import plain_subqueue
from poweron.core.domain.schedule import day_slots
from poweron.core.ports import ApiSchemaError, SourceError, SourceUnavailable

# DTEK's own site challenges the server (docs/kyiv-notes.md), so schedules come from a mirror.
URL = "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/kyiv-region.json"
RUNS_URL = (
    "https://api.github.com/repos/uapowerguardkit/outage-data-ua"
    "/actions/workflows/scheduled.yml/runs"
)
CACHE_SECONDS = 60.0
# The mirror runs every 5 minutes but commits the file only when the schedule changes. A frozen
# file looks like a fine schedule, so an old one needs a recent good run behind it.
MAX_AGE = timedelta(hours=1)
OFF, ON, POSSIBLE = "1", "0", "10"
# An hour's two half-hour slots, by DTEK's legend (`preset.time_type`).
HOUR_CODES = {
    "yes": (ON, ON),
    "no": (OFF, OFF),
    "first": (OFF, ON),
    "second": (ON, OFF),
    "maybe": (POSSIBLE, POSSIBLE),
    "mfirst": (POSSIBLE, ON),
    "msecond": (ON, POSSIBLE),
}
HOURS = [str(hour) for hour in range(1, 25)]

logger = logging.getLogger(__name__)


class _Fact(BaseModel):
    data: dict[int, dict[str, dict[str, str]]]  # Unix time of Kyiv midnight → group → hour
    update: str

    @field_validator("data", mode="before")
    @classmethod
    def _empty_lists(cls, value: Any) -> Any:
        """PHP writes an empty map as `[]`: no days, or a day without groups."""
        if value == []:
            return {}
        if isinstance(value, dict):
            return {day: {} if groups == [] else groups for day, groups in value.items()}
        return value


class _Mirror(BaseModel):
    lastUpdated: AwareDatetime  # when the schedule last changed, not when it was last checked
    fact: _Fact


class _Run(BaseModel):
    created_at: AwareDatetime


class _Runs(BaseModel):
    workflow_runs: list[_Run] = Field(min_length=1)


class KremMirrorClient:
    """Kyiv oblast schedules (DTEK KREM) from the public outage-data-ua repository."""

    def __init__(
        self,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(KYIV),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._http = PacedHttp(
            httpx.AsyncClient(
                headers={"User-Agent": f"poweron-bot/{version('poweron')} (personal use)"},
                timeout=30,
            ),
            monotonic,
            sleep,
        )
        self._now = now
        self._monotonic = monotonic
        self._cache_lock = asyncio.Lock()
        self._current: tuple[float, _Fact | SourceError] | None = None
        self._newest: _Mirror | None = None

    async def aclose(self) -> None:
        await self._http.aclose()

    async def fetch_schedules(self, address: Address, cherg_gpv: str) -> list[DaySchedule]:
        """The address is ignored: one file holds every group."""
        fact = await self._fact()
        today = self._now().astimezone(KYIV).date()
        schedules: list[DaySchedule] = []
        for midnight, groups in sorted(fact.data.items()):
            day = datetime.fromtimestamp(midnight, UTC).astimezone(KYIV).date()
            if not groups or day not in (today, today + timedelta(days=1)):
                continue
            try:
                codes = _codes(f"GPV{plain_subqueue(cherg_gpv)}", day, groups)
            except ApiSchemaError as error:
                # Days go in order: an unreadable tomorrow must not hide the today already read.
                if not schedules:
                    raise
                logger.error("day skipped: %s", error)
                continue
            schedules.append(
                DaySchedule(
                    cherg_gpv=cherg_gpv,
                    day=day,
                    created_at=_published_at(fact.update),
                    slots=day_slots(codes),
                )
            )
        return schedules

    async def _fact(self) -> _Fact:
        """A failure is kept as long as an answer: the other groups of a poll fail at once."""
        async with self._cache_lock:
            if self._current is None or self._monotonic() >= self._current[0]:
                result: _Fact | SourceError
                try:
                    result = await self._fetch()
                except SourceError as error:
                    result = error
                self._current = (self._monotonic() + CACHE_SECONDS, result)
            found = self._current[1]
        if isinstance(found, SourceError):
            raise type(found)(str(found))
        return found

    async def _fetch(self) -> _Fact:
        response = await self._http.get(URL, {}, {"Accept": "application/json"}, json=True)
        try:
            mirror = _Mirror.model_validate(response.json())
        except ValidationError as error:
            raise ApiSchemaError.from_validation("krem mirror", error) from None
        # GitHub's caches may answer with an older copy than the one already read.
        if self._newest is not None and mirror.lastUpdated < self._newest.lastUpdated:
            mirror = self._newest
        if mirror.lastUpdated <= self._now():  # a wrong time ahead would shut out later copies
            self._newest = mirror
        if self._now() - mirror.lastUpdated > MAX_AGE:
            last_run = await self._last_good_run()
            if self._now() - last_run > MAX_AGE:
                raise SourceUnavailable(f"krem mirror: no good run since {last_run}")
        return mirror.fact

    async def _last_good_run(self) -> datetime:
        """A run is a success only when every region was read, Kyiv oblast included."""
        response = await self._http.get(
            RUNS_URL,
            {"branch": "main", "status": "success", "per_page": 1},
            {"Accept": "application/vnd.github+json"},
            json=True,
        )
        try:
            return _Runs.model_validate(response.json()).workflow_runs[0].created_at
        except ValidationError as error:
            raise ApiSchemaError.from_validation("krem mirror runs", error) from None


def _published_at(update: str) -> datetime:
    try:
        return datetime.strptime(update, "%d.%m.%Y %H:%M").replace(tzinfo=KYIV)
    except ValueError:
        raise ApiSchemaError(f"krem mirror: unexpected update time {update!r}") from None


def _codes(group: str, day: date, groups: dict[str, dict[str, str]]) -> list[str]:
    if (hours := groups.get(group)) is None:
        raise ApiSchemaError(f"krem mirror: no {group} on {day}")
    if sorted(hours) != sorted(HOURS) or not set(hours.values()) <= HOUR_CODES.keys():
        raise ApiSchemaError(f"krem mirror {group} {day}: unexpected hours {hours}")
    return [code for hour in HOURS for code in HOUR_CODES[hours[hour]]]
