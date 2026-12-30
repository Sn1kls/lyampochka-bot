import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from importlib.metadata import version
from typing import Any

import httpx
from pydantic import AwareDatetime, BaseModel, ValidationError, field_validator

from poweron.adapters.paced_http import PacedHttp
from poweron.core.domain.models import KYIV, Address, DaySchedule
from poweron.core.domain.providers import KREM, plain_subqueue
from poweron.core.domain.schedule import SUSPENDED_DAY, day_slots
from poweron.core.ports import ApiSchemaError, SourceError, SourceUnavailable

# DTEK's own site challenges the server (docs/kyiv-notes.md), so schedules come from a mirror.
URL = "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/kyiv-region.json"
ACTIONS_URL = "https://api.github.com/repos/uapowerguardkit/outage-data-ua/actions"
RUNS_URL = f"{ACTIONS_URL}/workflows/scheduled.yml/runs"
RUNS_CHECKED = 12  # an hour of them
FETCH_JOB, RENDER_JOB = " / Fetch and parse", "Render "
KYIV_JOB, KYIV_STEP = f"kyiv-region{FETCH_JOB}", "Normalize the regional schedule"
KYIV_RENDER_JOB = f"{RENDER_JOB}kyiv-region"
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
    update: str | None  # none in a backup schedule

    @field_validator("data", mode="before")
    @classmethod
    def _empty_lists(cls, value: Any) -> Any:
        """PHP writes an empty map as `[]`: no days, or a day without groups."""
        if value == []:
            return {}
        if isinstance(value, dict):
            return {day: {} if groups == [] else groups for day, groups in value.items()}
        return value


class _Meta(BaseModel):
    # Only with a backup schedule, read while DTEK's site does not answer; None: not sure.
    emergency: bool | None = None


class _Mirror(BaseModel):
    lastUpdated: AwareDatetime  # when the schedule last changed, not when it was last checked
    fact: _Fact
    meta: _Meta = _Meta()

    def published_at(self) -> datetime:
        if self.fact.update is None:
            return self.lastUpdated.astimezone(KYIV)
        try:
            return datetime.strptime(self.fact.update, "%d.%m.%Y %H:%M").replace(tzinfo=KYIV)
        except ValueError:
            raise ApiSchemaError(
                f"krem mirror: unexpected update time {self.fact.update!r}"
            ) from None


class _Run(BaseModel):
    id: int
    conclusion: str | None
    created_at: AwareDatetime


class _Runs(BaseModel):
    workflow_runs: list[_Run]


class _Step(BaseModel):
    name: str
    conclusion: str | None


class _Job(_Step):
    steps: list[_Step] = []


class _Jobs(BaseModel):
    jobs: list[_Job]

    def read_kyiv(self) -> bool:
        """Kyiv oblast was read and nothing shared broke; another region may have failed."""
        return any(
            job.name == KYIV_JOB
            and any(step.name == KYIV_STEP and step.conclusion == "success" for step in job.steps)
            for job in self.jobs
        ) and all(
            job.conclusion in ("success", "skipped") or _of_another_region(job.name)
            for job in self.jobs
        )


def _of_another_region(job: str) -> bool:
    return job not in (KYIV_JOB, KYIV_RENDER_JOB) and (
        job.endswith(FETCH_JOB) or job.startswith(RENDER_JOB)
    )


