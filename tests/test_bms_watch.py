"""Tests for the show-time window and the 2-seat check.

Run from the repo folder:  python -m unittest discover -s tests -v
Only standard-library Python is needed. Nothing here touches the network, the alarm or Telegram.
"""
import datetime
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bms_watch as bw  # noqa: E402

DATE = (datetime.datetime.now(bw.IST) + datetime.timedelta(days=1)).strftime("%Y%m%d")
CINEMA = {"city": "hyderabad", "slug": "allu-cinemas-kokapet", "code": "ALUC"}


def show(session, time, code, status, categories=None):
    """One ShowTimes entry, shaped like BookMyShow's page data (fields checked on a live page)."""
    return {"SessionId": session, "ShowTime": time, "ShowTimeCode": code, "ScreenName": "SCREEN 2",
            "MinPrice": "295.00", "MaxPrice": "350.00", "AvailStatus": status,
            "Categories": [{"PriceDesc": f"CLASS{i}", "AvailStatus": st}
                           for i, st in enumerate(categories if categories is not None else [status])]}


def page(shows, served=DATE, title="Ramayana", language="Telugu", dimension="DOLBY CINEMA 3D"):
    """A minimal window.__INITIAL_STATE__ with one movie at one cinema."""
    return {"venueShowtimesFunctionalApi": {"queries": {f"getShowtimesByVenue-ALUC-{served}": {"data": {
        "ShowDatesArray": [{"DateCode": DATE, "isDisabled": False}],
        "showDetailsTransformed": {
            "Date": served,
            "Venues": {"VenueName": "ALLU Cinemas: Kokapet"},
            "Event": [{"EventTitle": title, "ChildEvents": [
                {"EventLanguage": language, "EventDimension": dimension, "ShowTimes": shows}]}],
        }}}}}}


class ConfigTestCase(unittest.TestCase):
    def setUp(self):
        self._saved = dict(bw.CFG)
        bw.CFG.clear()
        bw.CFG.update(bw.DEFAULTS)
        bw.CFG.update({"MOVIE": "Ramayana", "LANGUAGE": "Telugu", "FORMAT": "DOLBY CINEMA 3D"})

    def tearDown(self):
        bw.CFG.clear()
        bw.CFG.update(self._saved)

    def set_window(self, start, end):
        bw.CFG["SHOW_TIME_FROM"], bw.CFG["SHOW_TIME_TO"] = start, end


class ClockTests(unittest.TestCase):
    def test_accepts_24h_and_ampm(self):
        cases = {"14:00": 840, "2:00 PM": 840, "2 PM": 840, "2pm": 840, "02:00PM": 840, "2:00 p.m.": 840,
                 "00:00": 0, "12:00 AM": 0, "12:30 PM": 750, "12:00 PM": 720, "23:59": 1439,
                 "11:59 PM": 1439, "7:00 PM": 1140, " 19:00 ": 1140}
        for text, mins in cases.items():
            self.assertEqual(bw.clock_minutes(text), mins, text)

    def test_rejects_unclear_or_impossible_times(self):
        for text in ("", "2", "14", "24:00", "14:60", "13:00 PM", "0:30 AM", "2.30 PM", "noon", "14:00:00"):
            self.assertIsNone(bw.clock_minutes(text), text)


class TimeWindowTests(ConfigTestCase):
    def test_empty_means_no_limit(self):
        self.assertIsNone(bw.time_window())
        self.assertTrue(bw.in_window(3 * 60, None))

    def test_window_from_example_2pm_to_7pm(self):
        self.set_window("2:00 PM", "7:00 PM")
        window = bw.time_window()
        self.assertEqual(window, (840, 1140))
        self.assertTrue(bw.in_window(840, window))      # 2:00 PM, start included
        self.assertTrue(bw.in_window(1140, window))     # 7:00 PM, end included
        self.assertFalse(bw.in_window(839, window))     # 1:59 PM
        self.assertFalse(bw.in_window(1141, window))    # 7:01 PM
        self.assertFalse(bw.in_window(30, window))      # 12:30 AM

    def test_only_one_bound(self):
        self.set_window("6:00 PM", "")
        self.assertEqual(bw.time_window(), (1080, 1439))
        self.set_window("", "11:00")
        self.assertEqual(bw.time_window(), (0, 660))

    def test_window_past_midnight(self):
        self.set_window("22:00", "1:00 AM")
        window = bw.time_window()
        self.assertTrue(bw.in_window(23 * 60, window))
        self.assertTrue(bw.in_window(30, window))
        self.assertFalse(bw.in_window(12 * 60, window))

    def test_bad_value_is_a_clear_config_error(self):
        for start, end in (("2", "7:00 PM"), ("2:00 PM", "19"), ("25:00", "")):
            self.set_window(start, end)
            with self.assertRaises(bw.ConfigError):
                bw.time_window()

    def test_validate_rejects_bad_window(self):
        bw.CFG.update({"CINEMA_URL": "https://in.bookmyshow.com/cinemas/hyderabad/x/buytickets/ALUC/20261112",
                       "DATES": "2026-11-12"})
        self.set_window("abc", "")
        with self.assertRaises(bw.ConfigError):
            bw.validate()


