from __future__ import annotations

import json
import re
import unittest
from datetime import date
from pathlib import Path
from typing import ClassVar

from extensions.twoa_programme.sefk_testlet_burndown import (
    WorkingCalendar,
    _run_rate_metrics,
    build_sefk_testlet_burndown_html,
    build_sefk_testlet_burndown_payload,
    parse_working_calendar,
)

CALENDAR_CONFIG = {
    "workdays": [0, 1, 2, 3, 4],
    "nonWorkingRanges": [
        {"start": "2026-12-24", "end": "2027-01-08", "label": "Christmas and New Year break"}
    ],
}


def _calendar() -> WorkingCalendar:
    parsed = parse_working_calendar(CALENDAR_CONFIG)
    assert parsed is not None
    return WorkingCalendar(
        parsed["workdays"],
        [(date.fromisoformat(r["start"]), date.fromisoformat(r["end"]), r["label"]) for r in parsed["nonWorkingRanges"]],
    )


class WorkingCalendarTests(unittest.TestCase):
    def test_the_plans_end_to_end_window_has_33_working_days_in_two_blocks(self) -> None:
        calendar = _calendar()
        before_break = calendar.count(date(2026, 11, 29), date(2026, 12, 23))
        after_break = calendar.count(date(2027, 1, 8), date(2027, 1, 29))
        self.assertEqual((before_break, after_break), (18, 15))
        self.assertEqual(calendar.count(date(2026, 11, 29), date(2027, 1, 29)), 33)

    def test_break_weekends_and_christmas_are_not_working_days(self) -> None:
        calendar = _calendar()
        for day in (date(2026, 12, 24), date(2026, 12, 25), date(2027, 1, 1), date(2027, 1, 8), date(2026, 12, 5)):
            self.assertFalse(calendar.is_working(day), day)
        for day in (date(2026, 12, 23), date(2027, 1, 11), date(2027, 1, 25)):
            self.assertTrue(calendar.is_working(day), day)

    def test_add_skips_the_break(self) -> None:
        calendar = _calendar()
        self.assertEqual(calendar.add(date(2026, 12, 23), 1), date(2027, 1, 11))
        self.assertEqual(calendar.add(date(2026, 12, 22), 1), date(2026, 12, 23))
        self.assertEqual(calendar.add(date(2026, 12, 23), 0), date(2026, 12, 23))

    def test_no_calendar_counts_every_day(self) -> None:
        self.assertEqual(WorkingCalendar().count(date(2026, 11, 29), date(2027, 1, 29)), 61)

    def test_the_shipped_calendar_config_is_valid_and_matches_the_plan(self) -> None:
        path = Path(__file__).resolve().parents[1] / "config" / "sefk-working-calendar.json"
        parsed = parse_working_calendar(json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual(parsed, parse_working_calendar(CALENDAR_CONFIG))

    def test_bad_config_is_rejected(self) -> None:
        for bad in (
            {"workdays": []},
            {"workdays": [7]},
            {"nonWorkingRanges": [{"start": "2027-01-08", "end": "2026-12-24", "label": "backwards"}]},
            {"nonWorkingRanges": [{"start": "2026-12-24", "end": "2027-01-08"}]},
            {"nonWorkingRanges": [{"start": "nope", "end": "2027-01-08", "label": "x"}]},
        ):
            with self.assertRaises(ValueError, msg=bad):
                parse_working_calendar(bad)
        self.assertIsNone(parse_working_calendar(None))


class WorkingDayRateTests(unittest.TestCase):
    PAYLOAD: ClassVar[dict] = {
        "asOf": "2026-11-29",
        "idealStartDate": "2026-11-30",
        "idealEndDate": "2027-01-29",
        "remainingTestlets": 576,
        "daily": [],
    }

    def test_required_rate_uses_working_days_not_calendar_days(self) -> None:
        _run, _successful, calendar_days_rate = _run_rate_metrics(self.PAYLOAD)
        _run, _successful, working_days_rate = _run_rate_metrics(
            dict(self.PAYLOAD, workingCalendar=parse_working_calendar(CALENDAR_CONFIG))
        )
        self.assertAlmostEqual(calendar_days_rate or 0, 576 / 61)
        self.assertAlmostEqual(working_days_rate or 0, 576 / 33)

    def test_pace_divides_by_working_days_elapsed(self) -> None:
        daily = [
            {"date": "2026-12-04", "executed": 10, "passed": 8, "failed": 2},
            {"date": "2026-12-07", "executed": 0, "passed": 0, "failed": 0},
        ]
        payload = dict(
            self.PAYLOAD,
            asOf="2026-12-07",
            daily=daily,
            workingCalendar=parse_working_calendar(CALENDAR_CONFIG),
        )
        run_rate, successful_rate, _required = _run_rate_metrics(payload)
        # 30 Nov to 7 Dec holds 6 working days (the weekend is skipped), not 8 calendar days.
        self.assertAlmostEqual(run_rate, 10 / 6)
        self.assertAlmostEqual(successful_rate, 8 / 6)

    def test_forecast_counts_working_days_and_skips_the_break(self) -> None:
        issues = [
            {
                "key": "SEFK-1",
                "fields": {
                    "created": "2026-12-01",
                    "resolution": {"id": "10000", "name": "Done"},
                    "resolutiondate": "2026-12-22",
                    "status": {"name": "Passed"},
                },
            },
            {"key": "SEFK-2", "fields": {"created": "2026-12-01", "resolution": None, "status": {"name": "To Do"}}},
        ]
        histories = {
            "SEFK-1": [
                {
                    "created": "2026-12-22",
                    "items": [
                        {"field": "resolution", "from": None, "to": "10000"},
                        {"field": "status", "fromString": "In Testing", "toString": "Passed"},
                    ],
                }
            ]
        }
        window = {"ideal_start": "2026-11-30", "ideal_end": "2027-01-29", "as_of": "2026-12-23"}
        with_calendar = build_sefk_testlet_burndown_payload(
            issues, histories, working_calendar=CALENDAR_CONFIG, **window
        )
        without_calendar = build_sefk_testlet_burndown_payload(issues, histories, **window)

        # With the calendar: 1 pass in 18 working days, so the one left needs 18 more working
        # days. 11 Jan is the first back, and the 18th is 3 Feb.
        self.assertEqual(with_calendar["forecastDate"], "2027-02-03")
        # Without it: 1 pass in 24 calendar days, so 24 more calendar days (16 Jan).
        self.assertEqual(without_calendar["forecastDate"], "2027-01-16")
        self.assertEqual(with_calendar["workingCalendar"], parse_working_calendar(CALENDAR_CONFIG))

    def test_reports_without_a_calendar_are_unchanged(self) -> None:
        payload = build_sefk_testlet_burndown_payload(
            [{"fields": {"created": "2026-11-20", "resolution": None}}],
            {},
            ideal_start="2026-11-30",
            ideal_end="2027-01-29",
            as_of="2026-11-29",
        )
        self.assertIsNone(payload["workingCalendar"])
        document = build_sefk_testlet_burndown_html(payload, generated_on="x", test_type="End to End")
        self.assertIn("Execution attempts/day</span>", document)
        self.assertNotIn("break-band\" ", document.split("</style>")[-1])
        self.assertNotIn("working days only", document)


class WorkingDayChartTests(unittest.TestCase):
    def _document(self) -> str:
        payload = build_sefk_testlet_burndown_payload(
            [{"fields": {"created": "2026-11-20", "resolution": None, "status": {"name": "To Do"}}}] * 576,
            {},
            ideal_start="2026-11-30",
            ideal_end="2027-01-29",
            as_of="2026-11-29",
            working_calendar=CALENDAR_CONFIG,
        )
        return build_sefk_testlet_burndown_html(
            payload, generated_on="29 Nov 2026", test_type="End to End", bounds_issue_key="SEFK-1231"
        )

    def _ideal(self, document: str) -> dict[date, float]:
        points = re.search(r'<polyline points="([^"]+)" class="ideal"', document)
        assert points is not None
        # Recover values from the y coordinate (plot top 42, height 290, y_max 576).
        values = [float(p.split(",")[1]) for p in points.group(1).split()]
        return {date.fromordinal(date(2026, 11, 30).toordinal() + i): (332 - y) / 290 * 576 for i, y in enumerate(values)}

    def test_ideal_line_is_flat_over_the_break_and_weekends(self) -> None:
        ideal = self._ideal(self._document())
        self.assertAlmostEqual(ideal[date(2026, 11, 30)], 576, delta=0.5)
        self.assertAlmostEqual(ideal[date(2027, 1, 29)], 0, delta=0.5)
        # Flat from the last working day before the break until the day before work resumes.
        for day in range(24, 32):
            self.assertAlmostEqual(ideal[date(2026, 12, day)], ideal[date(2026, 12, 23)], delta=0.5)
        for day in range(1, 11):
            self.assertAlmostEqual(ideal[date(2027, 1, day)], ideal[date(2026, 12, 23)], delta=0.5)
        # Weekend is flat too, and work days drop by the same step.
        self.assertAlmostEqual(ideal[date(2026, 12, 5)], ideal[date(2026, 12, 4)], delta=0.5)
        step = ideal[date(2026, 12, 3)] - ideal[date(2026, 12, 4)]
        self.assertAlmostEqual(step, 576 / 32, delta=0.5)
        self.assertGreater(ideal[date(2026, 12, 4)] - ideal[date(2026, 12, 7)], step - 0.5)

    def test_break_is_shaded_and_explained(self) -> None:
        document = self._document()
        self.assertIn('class="break-band"', document)
        self.assertIn("Christmas and New Year break: 24 Dec 2026 to 08 Jan 2027 (not working days)", document)
        self.assertIn("Required completion rate (tests/working day)</span>", document)
        self.assertIn(">17.5</strong>", document)
        self.assertIn("Christmas and New Year break (24 Dec 2026 to 08 Jan 2027) is not counted.", document)


if __name__ == "__main__":
    unittest.main()
