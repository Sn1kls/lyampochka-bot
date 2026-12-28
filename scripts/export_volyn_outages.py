"""Export the outages going on now in the whole Volyn oblast (emergency and planned).

The page (energy.volyn.ua …/chomu-nemaie-elektropostachannia/) is behind a Cloudflare challenge
for the production server, so this runs every 5 minutes on the owner's Mac and the result is
piped into the bot: see `scripts/sync_volyn_outages.sh`. The site refreshes it as often
(its text says 30 minutes, its «Оновлено» stamp moves every 5).

The settlement field matches a substring and results are not capped, so one request per vowel
covers every settlement. Stdlib only, sequential, at least 1.5 s between requests.

The schedule page is read too: only its text says when the hourly schedule applies in some
districts of the oblast and not in others; the schedule image, which the server reads, does not.

Output (stdout): JSON `{"rows": [[district, settlement, street, [building, …], kind, start, end,
reason], …], "notices": [text, …]}`; kind is one of KINDS, start and end are Kyiv wall clock
"YYYY-MM-DD HH:MM". Rows that apply the hourly schedule are left out: the bot shows those
already. `notices` are the schedule page's lines about districts as they are (the server parses
them), or null if the page could not be read.

With VOLYN_HISTORY set, every snapshot is also added to the day's file in that folder (gzip JSON
Lines, with the time in "at"), to see later how long the rows stay and what a line switching turns into.
"""

import gzip
import http.client
import json
import os
import re
import signal
import sys
import time
from html.parser import HTMLParser
from types import FrameType

from export_volyn_queues import (
    LATIN_LOOKALIKES,
    REQUEST_INTERVAL,
    VOWELS,
    TableParser,
    buildings,
    get,
    post,
)

URL = "https://energy.volyn.ua/spozhyvacham/perervy-u-elektropostachanni/chomu-nemaie-elektropostachannia/"
SCHEDULE_URL = (
    "https://energy.volyn.ua/spozhyvacham/perervy-u-elektropostachanni/hrafik-vidkliuchen/"
)
SCHEDULE_PAGE_MARK = "Архів графіків погодинного відключення"
USER_AGENT = "poweron-bot (personal use; outages every 5 min)"
HEADER = ["Район", "Нас. пункт", "Вулиця", "Будинок", "Тип", "Причина"]
KINDS = {
    "Аварійне вимкнення": "emergency",
    "Планове вимкнення": "planned",
    "Оперативне перемиканя": "switching",  # the site's spelling
    "Оперативне перемикання": "switching",
}
SCHEDULE_KINDS = {"Застосування ГПВ", "Застосування ГАВ"}
NOTHING_FOUND = "вимкнень не знайдено"
DATE_TIME = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d")
# A line about districts, or one that may cancel it. The site also marks its notices red.
NOTICE = re.compile(
    r"район|всій (?:волинській )?області|^\d\d?\.\d\d?\.\d{4}.*(?:обмежен|графік|відключен)"
)
NOTICE_CLASS = "text-danger"
INLINE_TAGS = {"a", "b", "br", "em", "font", "i", "span", "strong", "u"}
MAX_NOTICES = 10  # the import's limits
MAX_NOTICE_LENGTH = 1000
HISTORY_TIMEOUT = 20  # seconds

Row = tuple[str, str, str, tuple[str, ...], str, str, str, str]


