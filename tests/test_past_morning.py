import io
import sys
from datetime import date
from runpy import run_path

import pytest

from pyracast.method_forecasts import past_morning
from pyracast.method_forecasts.past_morning import report


def test_a_retry_does_not_hide_a_missing_day_or_turn_a_difference_into_a_hit() -> None:
    rows = list(
        report(
            date(2026, 12, 24),
            [
                "log past_issue morning=2026-12-24 plant=1 day=25 comparison=miss state=inputs",
                "log past_issue morning=2026-12-24 plant=1 day=25 comparison=equal",
                "log past_issue morning=2026-12-24 plant=1 day=24 comparison=equal",
                "log past_issue morning=2026-12-24 plant=2 day=24 comparison=equal",
                "log past_changed morning=2026-12-24 plant=2 day=24",
                "log past_issue morning=2026-12-24 plant=3 day=25 comparison=day.mw.0",
                "log past_issue morning=2026-12-24 plant=4 day=25 comparison=equal call=refresh",
                "log past_issue morning=2026-12-23 plant=5 day=25 comparison=equal",
            ],
        )
    )
    assert rows[0] == (
        "morning=2026-12-24 plants=3 ready_plants=1 all_three=0 ready_days=1 "
        "equal=2 different=1 miss=1"
    )
    assert rows[1].endswith("state=inputs")
    assert rows[-1].endswith("day.mw.0")


def test_the_log_is_read_from_the_standard_input(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    line = "log past_issue morning=2026-12-24 plant=1 day=25 comparison=equal\n"
    monkeypatch.setattr(sys, "argv", ["past_morning", "2026-12-24"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(line))
    run_path(past_morning.__file__, run_name="__main__")
    assert capsys.readouterr().out.startswith("morning=2026-12-24 plants=1 ready_plants=1 ")
