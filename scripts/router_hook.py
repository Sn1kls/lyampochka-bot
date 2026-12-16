"""Claude Code hook: tells agents when the home router is about to lose power.

Runs on the owner's Mac for every tool call and prompt, so it only reads a cached answer and
lets a background process ask the server (`poweron.router_status`, over ssh). It never blocks
or fails a call. Set up in README, "Router and agents". Standard library only, Python 3.9+.

    router_hook.py            # the hook itself: event JSON on stdin
    router_hook.py --check    # ask the server now and print the answer, to test the setup
    router_hook.py --refresh  # what the hook starts in the background
"""

from __future__ import annotations

import json
import os
import sys
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path

CACHE = Path.home() / ".cache" / "lyampochka"
ROUTERS = CACHE / "routers.json"
LAST_ASKED = CACHE / "last-asked"
REFRESH_SECONDS = 180
REFRESH_SECONDS_WARNED = 60  # the owner may press the button any moment
CACHE_LIFE_SECONDS = 600  # after a break the first call only asks, and a later one tells
WARN_MINUTES = 15
WARN_AGAIN_MINUTES = 5
REMOTE_COMMAND = "cd ~/lyampochka-bot && docker compose exec -T bot python -m poweron.router_status"
FIELDS = {"label", "on_powerbank_since", "offline_from", "offline_until"}
ADVICE = (
    "The internet on this machine may go down with the router. Finish the current step. "
    "Do not start anything long or hard to undo (a deploy, a migration, a release, a fan-out "
    "of agents). Tell the user to see to the router and press the button under /router in "
    "@lyampochka_bot."
)


def main() -> None:
    if "--check" in sys.argv:
        print(json.dumps(refresh(), ensure_ascii=False, indent=2))
    elif "--refresh" in sys.argv:
        refresh()
    else:
        with suppress(Exception):  # a broken hook must never get in the way of a tool call
            run_hook(json.load(sys.stdin))


def run_hook(event: dict[str, str]) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    agent = f"{event.get('session_id')}-{event.get('agent_id')}"
    told_file = CACHE / f"told-{''.join(filter(is_file_name_safe, agent))}"
    told = told_file.read_text() if told_file.exists() else ""
    refresh_in_background(REFRESH_SECONDS_WARNED if told else REFRESH_SECONDS)
    if age(ROUTERS) > CACHE_LIFE_SECONDS:
        return
    routers = json.loads(ROUTERS.read_text())
    key, text = warning(routers, time.time())
    if key == told:
        return
    told_file.write_text(key)
    output = {
        "hookEventName": event["hook_event_name"],
        "additionalContext": text or all_clear(routers),
    }
    print(json.dumps({"hookSpecificOutput": output}))


def warning(routers: list[dict[str, str | None]], now: float) -> tuple[str, str]:
    """What is about to lose power, and a key that changes when it is worth telling again."""
    keys, facts = [], []
    for router in routers:
        start, end = router["offline_from"], router["offline_until"]
        if start is None or (end is not None and timestamp(end) <= now):
            continue
        minutes = (timestamp(start) - now) / 60
        if minutes > WARN_MINUTES:
            continue
        stage = "now" if minutes <= 0 else "soon" if minutes <= WARN_AGAIN_MINUTES else "ahead"
        keys.append(f"{json.dumps(router['label'])} {start} {stage}")
        facts.append(fact(router, start, minutes))
    return "\n".join(keys), " ".join([*facts, ADVICE]) if facts else ""


def fact(router: dict[str, str | None], start: str, minutes: float) -> str:
    label = json.dumps(router["label"], ensure_ascii=False)
    when = f"at {clock(start)}" + (f" (in {minutes:.0f} min)" if minutes > 0 else "")
    since, end = router["on_powerbank_since"], router["offline_until"]
    if since is not None:
        return (
            f"The router at {label} has run from a powerbank since {clock(since)}, "
            f"which is expected to be empty {when}."
        )
    until = f", until {clock(end)}" if end is not None else ""
    return (
        f"The power at {label} is scheduled to go off {when}{until}. "
        "The user has not confirmed that the router is on a powerbank."
    )


def all_clear(routers: list[dict[str, str | None]]) -> str:
    text = "The earlier warning about the router no longer applies: go on as usual."
    for router in routers:
        since, end = router["on_powerbank_since"], router["offline_from"]
        if since is not None and end is not None:
            label = json.dumps(router["label"], ensure_ascii=False)
            text += f" The router at {label} is on a powerbank, expected to last to {clock(end)}."
    return text


def refresh_in_background(after_seconds: float) -> None:
    if age(LAST_ASKED) < after_seconds or not os.environ.get("LYAMPOCHKA_SSH"):
        return
    import subprocess  # here, as it is slow to load and most calls do not need it

    LAST_ASKED.touch()
    subprocess.Popen(
        [sys.executable, __file__, "--refresh"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def refresh() -> list[dict[str, str | None]]:
    import subprocess

    target = os.environ.get("LYAMPOCHKA_SSH")
    if not target:
        sys.exit("set LYAMPOCHKA_SSH to the server, e.g. ubuntu@<server>")
    answer = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", target, REMOTE_COMMAND],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if answer.returncode != 0:
        sys.exit(f"the server did not answer: {answer.stderr.strip()}")
    routers = json.loads(answer.stdout)
    if not isinstance(routers, list) or not all(
        isinstance(router, dict) and router.keys() >= FIELDS for router in routers
    ):
        sys.exit("the server's answer has an unexpected format")
    CACHE.mkdir(parents=True, exist_ok=True)
    LAST_ASKED.touch()
    partial = CACHE / f"routers.{os.getpid()}"
    partial.write_text(json.dumps(routers))
    partial.replace(ROUTERS)  # hooks read it all the time
    for old in CACHE.glob("told-*"):
        if age(old) > 24 * 3600:
            old.unlink(missing_ok=True)
    return routers


def is_file_name_safe(character: str) -> bool:
    return character.isalnum() or character == "-"


def age(path: Path) -> float:
    return time.time() - path.stat().st_mtime if path.exists() else float("inf")


def timestamp(moment: str) -> float:
    return datetime.fromisoformat(moment).timestamp()


def clock(moment: str) -> str:
    """The server sends Kyiv time; the Mac's own zone only decides whether it is today."""
    parsed = datetime.fromisoformat(moment)
    is_today = parsed.date() == datetime.now(parsed.tzinfo).date()
    return f"{parsed:%H:%M}" if is_today else f"{parsed:%d.%m %H:%M}"


if __name__ == "__main__":
    main()