class SeatStatusTests(unittest.TestCase):
    def test_best_category_wins(self):
        # Live example: PLATINUM sold out, GOLD available -> bookable.
        self.assertEqual(bw.seat_status({"status": "3", "category_statuses": ["0", "3"]}), "3")
        self.assertEqual(bw.seat_status({"status": "1", "category_statuses": ["0", "0", "1"]}), "1")

    def test_falls_back_to_show_status(self):
        self.assertEqual(bw.seat_status({"status": "2", "category_statuses": []}), "2")
        self.assertEqual(bw.seat_status({"status": 3, "category_statuses": None}), "3")  # number, not text

    def test_unknown_values_are_ignored(self):
        self.assertIsNone(bw.seat_status({"status": None, "category_statuses": []}))
        self.assertIsNone(bw.seat_status({"status": "9", "category_statuses": ["X", None]}))
        self.assertEqual(bw.seat_status({"status": "0", "category_statuses": ["X", "2"]}), "2")

    def test_show_minutes_prefers_time_code(self):
        self.assertEqual(bw.show_minutes({"time_code": "1630", "time": "04:30 PM"}), 990)
        self.assertEqual(bw.show_minutes({"time_code": None, "time": "04:30 PM"}), 990)
        self.assertEqual(bw.show_minutes({"time_code": "2430", "time": "12:30 AM"}), 30)
        self.assertIsNone(bw.show_minutes({"time_code": "", "time": "soon"}))


class CheckTests(ConfigTestCase):
    def run_check(self, shows, **kw):
        with mock.patch.object(bw, "fetch_state", return_value=page(shows, **kw)):
            return bw.check(CINEMA, DATE)

    def test_only_shows_with_two_plus_seats_alert(self):
        r = self.run_check([
            show("1", "01:00 PM", "1300", "0"),                     # sold out
            show("2", "04:00 PM", "1600", "1"),                     # almost full: maybe 1 seat
            show("3", "07:30 PM", "1930", "2"),                     # filling fast
            show("4", "10:45 PM", "2245", "3", ["0", "3"]),         # one class sold out, one available
            show("5", "11:20 PM", "2320", "1", ["0", "0", "1"]),    # every class sold out/almost full
        ])
        self.assertEqual([s["id"] for s in r["shows"]], ["3", "4"])
        self.assertEqual([s["seats"] for s in r["shows"]], ["Filling Fast", "Available"])
        self.assertEqual({s["id"]: s["skip_reason"] for s in r["skipped"]}, {
            "1": "Sold Out, fewer than 2 seats for sure",
            "2": "Almost Full, fewer than 2 seats for sure",
            "5": "Almost Full, fewer than 2 seats for sure"})

    def test_time_window_filters_by_show_start(self):
        self.set_window("2:00 PM", "7:00 PM")
        r = self.run_check([
            show("1", "01:59 PM", "1359", "3"),
            show("2", "02:00 PM", "1400", "3"),
            show("3", "07:00 PM", "1900", "2"),
            show("4", "07:30 PM", "1930", "3"),
            show("5", "04:00 PM", "1600", "0"),
        ])
        self.assertEqual([s["id"] for s in r["shows"]], ["2", "3"])
        reasons = {s["id"]: s["skip_reason"] for s in r["skipped"]}
        self.assertEqual(reasons["1"], "outside time window")
        self.assertEqual(reasons["4"], "outside time window")
        self.assertEqual(reasons["5"], "Sold Out, fewer than 2 seats for sure")

    def test_unexpected_data_never_alerts(self):
        self.set_window("2:00 PM", "7:00 PM")
        weird = show("1", "04:00 PM", "1600", None, [])
        no_time = show("2", None, None, "3")
        r = self.run_check([weird, no_time])
        self.assertEqual(r["shows"], [])
        self.assertEqual({s["id"]: s["skip_reason"] for s in r["skipped"]},
                         {"1": "seat status unknown", "2": "show time unreadable"})

    def test_missing_time_is_fine_without_a_window(self):
        r = self.run_check([show("2", None, None, "3")])
        self.assertEqual([s["id"] for s in r["shows"]], ["2"])

    def test_date_not_open_yet_gives_nothing(self):
        r = self.run_check([show("1", "04:00 PM", "1600", "3")], served="20200101")
        self.assertEqual((r["shows"], r["skipped"]), ([], []))

    def test_other_movie_or_format_unaffected(self):
        r = self.run_check([show("1", "04:00 PM", "1600", "3")], dimension="2D")
        self.assertEqual((r["shows"], r["skipped"]), ([], []))
        self.assertEqual(r["other_formats"], ["Telugu 2D"])


