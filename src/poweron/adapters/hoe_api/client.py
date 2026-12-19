import asyncio
import html
import logging
import re
import time
import zlib
from collections.abc import Awaitable, Callable, Collection
from datetime import UTC, date, datetime, timedelta
from importlib.metadata import version

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

from poweron.adapters.hoe_api.schedule import (
    SUBQUEUES,
    announced_day,
    parse_archive,
    parse_news,
    parse_post,
)
from poweron.adapters.paced_http import PacedHttp
from poweron.core.domain.models import (
    KYIV,
    Address,
    Building,
    City,
    DaySchedule,
    OutageKind,
    PlannedWork,
    Street,
)
from poweron.core.domain.providers import HOE, plain_subqueue, scoped_subqueue
from poweron.core.domain.schedule import day_slots
from poweron.core.domain.text import LATIN_LOOKALIKES, TYPE_PREFIX
from poweron.core.ports import ApiSchemaError, SourceError, SourceUnavailable

SITE = "https://hoe.com.ua"
# The days' posts are found through both: the news list has a post at once, the archive
# files it hours later but always under one title format. The «Погодинні відключення» page is
# not used: on 27.11 it dropped that day's 12:30 addition that the post kept.
NEWS = f"{SITE}/post/novini-kompaniji"
ARCHIVE = f"{SITE}/page/arhiv-grafikiv-pogodinnih-vidkljuchen-{{year}}"
CACHE_SECONDS = 60.0
# The site's lookup answers its 404 page to anything that does not look like jQuery.
AJAX = {"X-Requested-With": "XMLHttpRequest"}
LATIN = str.maketrans(LATIN_LOOKALIKES)
APOSTROPHES = re.compile(r"['ʼ’‘`]")
# «м. Кам'янець-Подільський (Кам’янець-Подільська громада)»
SETTLEMENT = re.compile(r"(?P<name>.+?)\s*\((?P<hromada>[^()]+)\)")
QUEUES = re.compile(r"підчерги:\s*<strong>([^<]*)</strong>")
NO_QUEUE = {"-", ""}
# «Відключення за адресою»: «Вид робіт», «Тип відключення», «Черга (ГПВ)», «Черга (ГАВ)»,
# «Початок», «Кінець».
EVENT_ROW = re.compile(r"<tr>\s*" + r"\s*".join([r"<td[^>]*>(.*?)</td>"] * 6) + r"\s*</tr>", re.S)
NO_EVENTS = "відсутнє зареєстроване відключення"
EVENT_KINDS = {"Аварійні": OutageKind.EMERGENCY, "Планові": OutageKind.PLANNED}
TAG = re.compile(r"<[^>]+>")

logger = logging.getLogger(__name__)


class _Named(BaseModel):
    id: int
    text: str


_NAMED = TypeAdapter(list[_Named])
# Day → subqueue → (when its codes were first seen, 48 slot codes).
type _Days = dict[date, dict[str, tuple[datetime, str]]]
type _Outages = dict[OutageKind, list[PlannedWork]]
_HOUSES = TypeAdapter(list[str])


