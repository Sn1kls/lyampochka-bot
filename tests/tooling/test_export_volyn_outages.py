import importlib.util
import json
import sys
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


NOTICE = (
    "28.12.2026 будуть застосовуватись заходи обмеження споживання лише у Камінь-Каширському та "
    "Ковельському районах Волинської області (для інших районів області без обмежень)."
)


def test_the_notice_about_districts_is_found_on_the_schedule_page() -> None:
    page = (FIXTURES / "voe_schedule_page_districts.html").read_text()

    assert export.district_notices(page) == [NOTICE]


def test_a_dated_notice_without_districts_is_sent_too() -> None:
    page = (FIXTURES / "voe_schedule_page_districts.html").read_text()
    whole = "28.12.2026 з 16:00 обмеження діють по всій області"

    assert export.district_notices(page.replace("<hr>", f"<p>{whole}</p>", 1)) == [NOTICE, whole]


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
