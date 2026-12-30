"""Tests for the booking rules. They use no LLM, no voice and no Groq requests.

Run them with:  python -m unittest -v
"""
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app import bookings, db, tools
from app.bookings import Draft, NotPossible, Wish
from app.business import Business, get_business, load, to_minutes

MONDAY = date(2027, 1, 4)
NOW = datetime(2027, 1, 3, 9, 0)  # the tests pretend it is Sunday morning


class BookingTest(unittest.TestCase):
    business = "restaurant"

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for change in (
            patch.object(db, "DB_PATH", Path(folder.name) / "test.db"),
            patch.dict("os.environ", {"BUSINESS": self.business}),
            patch.object(Business, "now", lambda _self: NOW),
        ):
            change.start()
            self.addCleanup(change.stop)
        get_business.cache_clear()
        self.addCleanup(get_business.cache_clear)
        db.create_tables()

    def book(self, time: str, day: date = MONDAY, name: str = "John", **wish) -> int:
        wish = Wish(day, **{"service": "table", "party": 2} | wish)
        return bookings.save(Draft(wish, to_minutes(time), name))

    def active(self) -> list[dict]:
        rows = db.list_bookings(self.business)
        return [row for row in rows if row["status"] == "confirmed"]


class RestaurantTest(BookingTest):
    def free(self, party: int, day: date = MONDAY) -> list[str]:
        rows = bookings.day_overview(Wish(day, "table", party))
        return [row["time"] for row in rows if row["free"]]

    def test_bookings_end_before_closing_time(self) -> None:
        self.assertEqual(self.free(2), [
            "12:00", "12:30", "13:00", "13:30",
            "19:00", "19:30", "20:00", "20:30", "21:00", "21:30",
        ])

    def test_smallest_table_is_used_first(self) -> None:
        self.book("19:00", party=2)
        self.assertEqual(self.active()[0]["unit"], "Table 1")

    def test_big_group_gets_the_big_table_and_blocks_only_it(self) -> None:
        self.book("19:00", party=7)
        self.assertEqual(self.active()[0]["unit"], "Table 6")
        self.assertNotIn("19:00", self.free(7))
        self.assertIn("19:00", self.free(4))

    def test_a_table_is_free_again_the_moment_a_booking_ends(self) -> None:
        self.book("19:00", party=7)  # until 20:30
        self.assertEqual([time for time in self.free(7) if time >= "19:00"], ["20:30", "21:00", "21:30"])

    def test_taken_time_offers_the_nearest_ones(self) -> None:
        self.book("19:00", party=7)
        with self.assertRaises(NotPossible) as caught:
            self.book("19:00", party=7)
        self.assertEqual(caught.exception.details["offer_these"], ["8:30 PM", "9 PM", "9:30 PM"])

    def test_evening_offers_only_evening_times(self) -> None:
        found = bookings.find_free_times(Wish(MONDAY, "table", 2), part="evening")
        self.assertEqual(found["offer_these"], ["7 PM", "8:30 PM", "9:30 PM"])

    def test_full_day_offers_the_next_day(self) -> None:
        for start in ("12:00", "13:30", "19:00", "20:30"):
            self.book(start, party=7)
        found = bookings.find_free_times(Wish(MONDAY, "table", 7))
        self.assertFalse(found["day_has_room"])
        self.assertEqual(found["day"], "Tuesday 5 January")

    def test_impossible_wishes_are_refused(self) -> None:
        for change in ({"party": 9}, {"party": None}, {"day": date(2027, 1, 2)}, {"day": date(2027, 6, 1)}):
            with self.subTest(change), self.assertRaises(NotPossible):
                self.book("19:00", **change)
        with self.assertRaises(NotPossible):
            self.book("16:00")  # closed
        self.assertEqual(self.active(), [])

    def test_times_that_have_passed_are_not_free(self) -> None:
        with patch.object(Business, "now", lambda _self: datetime(2027, 1, 4, 19, 10)):
            self.assertEqual(self.free(2)[0], "20:00")  # 30 minutes' notice, so not 19:30

    def test_two_people_cannot_get_the_last_table(self) -> None:
        look = bookings.free_slots

        def slow_look(*args):
            slots = look(*args)
            time.sleep(0.1)  # gives the other customer time to get in between
            return slots

        results = []

        def customer(name: str) -> None:
            try:
                results.append(self.book("19:00", party=7, name=name))
            except NotPossible:
                results.append(None)

        with patch.object(bookings, "free_slots", slow_look):
            threads = [threading.Thread(target=customer, args=(name,)) for name in ("John", "Priya")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(len(self.active()), 1)
        self.assertEqual(results.count(None), 1)

    def test_change_keeps_the_number_and_can_overlap_its_old_time(self) -> None:
        number = self.book("19:00", party=7)
        draft = bookings.revise(bookings.saved_draft(number), start=to_minutes("19:30"))
        self.assertEqual(bookings.save(bookings.prepare(draft)), number)
        self.assertEqual([(row["id"], row["time"]) for row in self.active()], [(number, "19:30")])


class ClinicTest(BookingTest):
    business = "clinic"

    def free(self, service: str, unit: str | None = None, day: date = MONDAY) -> list[str]:
        rows = bookings.day_overview(Wish(day, service, unit=unit))
        return [row["time"] for row in rows if row["free"]]

    def test_each_doctor_has_their_own_hours(self) -> None:
        self.assertEqual(self.free("follow-up", "Doctor Rao")[-1], "12:45")
        self.assertEqual(self.free("follow-up", "Doctor Mehta")[-1], "19:45")
        self.assertEqual(self.free("follow-up", day=MONDAY - timedelta(days=1)), [])  # Sunday

    def test_two_doctors_can_see_people_at_the_same_time(self) -> None:
        for _ in range(2):
            self.book("11:00", service="follow-up", party=None)
        self.assertEqual({row["unit"] for row in self.active()}, {"Doctor Mehta", "Doctor Rao"})
        self.assertNotIn("11:00", self.free("follow-up"))

    def test_doctor_only_does_their_own_services(self) -> None:
        with self.assertRaises(NotPossible):
            self.book("11:00", service="first visit", party=None, unit="Doctor Rao")

    def test_restaurant_bookings_do_not_show_up(self) -> None:
        self.book("11:00", service="follow-up", party=None)
        self.assertEqual(db.list_bookings("restaurant"), [])


class DeskTest(BookingTest):
    """Nothing may be saved before the customer has heard it and answered."""

    def setUp(self) -> None:
        super().setUp()
        self.desk = tools.Desk()

    def use(self, tool: str, /, **arguments) -> dict:
        return tools._run_sync(self.desk, tool, json.dumps(arguments))

    def prepare(self, time: str = "19:00") -> dict:
        return self.use("prepare_booking", name="John", day="2027-01-04", time=time, party_size=2)

    def test_booking_is_read_back_and_then_saved(self) -> None:
        said = self.prepare()["say"]
        self.assertEqual(
            said, "That's a table for 2 people, for John, on Monday 4 January at 7 PM. Shall I book it?"
        )
        self.assertEqual(self.active(), [])
        self.desk.customer_heard(said)
        self.assertEqual(self.use("save_booking")["status"], "saved")
        self.assertEqual(len(self.active()), 1)

    def test_not_saved_if_the_customer_has_not_heard_it_all(self) -> None:
        said = self.prepare()["say"]
        self.desk.customer_heard(said[:40])
        self.assertIn("Shall I book it?", self.use("save_booking")["say"])
        self.assertEqual(self.active(), [])

    def test_a_correction_has_to_be_read_back_too(self) -> None:
        self.desk.customer_heard(self.prepare("19:00")["say"])
        self.prepare("20:00")
        self.use("save_booking")
        self.assertEqual(self.active(), [])

    def test_a_detail_can_be_corrected_before_saving(self) -> None:
        self.desk.customer_heard(self.prepare("19:00")["say"])
        self.desk.customer_heard(self.use("prepare_change", time="20:00")["say"])
        self.use("save_booking")
        self.assertEqual([(row["name"], row["time"]) for row in self.active()], [("John", "20:00")])

    def test_yes_after_a_refused_correction_saves_nothing(self) -> None:
        self.desk.customer_heard(self.prepare("19:00")["say"])
        self.assertFalse(self.use("prepare_change", time="16:00")["ok"])
        self.use("save_booking")
        self.assertEqual(self.active(), [])

    def test_a_second_yes_does_not_book_twice(self) -> None:
        self.desk.customer_heard(self.prepare()["say"])
        self.use("save_booking")
        self.assertFalse(self.use("save_booking")["ok"])
        self.assertEqual(len(self.active()), 1)

    def test_change_and_cancel_by_number(self) -> None:
        number = self.book("19:00")
        self.desk.customer_heard(self.use("prepare_change", booking_id=number, time="20:00")["say"])
        self.use("save_booking")
        self.assertEqual([(row["id"], row["time"]) for row in self.active()], [(number, "20:00")])
        self.assertTrue(self.use("cancel_booking", booking_id=number)["ok"])
        self.assertEqual(self.active(), [])

    def test_bad_requests_from_the_llm_do_not_crash(self) -> None:
        self.assertFalse(self.use("prepare_booking", name="John", day="tomorrow", time="7", party_size=2)["ok"])
        self.assertFalse(self.use("open_the_door")["ok"])


class OldDatabaseTest(unittest.TestCase):
    def test_bookings_from_before_are_kept(self) -> None:
        with tempfile.TemporaryDirectory() as folder, patch.object(db, "DB_PATH", Path(folder) / "old.db"):
            conn = sqlite3.connect(db.DB_PATH)
            conn.executescript("""
                CREATE TABLE bookings (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                    day TEXT NOT NULL, time TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'confirmed');
                CREATE UNIQUE INDEX one_booking_per_slot ON bookings (day, time) WHERE status = 'confirmed';
                INSERT INTO bookings (name, day, time) VALUES ('John', '2027-01-04', '19:00');
            """)
            conn.close()
            db.create_tables()
            db.create_tables()  # starting the server again must be safe
            rows = db.list_bookings("restaurant")
        self.assertEqual([(row["name"], row["time"], row["unit"]) for row in rows], [("John", "19:00", "Table 1")])


class SettingsTest(unittest.TestCase):
    def test_every_settings_file_can_be_read(self) -> None:
        for path in (Path(__file__).parent.parent / "businesses").glob("*.toml"):
            with self.subTest(path.name):
                self.assertTrue(load(path.stem).units)


if __name__ == "__main__":
    unittest.main()
