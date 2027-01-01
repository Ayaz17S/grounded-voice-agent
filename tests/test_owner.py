"""Tests for the owner page: who gets in, and what the owner may change."""
import logging
import unittest
from datetime import date
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db, llm, main, owner
from app.bookings import NotPossible, Wish, day_overview
from app.business import get_business, set_hours
from tests.test_bookings import MONDAY, BookingTest

PASSWORD = "correct horse"


class OwnerTest(BookingTest):
    def setUp(self) -> None:
        super().setUp()
        for change in (
            patch.dict("os.environ", {"OWNER_PASSWORD": PASSWORD}),
            patch.object(owner, "tries", owner.Tries()),
        ):
            change.start()
            self.addCleanup(change.stop)
        logging.disable(logging.INFO)  # keep the test output short
        self.addCleanup(logging.disable, logging.NOTSET)
        self.browser = TestClient(main.app)  # without `with`, so no Whisper is loaded

    def log_in(self, password: str = PASSWORD) -> int:
        return self.browser.post("/owner/login", json={"password": password}).status_code

    def form(self, **changes) -> dict:
        return {"name": "Priya", "day": "2027-01-04", "time": "19:00", "service": "table", "party": 2} | changes

    def times(self, party: int = 2, day: date = MONDAY) -> list[str]:
        return [row["time"] for row in day_overview(Wish(day, "table", party)) if row["free"]]


class LoginTest(OwnerTest):
    def test_everything_but_the_login_is_shut(self) -> None:
        open_to_all = {"/owner", "/owner/status", "/owner/login", "/owner/logout"}
        app = FastAPI()
        app.include_router(owner.router)
        checked = 0
        for path, methods in app.openapi()["paths"].items():
            for method in methods:
                if path in open_to_all:
                    continue
                with self.subTest(f"{method} {path}"):
                    answer = self.browser.request(method, path.replace("{number}", "1"), json={})
                    self.assertEqual(answer.status_code, 401)
                    checked += 1
        self.assertGreaterEqual(checked, 6)

    def test_right_password_opens_it_and_logout_shuts_it(self) -> None:
        self.assertEqual(self.log_in("wrong password"), 401)
        self.assertEqual(self.log_in(), 200)
        self.assertEqual(self.browser.get("/owner/bookings").status_code, 200)
        cookie = self.browser.cookies["owner_login"]
        self.browser.post("/owner/logout")
        self.browser.cookies.set("owner_login", cookie, path="/owner")  # someone kept a copy
        self.assertEqual(self.browser.get("/owner/bookings").status_code, 401)

    def test_new_password_logs_everyone_out(self) -> None:
        self.log_in()
        with patch.dict("os.environ", {"OWNER_PASSWORD": "another password"}):
            self.assertEqual(self.browser.get("/owner/bookings").status_code, 401)

    def test_login_ends_after_a_week(self) -> None:
        self.log_in()
        later = db.time.time() + owner.STAY_LOGGED_IN_S + 1
        with patch.object(db.time, "time", lambda: later):
            self.assertEqual(self.browser.get("/owner/bookings").status_code, 401)

    def test_guessing_is_stopped(self) -> None:
        answers = [self.log_in(f"wrong password {n}") for n in range(6)]
        self.assertEqual(answers, [401] * 5 + [429])
        self.assertEqual(self.log_in(), 429)

    def test_no_password_or_a_short_one_keeps_it_shut(self) -> None:
        for word in ("", "short"):
            with self.subTest(word), patch.dict("os.environ", {"OWNER_PASSWORD": word}):
                self.assertEqual(self.log_in(word), 503)

    def test_customers_cannot_read_names(self) -> None:
        self.book("19:00", name="Priya")
        for path in ("/bookings", "/business", "/free-times?day=2027-01-04&service=table&party=2", "/owner"):
            with self.subTest(path):
                self.assertNotIn("Priya", self.browser.get(path).text)