class HoeClient:
    """Khmelnytskoblenergo's site: schedules from its daily posts, the «Перевірити чергу» lookup."""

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
        self._current: tuple[float, date, _Days] | None = None
        self._failure: tuple[float, SourceError] | None = None
        # The posts carry no publication time: a subqueue's day dates from when it was first seen.
        # ponytail: in memory, so a restart dates every current day anew.
        self._seen: dict[tuple[date, str], tuple[str, datetime]] = {}
        # (street id, house) → (expires at, its outages): both kinds come in one answer.
        self._events: dict[tuple[int, str], tuple[float, _Outages]] = {}
        self._events_failure: tuple[float, SourceUnavailable] | None = None

    async def aclose(self) -> None:
        await self._http.aclose()

    async def fetch_schedules(self, address: Address, cherg_gpv: str) -> list[DaySchedule]:
        """The address is ignored: one post holds every subqueue."""
        subqueue = plain_subqueue(cherg_gpv)
        if subqueue not in SUBQUEUES:
            return []
        return [
            DaySchedule(cherg_gpv=cherg_gpv, day=day, created_at=seen_at, slots=day_slots(codes))
            for day, subqueues in sorted((await self._current_days()).items())
            for seen_at, codes in [subqueues[subqueue]]
        ]

    async def search_cities(self, query: str) -> list[City]:
        cities = []
        for item in await self._search("settlements/", query):
            match = SETTLEMENT.fullmatch(item.text)
            name, hromada = (match["name"], match["hromada"]) if match else (item.text, None)
            cities.append(City(id=item.id, name=name, otg_name=hromada))
        return cities

    async def search_streets(self, city_id: int, query: str) -> list[Street]:
        return [
            Street(id=item.id, name=item.text)
            for item in await self._search(f"streets/{city_id}", query)
        ]

    async def buildings(self, city_id: int, street_id: int) -> list[Building]:
        response = await self._http.get(f"{SITE}/houses/{street_id}", {}, AJAX, json=True)
        names = _validate(_HOUSES, response.json(), "houses")
        return [Building(id=_stable_id(name), name=name, cherg_gpv=None) for name in names]

    async def building_subqueues(
        self, city_id: int, street_id: int, building_name: str
    ) -> list[str]:
        response = await self._http.post(
            f"{SITE}/shutdown-queues", {"streetId": str(street_id), "house": building_name}, AJAX
        )
        match = QUEUES.search(response.text)
        if match is None:
            raise ApiSchemaError("hoe shutdown-queues: no subqueue line")
        value = match.group(1).strip()
        if value in NO_QUEUE:  # «-»; the empty ГАВ line next to it suggests "" may come too
            return []
        subqueues = [part.strip() for part in value.split(",")]
        if not set(subqueues) <= SUBQUEUES:
            raise ApiSchemaError(f"hoe shutdown-queues: unknown subqueue {value[:40]!r}")
        return sorted(scoped_subqueue(HOE, subqueue) for subqueue in subqueues)

    async def emergency_outages(
        self, city_id: int, street_id: int, buildings: Collection[str] = ()
    ) -> list[PlannedWork]:
        return await self._building_outages(OutageKind.EMERGENCY, street_id, buildings)

    async def planned_works(
        self, city_id: int, street_id: int, after: datetime, buildings: Collection[str] = ()
    ) -> list[PlannedWork]:
        works = await self._building_outages(OutageKind.PLANNED, street_id, buildings)
        return [work for work in works if work.ends_at > after]

    async def _building_outages(
        self, kind: OutageKind, street_id: int, buildings: Collection[str]
    ) -> list[PlannedWork]:
        """The site answers for one building, so a street costs a request per asked building."""
        # ponytail: a request per subscribed building, paced 1/s, so about 300 buildings fill the
        # 5-minute pass and hold up Volyn's and Lviv's pushes in it. The bot shares this client's
        # pace in `all`, so a user's «Що далі» or `/add` waits up to a pass (4 s at 4 buildings).
        # Past that, read the РЕМ lists (`/shutdown/eventlist`) and ask only listed streets
        # (docs/khmelnytskyi-notes.md), or give the worker its own client.
        works: list[PlannedWork] = []
        for building in buildings:
            try:
                works += (await self._building_events(street_id, building))[kind]
            except ApiSchemaError as error:
                # Only this building is unreadable: its neighbours still get their pushes.
                logger.error("hoe outages of street %s, one house skipped: %s", street_id, error)
        return works

    async def _building_events(self, street_id: int, building: str) -> _Outages:
        cached = self._events.get((street_id, building))
        if cached and self._monotonic() < cached[0]:
            return cached[1]
        # While the site is down, one building's retries are enough: the rest fail at once.
        if self._events_failure and self._monotonic() < self._events_failure[0]:
            raise SourceUnavailable(str(self._events_failure[1]))
        try:
            response = await self._http.post(
                f"{SITE}/shutdown-events", {"streetId": str(street_id), "house": building}, AJAX
            )
        except SourceUnavailable as error:
            self._events_failure = (self._monotonic() + CACHE_SECONDS, error)
            raise
        self._events_failure = None
        events = _parse_events(response.text, street_id, building)
        now = self._monotonic()
        self._events = {key: value for key, value in self._events.items() if now < value[0]}
        self._events[street_id, building] = (now + CACHE_SECONDS, events)
        return events

    async def _search(self, path: str, query: str) -> list[_Named]:
        term = _search_term(query)
        if not term:
            return []
        response = await self._http.get(f"{SITE}/{path}", {"term": term}, AJAX, json=True)
        return _validate(_NAMED, response.json(), path)

    async def _current_days(self) -> _Days:
        today = self._now().astimezone(KYIV).date()
        async with self._cache_lock:
            if self._current:
                expires_at, cached_day, days = self._current
                if cached_day == today and self._monotonic() < expires_at:
                    return days
            # One failed pass is enough: the other subqueues of this poll fail at once.
            if self._failure and self._monotonic() < self._failure[0]:
                raise type(self._failure[1])(str(self._failure[1]))
            try:
                days = await self._fetch_days(today)
            except SourceError as error:
                self._failure = (self._monotonic() + CACHE_SECONDS, error)
                raise
            self._failure = None
            self._current = (self._monotonic() + CACHE_SECONDS, today, days)
            return days

    async def _fetch_days(self, today: date) -> _Days:
        wanted = (today, today + timedelta(days=1))
        archive = await self._archive(today.year)
        news = parse_news((await self._http.get(NEWS, {}, {})).text, NEWS, wanted)
        days: _Days = {}
        for day in wanted:
            links = list(dict.fromkeys(archive.get(day, []) + news.get(day, [])))
            if not links:
                continue  # not published: today unknown, the last version stays
            try:
                if len(links) > 1 or "/post/" not in links[0]:
                    raise ApiSchemaError(f"hoe {day}: {len(links)} entries, not one post")
                page = (await self._http.get(links[0], {}, {})).text
                if announced_day(page) != (day.day, day.month):
                    raise ApiSchemaError(f"hoe {day}: its post is about another day")
                subqueues = parse_post(page)
            except ApiSchemaError as error:
                if day == today:
                    raise  # a broken or cancelled today must reach the admin
                # A half-edited tomorrow must not hide today; it is read again next poll.
                logger.error("hoe schedule for %s skipped: %s", day, error)
                continue
            days[day] = {
                subqueue: (self._seen_at(day, subqueue, codes), codes)
                for subqueue, codes in subqueues.items()
            }
        self._seen = {key: seen for key, seen in self._seen.items() if key[0] >= today}
        return days

    async def _archive(self, year: int) -> dict[date, list[str]]:
        """A year's archive page; a new year's may not exist yet, and the news list covers it."""
        url = ARCHIVE.format(year=year)
        try:
            return parse_archive((await self._http.get(url, {}, {})).text, url)
        except SourceUnavailable as error:
            logger.warning("hoe archive %s unavailable: %s", year, error)
            return {}

    def _seen_at(self, day: date, subqueue: str, codes: str) -> datetime:
        seen = self._seen.get((day, subqueue))
        if seen is None or seen[0] != codes:
            seen = (codes, self._now().astimezone(KYIV))
            self._seen[(day, subqueue)] = seen
        return seen[1]


