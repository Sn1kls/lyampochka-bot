"""Volyn: the districts the hourly schedule is limited to, from the schedule page's notice.

The notice is prose, so every word of it must be a known one: a wrong guess would silence the
reminders of a whole district, while an unread notice only leaves the schedule as published.
"""

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

LATIN_LOOKALIKES = str.maketrans("ABCEHIKMOPTXaceiopx", "АВСЕНІКМОРТХасеіорх")
NOTICE = re.compile(
    r"(?P<day>\d\d?)\.(?P<month>\d\d?)\.(?P<year>\d{4}) (?P<action>[^\d.,]+) (?:лише|тільки) [ву] "
    r"(?P<names>.+?) район(?:і|ах)(?: волинської)?(?: області)?"
    r"(?: \(для інших районів(?: волинської)?(?: області)? без обмежень\))?\.?"
)
ACTION_WORDS = set(
    "будуть застосовуватись застосовуватися застосовуються діятимуть діють заходи обмеження "
    "споживання графіки погодинного погодинних відключення відключень електроенергії".split()
)
DISTRICTS = {
    "володимирському": "Володимирський",
    "камінь-каширському": "Камінь-Каширський",
    "ковельському": "Ковельський",
    "луцькому": "Луцький",
}


def parse_notice(text: str) -> tuple[date, tuple[str, ...]] | None:
    """«28.12.2026 … обмеження … лише у Камінь-Каширському та Ковельському районах …» → the day
    and «Камінь-Каширський», «Ковельський»; None if it says anything else."""
    notice = NOTICE.fullmatch(_readable(text))
    if notice is None or not ACTION_WORDS.issuperset(notice["action"].split()):
        return None
    names = re.split(r", | та | і | й ", notice["names"])
    if not DISTRICTS.keys() >= set(names):
        return None
    try:
        day = date(int(notice["year"]), int(notice["month"]), int(notice["day"]))
    except ValueError:
        return None
    return day, tuple(DISTRICTS[name] for name in names)


def limited_districts(
    notices: Sequence[str], stored: Mapping[str, Any] | None, today: date
) -> dict[str, Any]:
    """The value of VOE_DISTRICTS_KEY after reading a page with these `notices`.

    Notices about days ahead leave today's stored districts alone: the page shows the next day
    in place of the current one. Without a notice about districts the schedule is for everyone,
    and so it is when any notice next to them is unreadable: it may say the opposite.
    """
    if not any("район" in _readable(text) for text in notices):
        return {"days": {}, "unreadable": []}
    parsed = [(text, parse_notice(text)) for text in notices]
    if unreadable := [text for text, notice in parsed if notice is None]:
        return {"days": {}, "unreadable": unreadable}
    days: dict[str, list[str]] = defaultdict(list)
    for _, notice in parsed:
        if notice is not None and notice[0] >= today:
            known = days[notice[0].isoformat()]
            known += [district for district in notice[1] if district not in known]
    this_day = today.isoformat()
    only_ahead = all(notice is not None and notice[0] > today for _, notice in parsed)
    if only_ahead and stored and this_day in stored["days"]:
        days[this_day] = stored["days"][this_day]
    return {"days": dict(days), "unreadable": []}


def _readable(text: str) -> str:
    return " ".join(text.translate(LATIN_LOOKALIKES).casefold().split())
