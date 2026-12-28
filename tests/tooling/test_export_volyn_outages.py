import gzip
import importlib.util
import json
import sys
import threading
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
sys.path.insert(0, str(ROOT / "scripts"))  # the export imports its sibling export_volyn_queues
spec = importlib.util.spec_from_file_location(
    "export_volyn_outages", ROOT / "scripts" / "export_volyn_outages.py"
)
assert spec and spec.loader
export = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export)


def test_emergency_and_planned_rows_are_kept_and_schedule_rows_left_out() -> None:
    rows = export.outage_rows((FIXTURES / "voe_outages_lutsk.html").read_text())

    assert Counter(row[4] for row in rows) == {"planned": 6, "emergency": 3}
    assert (
        "Луцький",
        "Луцьк",
        "Андрія Марцинюка",
        ("1", "3", "9"),
        "emergency",
        "2026-11-26 10:10",
        "2026-11-26 16:00",
        "Аварійний випадок в мережах",
    ) in rows


def test_nothing_found_is_an_empty_answer() -> None:
    assert export.outage_rows((FIXTURES / "voe_outages_none.html").read_text()) == []


def test_a_changed_layout_stops_the_export() -> None:
    page = (FIXTURES / "voe_outages_none.html").read_text().replace("вимкнень не знайдено", "")

    with pytest.raises(SystemExit):
        export.outage_rows(page)


def test_a_type_spelled_with_a_latin_letter_is_the_same_type() -> None:
    page = (FIXTURES / "voe_outages_lutsk.html").read_text()
    typo = page.replace("Аварійне вимкнення", "Авар\u0069йне вимкнення")  # seen on 2026-11-30

    assert typo != page
    assert export.outage_rows(typo) == export.outage_rows(page)


def test_a_line_switching_is_its_own_kind() -> None:
    page = (FIXTURES / "voe_outages_lutsk.html").read_text()
    # The site's spelling.
    switching = page.replace("Аварійне вимкнення", "Оперативне перемиканя")

    kinds = Counter(row[4] for row in export.outage_rows(switching))
    assert kinds == {"planned": 6, "switching": 3}


NOTICE = (
    "28.12.2026 будуть застосовуватись заходи обмеження споживання лише у Камінь-Каширському та "
    "Ковельському районах Волинської області (для інших районів області без обмежень)."
)


def test_the_notice_about_districts_is_found_on_the_schedule_page() -> None:
    page = (FIXTURES / "voe_schedule_page_districts.html").read_text()

    assert export.district_notices(page) == [NOTICE]


@pytest.mark.parametrize(
    ("addition", "sent"),
    [
        ("<p>28.12.2026 з 16:00 графіки діють всюди</p>", "28.12.2026 з 16:00 графіки діють всюди"),
        ("<p>УВАГА! З 14:00 – по всій області</p>", "УВАГА! З 14:00 – по всій області"),
        ("<p>З 14:00 по всій Волинській області</p>", "З 14:00 по всій Волинській області"),
        ('<p class="mb-1 text-danger"><b>З 14:00</b> для всіх</p>', "З 14:00 для всіх"),
    ],
)
def test_a_notice_that_may_cancel_the_one_about_districts_is_sent_too(
    addition: str, sent: str
) -> None:
    page = (FIXTURES / "voe_schedule_page_districts.html").read_text()

    assert export.district_notices(page.replace("<hr>", addition, 1)) == [NOTICE, sent]


def test_a_line_break_does_not_cut_the_notice() -> None:
    page = (FIXTURES / "voe_schedule_page_districts.html").read_text()
    longer = page.replace("обмежень).</strong>", "обмежень)<br>з 08:00 до 12:00.</strong>")

    assert export.district_notices(longer) == [f"{NOTICE[:-1]} з 08:00 до 12:00."]


def test_a_hidden_notice_is_not_a_notice() -> None:
    page = (FIXTURES / "voe_schedule_page_districts.html").read_text()
    hidden = page.replace('<p class="text-danger">', "<!--").replace(
        "обмежень).</strong></p>", "-->"
    )

    assert hidden != page
    assert export.district_notices(hidden) == []


def test_another_page_is_not_a_page_without_notices() -> None:
    with pytest.raises(ValueError):
        export.district_notices("<html><title>Just a moment...</title></html>")


def test_a_failed_schedule_page_does_not_stop_the_outages(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refused(url: str, user_agent: str) -> str:
        raise OSError("403")

    page = (FIXTURES / "voe_outages_lutsk.html").read_text()
    monkeypatch.setattr(export, "get", refused)
    monkeypatch.setattr(export, "post", lambda *_: page)
    monkeypatch.setattr(export.time, "sleep", lambda _: None)

    export.main()

    snapshot = json.loads(capsys.readouterr().out)
    assert len(snapshot["rows"]) == 9
    assert snapshot["notices"] is None


def test_only_a_line_switching_may_have_no_end() -> None:
    page = (FIXTURES / "voe_outages_lutsk.html").read_text()
    endless = page.replace("2026-11-26 16:00", "")
    assert endless != page
    endless_kinds = Counter(row[4] for row in export.outage_rows(endless))
    switching = endless.replace("Аварійне вимкнення", "Оперативне перемиканя")

    rows = [row for row in export.outage_rows(switching) if row[4] == "switching"]

    assert endless_kinds["emergency"] < 3
    assert len(rows) == 3
    assert any(row[5] == row[6] == "2026-11-26 10:10" for row in rows)


@pytest.fixture
def quiet_site(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(export, "read_notices", lambda: [])
    page = (FIXTURES / "voe_outages_lutsk.html").read_text()
    monkeypatch.setattr(export, "post", lambda *_: page)
    monkeypatch.setattr(export.time, "sleep", lambda _: None)


@pytest.mark.usefixtures("quiet_site")
def test_every_run_adds_its_snapshot_to_the_file_of_the_day(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("VOLYN_HISTORY", str(tmp_path))
    monkeypatch.setattr(
        export.time, "strftime", lambda form: form.replace("%Y-%m-%d", "2026-12-28")
    )

    export.main()
    sent = json.loads(capsys.readouterr().out)
    export.main()

    with gzip.open(tmp_path / "2026-12-28.jsonl.gz", "rt", encoding="utf-8") as lines:
        first, second = map(json.loads, lines)
    assert first.pop("at").startswith("2026-12-28 ")
    assert first == sent
    assert second["rows"] == sent["rows"]


@pytest.mark.usefixtures("quiet_site")
def test_an_unplugged_disk_does_not_stop_the_outages(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("VOLYN_HISTORY", str(tmp_path / "unplugged"))

    export.main()

    output = capsys.readouterr()
    assert len(json.loads(output.out)["rows"]) == 9
    assert "history not written" in output.err


@pytest.mark.usefixtures("quiet_site")
def test_a_disk_that_hangs_does_not_stop_the_outages(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("VOLYN_HISTORY", str(tmp_path))
    monkeypatch.setattr(export, "HISTORY_TIMEOUT", 0.05, raising=False)
    monkeypatch.setattr(export.gzip, "open", lambda *_, **__: threading.Event().wait(3))

    export.main()

    output = capsys.readouterr()
    assert len(json.loads(output.out)["rows"]) == 9
    assert "history not written: no answer from the disk" in output.err
