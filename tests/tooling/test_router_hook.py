"""The hook as Claude Code runs it: a process with JSON on stdin, here with a fake ssh."""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from poweron.core.domain.models import KYIV

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "router_hook.py"


class Mac:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.cache = root / ".cache" / "lyampochka" / "routers.json"
        self.answer = root / "answer.json"
        ssh = root / "ssh"
        ssh.write_text(f'#!/bin/sh\necho "$@" >> {root}/ssh.log\ncat {self.answer}\n')
        ssh.chmod(0o755)

    def run(self, *arguments: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *arguments],
            input=stdin,
            env={
                "HOME": str(self.root),
                "PATH": f"{self.root}:{os.environ['PATH']}",
                "LYAMPOCHKA_SSH": "bot@server",
            },
            capture_output=True,
            text=True,
            timeout=20,
        )

    def knows(self, **state: Any) -> None:
        """The server answers with one router in this state, and the Mac has just asked."""
        self.answer.write_text(json.dumps([router(**state)]))
        assert self.run("--refresh").returncode == 0

    def tool_call(self, session: str = "main", **fields: str) -> str | None:
        event = {"hook_event_name": "PreToolUse", "session_id": session, **fields}
        result = self.run(stdin=json.dumps(event))
        assert (result.returncode, result.stderr) == (0, "")
        if not result.stdout:
            return None
        output = json.loads(result.stdout)["hookSpecificOutput"]
        assert output.keys() == {"hookEventName", "additionalContext"}
        assert output["hookEventName"] == "PreToolUse"
        return str(output["additionalContext"])


def router(
    offline_in: float | None = None, lasts: float | None = 60, powerbank_for: float | None = None
) -> dict[str, str | None]:
    now = datetime.now(KYIV)

    def at(minutes: float | None) -> str | None:
        return None if minutes is None else (now + timedelta(minutes=minutes)).isoformat()

    until = None if offline_in is None or lasts is None else offline_in + lasts
    return {
        "label": "Дім",
        "on_powerbank_since": at(None if powerbank_for is None else -powerbank_for),
        "offline_from": at(offline_in),
        "offline_until": at(until),
    }


@pytest.fixture
def mac(tmp_path: Path) -> Mac:
    return Mac(tmp_path)


def test_an_outage_soon_is_told_once_per_agent(mac: Mac) -> None:
    mac.knows(offline_in=10)

    told = mac.tool_call()

    assert told is not None
    assert "Дім" in told and "not confirmed" in told and "Do not start" in told
    assert mac.tool_call() is None
    assert mac.tool_call(agent_id="sub-1") is not None
    assert mac.tool_call(session="other") is not None


def test_a_distant_outage_and_no_outage_are_silent(mac: Mac) -> None:
    mac.knows(offline_in=40)
    assert mac.tool_call() is None

    mac.knows(offline_in=None)
    assert mac.tool_call() is None


def test_the_warning_is_repeated_closer_to_the_outage_and_once_it_starts(mac: Mac) -> None:
    for minutes in (12, 4, -1):
        mac.knows(offline_in=minutes)
        assert mac.tool_call() is not None
        assert mac.tool_call() is None


def test_switching_to_the_powerbank_lifts_the_warning(mac: Mac) -> None:
    mac.knows(offline_in=10)
    mac.tool_call()

    mac.knows(offline_in=240, lasts=None, powerbank_for=0)

    lifted = mac.tool_call()
    assert lifted is not None and "no longer applies" in lifted and "powerbank" in lifted
    assert mac.tool_call() is None
    assert mac.tool_call(session="never warned") is None


def test_a_powerbank_near_its_end_is_told(mac: Mac) -> None:
    mac.knows(offline_in=10, lasts=None, powerbank_for=230)

    told = mac.tool_call()

    assert told is not None and "powerbank" in told and "empty" in told


def test_an_outage_that_is_over_is_not_told(mac: Mac) -> None:
    mac.knows(offline_in=-60, lasts=30)

    assert mac.tool_call() is None


def test_one_dead_router_does_not_hide_another_outage(mac: Mac) -> None:
    def knows(minutes: float) -> None:
        soon = {**router(offline_in=minutes), "label": "Ківерці"}
        mac.answer.write_text(json.dumps([dead, soon]))
        mac.run("--refresh")

    dead = router(offline_in=-600, lasts=None, powerbank_for=840)
    knows(60)
    told = mac.tool_call()
    assert told is not None and "Дім" in told and "Ківерці" not in told

    for minutes in (12, 4):
        knows(minutes)
        told = mac.tool_call()
        assert told is not None and "Ківерці" in told
        assert mac.tool_call() is None


def test_the_first_call_asks_the_server_in_the_background(mac: Mac) -> None:
    mac.answer.write_text(json.dumps([router(offline_in=10)]))

    assert mac.tool_call() is None  # nothing is known yet, and the agent does not wait

    deadline = time.monotonic() + 10
    while not mac.cache.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert mac.tool_call() is not None
    assert "router_status" in (mac.root / "ssh.log").read_text()
    assert len((mac.root / "ssh.log").read_text().splitlines()) == 1  # shared by every call


def test_an_old_answer_is_not_trusted_after_a_break(mac: Mac) -> None:
    """The owner may have switched the router while no agent was asking."""
    mac.knows(offline_in=-30, lasts=None, powerbank_for=270)
    an_hour_ago = time.time() - 3600
    os.utime(mac.cache, (an_hour_ago, an_hour_ago))

    assert mac.tool_call() is None


def test_yesterdays_powerbank_is_told_with_its_date(mac: Mac) -> None:
    mac.knows(offline_in=-1200, lasts=None, powerbank_for=1440)

    told = mac.tool_call()

    yesterday = datetime.now(KYIV) - timedelta(days=1)
    assert told is not None and f"since {yesterday:%d.%m} " in told


@pytest.mark.parametrize("answer", ["", "not json", '{"label": 1}', "[1]", '[{"label": "x"}]'])
def test_a_bad_answer_keeps_what_was_known(mac: Mac, answer: str) -> None:
    mac.knows(offline_in=10)
    mac.answer.write_text(answer)

    assert mac.run("--refresh").returncode != 0

    assert mac.tool_call() is not None


@pytest.mark.parametrize("stdin", ["", "not json", "[]"])
def test_the_hook_never_fails_a_tool_call(mac: Mac, stdin: str) -> None:
    mac.knows(offline_in=10)

    result = mac.run(stdin=stdin)

    assert result.returncode == 0


def test_check_shows_the_answer_or_the_error_to_a_person(mac: Mac) -> None:
    mac.answer.write_text(json.dumps([router(offline_in=300)]))
    assert "Дім" in mac.run("--check").stdout

    (mac.root / "ssh").write_text("#!/bin/sh\necho 'no route to host' >&2\nexit 255\n")
    failed = mac.run("--check")
    assert failed.returncode != 0
    assert "no route to host" in failed.stderr