class KremMirrorClient:
    """Kyiv oblast schedules (DTEK KREM) from the public outage-data-ua repository."""

    def __init__(
        self,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(KYIV),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        on_suspended: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        """`on_suspended` hears of emergency shutdowns once a day (the admin)."""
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
        self._current: tuple[float, _Mirror | SourceError] | None = None
        self._newest: _Mirror | None = None
        # The flag may be gone for a run (the mirror switches between its sources, its news page
        # fails), so shutdowns last an hour after it. ponytail: in memory, lost on a restart.
        self._shutdowns_seen_at: datetime | None = None
        self._on_suspended = on_suspended
        self._reported_on: date | None = None
        self._good_run_at: datetime | None = None
        self._bad_runs: set[int] = set()  # asked about once: GitHub allows 60 calls an hour

    async def aclose(self) -> None:
        await self._http.aclose()

    async def fetch_schedules(self, address: Address, cherg_gpv: str) -> list[DaySchedule]:
        """The address is ignored: one file holds every group."""
        mirror = await self._mirror()
        today = self._now().astimezone(KYIV).date()
        schedules: list[DaySchedule] = []
        for midnight, groups in sorted(mirror.fact.data.items()):
            day = datetime.fromtimestamp(midnight, UTC).astimezone(KYIV).date()
            if not groups or day not in (today, today + timedelta(days=1)):
                continue
            try:
                slots = (
                    SUSPENDED_DAY
                    if self._recent(self._shutdowns_seen_at)
                    else day_slots(_codes(f"GPV{plain_subqueue(cherg_gpv)}", day, groups))
                )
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
                    created_at=mirror.published_at(),
                    slots=slots,
                )
            )
        return schedules

    async def _mirror(self) -> _Mirror:
        """A failure is kept as long as an answer: the other groups of a poll fail at once."""
        async with self._cache_lock:
            if self._current is None or self._monotonic() >= self._current[0]:
                result: _Mirror | SourceError
                try:
                    result = await self._fetch()
                except SourceError as error:
                    result = error
                self._current = (self._monotonic() + CACHE_SECONDS, result)
            found = self._current[1]
        if isinstance(found, SourceError):
            raise type(found)(str(found))
        return found

    async def _fetch(self) -> _Mirror:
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
        # The file holds today's date, so the first run after midnight always changes it.
        todays = mirror.lastUpdated.astimezone(KYIV).date() == self._now().astimezone(KYIV).date()
        if not self._recent(mirror.lastUpdated) and not (todays and await self._runs_well()):
            raise SourceUnavailable(
                f"krem mirror: not updated since {mirror.lastUpdated}, "
                f"last good run known: {self._good_run_at}"
            )
        if mirror.meta.emergency:
            # UTC: Python subtracts two Kyiv times by the wall clock, wrong when clocks change.
            self._shutdowns_seen_at = self._now().astimezone(UTC)
            await self._report_suspended()
        return mirror

    async def _report_suspended(self) -> None:
        """The mirror reads news headlines and may be wrong: the admin should check."""
        today = self._now().astimezone(KYIV).date()
        if self._on_suspended is not None and self._reported_on != today:
            self._reported_on = today
            await self._on_suspended(f"{KREM} {today}")

    def _recent(self, moment: datetime | None) -> bool:
        return moment is not None and self._now() - moment <= MAX_AGE

    async def _runs_well(self) -> bool:
        """GitHub is asked only once the last good run known is too old."""
        if self._recent(self._good_run_at):
            return True
        query = {"branch": "main", "status": "completed", "per_page": RUNS_CHECKED}
        for run in (await self._github(RUNS_URL, query, _Runs)).workflow_runs:
            if not self._recent(run.created_at):
                break
            if run.id in self._bad_runs or run.conclusion not in ("success", "failure"):
                continue
            jobs = await self._github(f"{ACTIONS_URL}/runs/{run.id}/jobs", {"per_page": 100}, _Jobs)
            if jobs.read_kyiv():
                self._good_run_at = run.created_at
                return True
            self._bad_runs.add(run.id)
        return False

    async def _github[Answer: BaseModel](
        self, url: str, query: dict[str, Any], answer: type[Answer]
    ) -> Answer:
        response = await self._http.get(
            url, query, {"Accept": "application/vnd.github+json"}, json=True
        )
        try:
            return answer.model_validate(response.json())
        except ValidationError as error:
            raise ApiSchemaError.from_validation("krem mirror runs", error) from None


def _codes(group: str, day: date, groups: dict[str, dict[str, str]]) -> list[str]:
    if (hours := groups.get(group)) is None:
        raise ApiSchemaError(f"krem mirror: no {group} on {day}")
    if sorted(hours) != sorted(HOURS) or not set(hours.values()) <= HOUR_CODES.keys():
        raise ApiSchemaError(f"krem mirror {group} {day}: unexpected hours {hours}")
    return [code for hour in HOURS for code in HOUR_CODES[hours[hour]]]