def _parse_events(page: str, street_id: int, building: str) -> _Outages:
    events: _Outages = {OutageKind.EMERGENCY: [], OutageKind.PLANNED: []}
    if NO_EVENTS in page:
        return events
    rows = EVENT_ROW.findall(page)
    if not rows or len(rows) != page.count("<tr>") - 1:  # the header is a <tr> too
        raise ApiSchemaError("hoe shutdown-events: neither outages nor «no outage»")
    for row in rows:
        work_kind, _type, _queue, _emergency_queue, starts, ends = (
            " ".join(html.unescape(TAG.sub(" ", cell)).split()) for cell in row
        )
        kind = EVENT_KINDS.get(work_kind)
        if kind is None:
            raise ApiSchemaError(f"hoe shutdown-events: unknown kind {work_kind[:40]!r}")
        work = PlannedWork(
            id=_stable_id(f"{building} {starts}"),
            street_id=street_id,
            starts_at=_event_time(starts),
            ends_at=_event_time(ends),
            reason="",
            building_names=(building,),
        )
        events[kind].append(work)
    return events


def _event_time(text: str) -> datetime:
    try:
        return datetime.strptime(text, "%d.%m.%Y %H:%M").replace(tzinfo=KYIV).astimezone(UTC)
    except ValueError:
        raise ApiSchemaError(f"hoe shutdown-events: unknown time {text[:40]!r}") from None


def _search_term(query: str) -> str:
    """The site matches a plain substring of the bare name, with its own apostrophe only."""
    text = TYPE_PREFIX.sub("", " ".join(query.casefold().translate(LATIN).split()))
    return max(APOSTROPHES.split(text), key=len).strip()


def _validate[Model](adapter: TypeAdapter[Model], data: object, endpoint: str) -> Model:
    try:
        return adapter.validate_python(data)
    except ValidationError as error:
        raise ApiSchemaError.from_validation(f"hoe {endpoint}", error) from None


def _stable_id(building_name: str) -> int:
    """Houses carry no id; the name gives one that survives a refetch."""
    return zlib.crc32(building_name.encode()) & 0x7FFFFFFF