class OwnerBookingsTest(OwnerTest):
    def setUp(self) -> None:
        super().setUp()
        self.log_in()

    def add(self, **changes):
        return self.browser.post("/owner/bookings", json=self.form(**changes))

    def change(self, number: int, **changes):
        return self.browser.put(f"/owner/bookings/{number}", json=self.form(**changes))

    def test_add_change_and_cancel(self) -> None:
        number = self.add().json()["id"]
        self.assertEqual(self.change(number, name="John", time="20:00").json()["id"], number)
        self.assertEqual([(row["name"], row["time"]) for row in self.active()], [("John", "20:00")])
        self.assertEqual(self.browser.delete(f"/owner/bookings/{number}").status_code, 200)
        self.assertEqual(self.active(), [])
        self.assertEqual(self.browser.delete(f"/owner/bookings/{number}").status_code, 409)
        self.assertEqual(self.change(number).status_code, 409)

    def test_the_agent_sees_the_owners_booking(self) -> None:
        self.add(party=8)
        self.assertNotIn("19:00", self.times(party=8))

    def test_same_table_cannot_be_booked_twice(self) -> None:
        self.add(unit="Table 1")
        self.assertEqual(self.add(unit="Table 1", time="20:00", outside_hours=True).status_code, 409)
        self.assertEqual(self.add(unit="Table 2").status_code, 200)

    def test_table_must_be_big_enough(self) -> None:
        self.assertEqual(self.add(unit="Table 1", party=4).status_code, 409)

    def test_moving_a_booking_keeps_its_table(self) -> None:
        number = self.add(unit="Table 4").json()["id"]
        self.change(number, time="20:00")
        self.assertEqual(self.active()[0]["unit"], "Table 4")

    def test_outside_the_hours_needs_a_second_yes(self) -> None:
        answer = self.add(time="16:00")
        self.assertEqual(answer.status_code, 409)
        self.assertTrue(answer.json()["detail"]["outside_hours"])
        self.assertEqual(self.add(time="16:00", outside_hours=True).status_code, 200)

    def test_name_can_be_fixed_when_the_booking_no_longer_fits_the_hours(self) -> None:
        number = self.add(unit="Table 1").json()["id"]
        set_hours({}, [])
        self.assertEqual(self.change(number, unit="Table 1", name="John").status_code, 200)
        self.assertEqual(self.active()[0]["name"], "John")

    def test_wrong_details_are_refused(self) -> None:
        for wrong in ({"name": "  "}, {"party": 9}, {"party": None}, {"service": "x"}, {"unit": "x"}, {"day": "2027-01-02"}):
            with self.subTest(wrong):
                self.assertEqual(self.add(**wrong).status_code, 409)
        self.assertEqual(self.active(), [])


class HoursTest(OwnerTest):
    def setUp(self) -> None:
        super().setUp()
        self.log_in()

    def save(self, hours: dict, closed: tuple = ()) -> int:
        return self.browser.put("/owner/hours", json={"hours": hours, "closed": list(closed)}).status_code

    def test_new_hours_count_at_once_and_after_a_restart(self) -> None:
        self.assertIn("12:00", self.times())
        self.assertEqual(self.save({"monday": ["18:00-20:00"]}), 200)
        self.assertEqual(self.times(), ["18:00", "18:30"])
        self.assertIn("monday 18:00-20:00", llm.system_prompt())
        get_business.cache_clear()  # what a restart does
        self.assertEqual(self.times(), ["18:00", "18:30"])

    def test_day_off_has_no_times_and_the_agent_knows(self) -> None:
        self.save({"monday": ["18:00-20:00"]}, ["2027-01-04"])
        self.assertEqual(self.times(), [])
        self.assertIn("Closed all day on: Monday 2027-01-04", llm.system_prompt())
        with self.assertRaises(NotPossible):
            self.book("18:00")

    def test_booking_outside_new_hours_is_kept_and_marked(self) -> None:
        self.book("12:00")
        self.book("19:00")
        self.save({"monday": ["18:00-23:00"]})
        rows = self.browser.get("/owner/bookings").json()
        self.assertEqual([(row["time"], row["outside_hours"]) for row in rows], [("12:00", True), ("19:00", False)])

    def test_can_close_at_midnight(self) -> None:
        self.save({"monday": ["19:00-00:00"]})
        self.assertEqual(self.times()[-1], "22:30")
        self.assertEqual(self.browser.get("/owner/settings").json()["hours"]["monday"], ["19:00-00:00"])

    def test_hours_that_make_no_sense_are_refused(self) -> None:
        for wrong in ("20:00-18:00", "12:00", "x-y", "19:00-01:00"):
            with self.subTest(wrong):
                self.assertEqual(self.save({"monday": [wrong]}), 409)
        self.assertEqual(self.save({"monday": ["12:00-15:00", "14:00-18:00"]}), 409)
        self.assertEqual(self.save({"someday": ["12:00-15:00"]}), 409)
        self.assertIn("12:00", self.times())


class ClinicHoursTest(OwnerTest):
    business = "clinic"

    def test_doctor_with_own_hours_is_away_when_the_clinic_is_closed(self) -> None:
        def rao() -> list[str]:
            return [row["time"] for row in day_overview(Wish(MONDAY, "follow-up", unit="Doctor Rao"))]

        self.assertEqual(rao()[-1], "12:45")
        set_hours({"monday": ["12:00-20:00"]}, [])
        self.assertEqual((rao()[0], rao()[-1]), ("12:00", "12:45"))
        set_hours({}, [])
        self.assertEqual(rao(), [])


if __name__ == "__main__":
    unittest.main()