def outage_rows(html: str) -> list[Row]:
    """The rows of one answer that are of KINDS; a page that is neither a table nor «not found»
    stops the export, so a changed layout never looks like a quiet oblast."""
    if "Фільтр:" not in html:
        raise SystemExit("the page has no filter line, layout changed?")
    parser = TableParser()
    parser.feed(html)
    table = [row for row in parser.rows if len(row) == len(HEADER) + 1]
    if not table:
        if NOTHING_FOUND not in html:
            raise SystemExit("no table and no «not found» line, layout changed?")
        return []
    if table[0][: len(HEADER)] != HEADER:
        raise SystemExit(f"unexpected table header: {table[0]}")
    rows: list[Row] = []
    for district, settlement, street, cell, raw_kind, reason, dates in table[1:]:
        kind = raw_kind.translate(LATIN_LOOKALIKES)  # «Аварiйне» came with a Latin «i»
        if kind in SCHEDULE_KINDS:
            continue
        if kind not in KINDS:
            print(f"  skipped an unknown outage type: {kind!r}", file=sys.stderr)
            continue
        start_end = DATE_TIME.findall(dates)
        if KINDS[kind] == "switching" and len(start_end) == 1:
            start_end *= 2  # the bot does not use its end
        names = tuple(buildings(cell))
        if len(start_end) != 2:  # e.g. no expected end yet: one odd row must not stop the rest
            print(f"  skipped a row without start and end: {dates!r}", file=sys.stderr)
        elif names:  # a row with only the «<>» placeholder names no building
            row = (district, settlement, street, names, KINDS[kind], *start_end, reason[:256])
            rows.append(row)
    return rows


class LinesParser(HTMLParser):
    """The page's visible text, a line per block element."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines = [""]
        self.marked: set[int] = set()  # indexes of the lines in the notices' colour
        self._hidden = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._hidden = tag in {"script", "style"}
        if tag not in INLINE_TAGS:
            self.lines.append("")
        if tag == "br":
            self.lines[-1] += " "
        if NOTICE_CLASS in (dict(attrs).get("class") or "").split():
            self.marked.add(len(self.lines) - 1)

    def handle_endtag(self, tag: str) -> None:
        self._hidden = False
        if tag not in INLINE_TAGS:
            self.lines.append("")

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.lines[-1] += data


def district_notices(html: str) -> list[str]:
    """The schedule page's notices, e.g. «28.12.2026 … лише у … районах»."""
    parser = LinesParser()
    parser.feed(html)
    lines = [" ".join(line.split()) for line in parser.lines]
    if not any(SCHEDULE_PAGE_MARK in line for line in lines):
        raise ValueError("not the schedule page, layout changed?")
    notices = [
        line[:MAX_NOTICE_LENGTH]
        for index, line in enumerate(lines)
        if (line and index in parser.marked)
        or NOTICE.search(line.translate(LATIN_LOOKALIKES).casefold())
    ]
    return notices[:MAX_NOTICES]


def read_notices() -> list[str] | None:
    """Best effort: the outages matter more than the notice."""
    try:
        return district_notices(get(SCHEDULE_URL, USER_AGENT))
    except (OSError, http.client.HTTPException, ValueError) as error:
        print(f"  no district notices: {error}", file=sys.stderr)
        return None


def _give_up(signal_number: int, frame: FrameType | None) -> None:
    raise TimeoutError("no answer from the disk")


def keep(snapshot: dict[str, object]) -> None:
    """Best effort: the history is on an external disk that may be unplugged, or hang while macOS
    asks the owner to allow it. The outages are sent only after this returns."""
    folder = os.environ.get("VOLYN_HISTORY")
    if not folder:
        return
    line = json.dumps({"at": time.strftime("%Y-%m-%d %H:%M"), **snapshot}, ensure_ascii=False)
    # A file per day: a write cut short spoils the rest of its gzip file.
    path = os.path.join(folder, time.strftime("%Y-%m-%d") + ".jsonl.gz")
    signal.signal(signal.SIGALRM, _give_up)
    signal.setitimer(signal.ITIMER_REAL, HISTORY_TIMEOUT)
    try:
        with gzip.open(path, "at", encoding="utf-8") as history:
            history.write(line + "\n")
    except OSError as error:
        print(f"  history not written: {error}", file=sys.stderr)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def main() -> None:
    found: set[Row] = set()
    for vowel in VOWELS:
        found.update(outage_rows(post(URL, {"formCity": vowel, "formStreet": ""}, USER_AGENT)))
        time.sleep(REQUEST_INTERVAL)
    rows = [[*row[:3], list(row[3]), *row[4:]] for row in sorted(found)]
    snapshot = {"rows": rows, "notices": read_notices()}
    json.dump(snapshot, sys.stdout, ensure_ascii=False)
    keep(snapshot)
    print(f"{len(rows)} outages", file=sys.stderr)


if __name__ == "__main__":
    main()