class _Stop(Exception):
    pass


class WatchTests(ConfigTestCase):
    """Runs one round of the real watch loop with the network, alarm and Telegram replaced."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        bw.CFG.update({"STATE_FILE": os.path.join(self.tmp.name, "state.json"), "HEARTBEAT_HOUR": "",
                       "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c"})

    def tearDown(self):
        self.tmp.cleanup()
        super().tearDown()

    def run_round(self, shows):
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 2:  # 1st: gap between pages; 2nd: wait before the next round
                raise _Stop

        with mock.patch.object(bw, "fetch_state", return_value=page(shows)), \
                mock.patch.object(bw, "telegram") as tg, mock.patch.object(bw, "alarm") as alarm, \
                mock.patch.object(bw, "_run"), mock.patch.object(bw, "log"), \
                mock.patch.object(bw.time, "sleep", side_effect=fake_sleep):
            with self.assertRaises(_Stop):
                bw.watch([CINEMA], [DATE])
        return tg, alarm

    def test_sold_out_or_almost_full_sends_nothing(self):
        tg, alarm = self.run_round([show("1", "04:00 PM", "1600", "0"), show("2", "05:00 PM", "1700", "1")])
        alarm.assert_not_called()
        tg.assert_not_called()  # not even the "date is open" message

    def test_bookable_show_in_window_alerts_once(self):
        self.set_window("2:00 PM", "7:00 PM")
        shows = [show("1", "04:00 PM", "1600", "3"), show("2", "08:00 PM", "2000", "3"),
                 show("3", "05:00 PM", "1700", "0")]
        tg, alarm = self.run_round(shows)
        alarm.assert_called_once()
        self.assertIn("04:00 PM", alarm.call_args[0][0])
        tg.assert_called_once()
        message = tg.call_args[0][0]
        self.assertIn("04:00 PM", message)
        self.assertIn("[Available]", message)
        self.assertNotIn("08:00 PM", message)
        self.assertNotIn("05:00 PM", message)
        tg, alarm = self.run_round(shows)  # same shows again: no repeat alert
        alarm.assert_not_called()
        tg.assert_not_called()

    def test_bookable_show_outside_window_sends_nothing(self):
        self.set_window("2:00 PM", "7:00 PM")
        tg, alarm = self.run_round([show("1", "09:00 PM", "2100", "3")])
        alarm.assert_not_called()
        tg.assert_not_called()

    def test_sold_out_show_alerts_when_seats_come_back(self):
        tg, alarm = self.run_round([show("1", "04:00 PM", "1600", "0")])
        alarm.assert_not_called()
        tg, alarm = self.run_round([show("1", "04:00 PM", "1600", "2")])
        alarm.assert_called_once()
        tg.assert_called_once()

    def test_unreadable_status_warns_once_without_alarm(self):
        tg, alarm = self.run_round([show("1", "04:00 PM", "1600", None, [])])
        alarm.assert_not_called()
        tg.assert_called_once()
        self.assertIn("could not be checked", tg.call_args[0][0])
        tg, alarm = self.run_round([show("1", "04:00 PM", "1600", None, [])])
        tg.assert_not_called()

    def test_date_open_message_still_sent_when_movie_not_listed(self):
        tg, alarm = self.run_round([])
        alarm.assert_not_called()
        tg.assert_called_once()
        self.assertIn("booking is open", tg.call_args[0][0])


class ExampleConfigTests(ConfigTestCase):
    def test_example_config_loads_and_validates(self):
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with mock.patch("builtins.print") as printed:
            bw.load_config(os.path.join(root, "config.example.env"))
        self.assertFalse([c for c in printed.call_args_list if "unknown setting" in str(c)])
        self.assertIn("SHOW_TIME_FROM", bw.CFG)
        bw.validate()

    def test_window_values_with_trailing_comment(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as f:
            f.write("SHOW_TIME_FROM=2:00 PM   # afternoon\nSHOW_TIME_TO=7:00 PM\n")
        try:
            bw.load_config(f.name)
        finally:
            os.unlink(f.name)
        self.assertEqual(bw.time_window(), (840, 1140))


if __name__ == "__main__":
    unittest.main()
