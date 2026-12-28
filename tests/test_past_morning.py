import io
import sys
from datetime import date
from runpy import run_path

import pytest

from pyracast.method_forecasts import past_morning
from pyracast.method_forecasts.past_morning import report


def test_morning_report_counts_kept_and_full_issues_seconds_reasons_and_differences() -> None:
    rows = list(
        report(
            date(2026, 12, 24),
            [
                "log past_issue morning=2026-12-24 plant=1 day=25 call=morning state=kept seconds=0.4000",
                "log past_issue morning=2026-12-24 plant=1 day=26 call=morning state=kept seconds=0.6000",
                "log past_issue morning=2026-12-24 plant=2 day=25 call=morning state=inputs seconds=12.5000",
                "log past_issue morning=2026-12-24 plant=3 day=25 call=morning state=missing seconds=10.2500",
                "log past_issue morning=2026-12-24 plant=4 day=25 call=morning state=inputs seconds=11.0000",
                "log past_issue morning=2026-12-24 plant=5 day=25 call=refresh state=kept seconds=0.5000",
                "log past_issue morning=2026-12-23 plant=6 day=25 call=morning state=kept seconds=0.5000",
                "log past_judge morning=2026-12-24 plant=1 day=25 comparison=equal apply_s=0.3 full_s=9.0",
                "log past_difference plant=3 day=2026-12-25 field=day.mw.0",
                "log past_judge morning=2026-12-24 plant=3 day=2026-12-25 comparison=day.mw.0 apply_s=0.4 full_s=9.1",
                "log past_judge morning=2026-12-24 plant=4 day=2026-12-25 comparison=day.hours.1 apply_s=0.4 full_s=9.2",
            ],
        )
    )
    assert rows == [
        "morning=2026-12-24 kept=2 full=3 kept_s=1.00 full_s=33.75 differences=2 reasons=inputs:2,missing:1",
        "difference plant=3 day=2026-12-25 field=day.mw.0",
        "judge morning=2026-12-24 plant=4 day=2026-12-25 comparison=day.hours.1 apply_s=0.4 full_s=9.2",
    ]


def test_the_log_is_read_from_the_standard_input(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    line = (
        "log past_issue morning=2026-12-24 plant=1 day=25 call=morning state=kept seconds=0.5000\n"
    )
    monkeypatch.setattr(sys, "argv", ["past_morning", "2026-12-24"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(line))
    run_path(past_morning.__file__, run_name="__main__")
    assert capsys.readouterr().out == (
        "morning=2026-12-24 kept=1 full=0 kept_s=0.50 full_s=0.00 differences=0\n"
    )
