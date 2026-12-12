# pyright: basic
"""/spin attendees: race-column resolution in the points sheet, attendee
marks, name-column detection, and generic_spin_attendees wheel assembly."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

import modules.wheelCog as wheelModule
from modules.sheets_client import SheetsError
from modules.wheelCog import (
    WheelCog,
    WheelUserError,
    _attendance_columns,
    _attendee_name_column,
    _race_attendees,
    _resolve_attendee_column,
)


class FakeWheel:
    instances = []

    def __init__(self, opt_set):
        self.opt_set = opt_set
        FakeWheel.instances.append(self)

    def return_gif(self, driver):
        return f"gif:{self.opt_set[0].option}"


HEADERS = ["Name", "iRacing ID", "S16R1", "S16R10", "S15R3", "Points"]


class AttendanceColumnTests(unittest.TestCase):
    def test_parses_and_sorts_numerically(self):
        self.assertEqual(
            _attendance_columns(HEADERS),
            [(15, 3, "S15R3"), (16, 1, "S16R1"), (16, 10, "S16R10")],
        )

    def test_ignores_non_race_headers_and_tolerates_case_and_spaces(self):
        self.assertEqual(
            _attendance_columns(["s17r2 ", "Points", "S16R", ""]),
            [(17, 2, "s17r2 ")],
        )


class ResolveColumnTests(unittest.TestCase):
    # Marks: S15R3 and S16R1 marked, S16R10 is a pre-created future column.
    ROWS = [
        ["Alice", "10", "0", "", "x"],
        ["Bob", "11", "", "", ""],
    ]

    def test_default_skips_pre_created_future_column(self):
        self.assertEqual(_resolve_attendee_column(HEADERS, self.ROWS), "S16R1")

    def test_default_skips_season_with_no_marks_yet(self):
        # S16 columns exist but nothing marked: the newest real race is S15R3.
        rows = [["Alice", "10", "", "", "x"]]
        self.assertEqual(_resolve_attendee_column(HEADERS, rows), "S15R3")

    def test_season_only_skips_future_round_columns(self):
        self.assertEqual(
            _resolve_attendee_column(HEADERS, self.ROWS, season=16), "S16R1"
        )

    def test_season_and_round_pick_exact_column_even_unmarked(self):
        self.assertEqual(
            _resolve_attendee_column(HEADERS, self.ROWS, season=16, round_number=10),
            "S16R10",
        )

    def test_nothing_marked_anywhere_is_user_error(self):
        with self.assertRaises(WheelUserError) as caught:
            _resolve_attendee_column(HEADERS, [["Alice", "10", "", "", ""]])
        self.assertIn("mark_attendance", str(caught.exception))

    def test_round_without_season_rejected(self):
        with self.assertRaises(WheelUserError) as caught:
            _resolve_attendee_column(HEADERS, self.ROWS, round_number=2)
        self.assertIn("season", str(caught.exception))

    def test_unknown_season_lists_available(self):
        with self.assertRaises(WheelUserError) as caught:
            _resolve_attendee_column(HEADERS, self.ROWS, season=99)
        self.assertIn("15, 16", str(caught.exception))

    def test_unknown_round_lists_season_rounds(self):
        with self.assertRaises(WheelUserError) as caught:
            _resolve_attendee_column(HEADERS, self.ROWS, season=16, round_number=9)
        self.assertIn("1, 10", str(caught.exception))

    def test_no_race_columns_reports_headers(self):
        with self.assertRaises(WheelUserError) as caught:
            _resolve_attendee_column(["Name", "Points"], [])
        self.assertIn("Name, Points", str(caught.exception))


class NameColumnTests(unittest.TestCase):
    def test_exact_name_header(self):
        self.assertEqual(_attendee_name_column(HEADERS), 0)

    def test_iracing_name_header(self):
        self.assertEqual(_attendee_name_column(["iRacing ID", "iRacing Name"]), 1)

    def test_substring_driver_header(self):
        self.assertEqual(_attendee_name_column(["iRacing ID", "Primary Driver"]), 1)

    def test_id_like_headers_never_match(self):
        with self.assertRaises(WheelUserError):
            _attendee_name_column(["Driver ID", "iRacing ID", "S16R1"])


class RaceAttendeesTests(unittest.TestCase):
    def test_only_marked_rows_and_0_counts_as_attended(self):
        rows = [
            ["Alice", "10", 0, "", "", ""],
            ["Bob", "11", "", "", "", ""],
            ["Cara", "12", None, "", "", ""],
            ["Dan", "13", "  ", "", "", ""],
            ["Eve", "14", "P", "", "", ""],
        ]
        self.assertEqual(_race_attendees(HEADERS, rows, "S16R1"), ["Alice", "Eve"])

    def test_short_and_nameless_rows_skipped(self):
        rows = [["Zoe"], ["", "11", "x"], ["Yan", "12", "x"]]
        self.assertEqual(
            _race_attendees(["Name", "iRacing ID", "S16R1"], rows, "S16R1"),
            ["Yan"],
        )


def make_cog(headers, rows):
    sheets = mock.Mock()
    sheets.read_grid.return_value = (headers, rows)
    return SimpleNamespace(
        sheets=sheets,
        config=SimpleNamespace(points_sheet_name="Points"),
        get_message=lambda: "SPIN!",
    )


def run(cog, season=None, round_number=None, role=None):
    return asyncio.run(
        WheelCog.generic_spin_attendees(
            cog, None, season=season, round_number=round_number, role=role
        )
    )


class GenericSpinAttendeesTests(unittest.TestCase):
    ROWS = [
        ["Alice", "10", 0, "", ""],
        ["Bob", "11", "", "", ""],
        ["Cara", "12", "", 0, ""],
    ]

    def test_spins_marked_drivers_of_most_recent_race(self):
        cog = make_cog(["Name", "iRacing ID", "S16R1", "S16R2", "Points"], self.ROWS)
        FakeWheel.instances = []
        role = object()
        with (
            mock.patch.dict("os.environ", {"ATTENDANCE_SHEET_ID": "sid"}),
            mock.patch.object(wheelModule.WheelSpinner, "WheelSpinner", FakeWheel),
        ):
            message, gif, filename, got_role = run(cog, role=role)
        self.assertEqual([o.option for o in FakeWheel.instances[0].opt_set], ["Cara"])
        self.assertEqual(gif, "gif:Cara")
        self.assertEqual(filename, "wheel.gif")
        self.assertIn("S16R2", message)
        self.assertIn("SPIN!", message)
        self.assertIs(got_role, role)
        cog.sheets.read_grid.assert_called_once_with("sid", "Points")

    def test_explicit_season_and_round_reads_that_column(self):
        cog = make_cog(["Name", "iRacing ID", "S16R1", "S16R2", "Points"], self.ROWS)
        FakeWheel.instances = []
        with (
            mock.patch.dict("os.environ", {"ATTENDANCE_SHEET_ID": "sid"}),
            mock.patch.object(wheelModule.WheelSpinner, "WheelSpinner", FakeWheel),
        ):
            message, gif, _, _ = run(cog, season=16, round_number=1)
        self.assertEqual([o.option for o in FakeWheel.instances[0].opt_set], ["Alice"])
        self.assertIn("S16R1", message)

    def test_missing_sheet_id_is_user_error(self):
        cog = make_cog(HEADERS, self.ROWS)
        with mock.patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(WheelUserError) as caught:
                run(cog)
        self.assertIn("ATTENDANCE_SHEET_ID", str(caught.exception))

    def test_sheet_read_failure_reported_with_sheet_message(self):
        cog = make_cog(HEADERS, self.ROWS)
        cog.sheets.read_grid.side_effect = SheetsError("Sheet 'Points' not found")
        with mock.patch.dict("os.environ", {"ATTENDANCE_SHEET_ID": "sid"}):
            with self.assertRaises(WheelUserError) as caught:
                run(cog)
        self.assertIn("Sheet 'Points' not found", str(caught.exception))

    def test_no_marks_names_the_column(self):
        cog = make_cog(["Name", "iRacing ID", "S16R1"], [["Alice", "10", ""]])
        with mock.patch.dict("os.environ", {"ATTENDANCE_SHEET_ID": "sid"}):
            with self.assertRaises(WheelUserError) as caught:
                run(cog, season=16, round_number=1)
        self.assertIn("S16R1", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
