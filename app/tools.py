"""The actions the LLM may ask for, and the code that really does them."""
import asyncio
import json
import os
import sqlite3
import time
from collections.abc import Callable
from datetime import date

from app import bookings, db
from app.bookings import Draft, NotPossible, Wish
from app.business import get_business, to_minutes


class Desk:
    """The bookings side of one conversation. It remembers what is waiting for a yes.

    A result with "say" in it is read out word for word, without asking the LLM. So the
    customer hears what the code will really save, not what the LLM thinks it will.
    """

    def __init__(self) -> None:
        self.draft: Draft | None = None
        self.details = ""  # the draft in words
        self.was_heard = False  # has the customer heard those words?

    def customer_heard(self, text: str) -> None:
        """Called after each reply with the part of it that was really played."""
        if self.draft and self.details in text:
            self.was_heard = True

    def find_free_times(self, day: str, time: str | None = None, part_of_day: str | None = None,
                        service: str | None = None, party_size: int | None = None,
                        with_whom: str | None = None) -> dict:
        wish = make_wish(day, service, party_size, with_whom)
        return bookings.find_free_times(wish, to_minutes(time) if time else None, part_of_day)

    def prepare_booking(self, name: str, day: str, time: str, service: str | None = None,
                        party_size: int | None = None, with_whom: str | None = None) -> dict:
        name = " ".join(name.split())
        if not name:
            raise NotPossible("Ask for a name.")
        wish = make_wish(day, service, party_size, with_whom)
        return self._propose(Draft(wish, to_minutes(time), name))

    def prepare_change(self, booking_id: int | None = None, day: str | None = None,
                       time: str | None = None, service: str | None = None,
                       party_size: int | None = None, with_whom: str | None = None) -> dict:
        # Without the number of a saved booking, it is about the one we just read back.
        old = bookings.saved_draft(int(booking_id)) if booking_id else None
        old = old or self.draft
        if not old:
            raise NotPossible("There is no active booking with that number.")
        return self._propose(bookings.revise(
            old,
            start=to_minutes(time) if time else None,
            day=date.fromisoformat(day) if day else None,
            service=service or None,
            party=int(party_size) if party_size else None,
            unit=with_whom or None,
        ))

    def _propose(self, draft: Draft) -> dict:
        self.was_heard = False  # so a yes can't save the old details any more
        self.draft = bookings.prepare(draft)
        self.details = bookings.describe(self.draft)
        return self._read_back()

    def _read_back(self) -> dict:
        self.was_heard = False
        number = self.draft.changes
        question = f"Shall I change booking {number} to that?" if number else "Shall I book it?"
        return {
            "ok": True,
            "status": "NOT saved yet. Waiting for the customer to say yes.",
            "details": self.details,
            "say": f"That's {self.details}. {question}",
        }

    def save_booking(self) -> dict:
        if not self.draft:
            raise NotPossible("Nothing is waiting to be saved. Call prepare_booking or prepare_change first.")
        if not self.was_heard:
            return self._read_back()
        draft, self.draft = self.draft, None
        booking_id = bookings.save(draft)
        done = f"Done, booking {booking_id} is changed." if draft.changes else (
            f"Your booking is made. The booking number is {booking_id}."
        )
        return {"ok": True, "status": "saved", "booking_id": booking_id, "details": self.details, "say": done}

    def cancel_booking(self, booking_id: int) -> dict:
        if not db.cancel_booking(get_business().key, int(booking_id)):
            raise NotPossible("There is no active booking with that number.")
        return {
            "ok": True,
            "status": "cancelled",
            "booking_id": int(booking_id),
            "say": f"Booking {booking_id} is cancelled.",
        }


def make_wish(day: str, service: str | None, party_size: int | None, with_whom: str | None) -> Wish:
    business = get_business()
    if not service and len(business.services) == 1:
        service = next(iter(business.services))
    return Wish(
        day=date.fromisoformat(day),
        service=service or "",
        party=int(party_size) if party_size and business.largest_party else None,
        unit=with_whom if business.customer_picks else None,
    )


# ---------- the menu we show the LLM. It never sees our Python code, only this ----------

def tool(name: str, description: str, fields: dict, required: list[str]) -> dict:
    parameters = {"type": "object", "properties": fields, "required": required}
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


def menu() -> list[dict]:
    """The tools, with only the questions that make sense for this business."""
    business = get_business()
    day = {"type": "string", "description": "Date as YYYY-MM-DD"}
    clock = {"type": "string", "description": "24-hour time as HH:MM"}
    part = {
        "type": "string",
        "enum": list(bookings.PARTS_OF_DAY),
        "description": "Only if the customer said one, such as 'tomorrow evening'",
    }
    number = {"type": "integer", "description": "The booking number"}
    extra: dict[str, dict] = {}
    needed = []
    if len(business.services) > 1:
        extra["service"] = {"type": "string", "enum": list(business.services), "description": "What to book"}
        needed.append("service")
    if business.largest_party:
        extra["party_size"] = {"type": "integer", "description": "How many people are coming"}
        needed.append("party_size")
    if business.customer_picks:
        extra["with_whom"] = {
            "type": "string",
            "enum": list(business.units),
            "description": f"Only if the customer asks for one {business.unit_word}. Otherwise leave it out.",
        }
    name = {"type": "string", "description": "Who the booking is for"}
    return [
        tool(
            "find_free_times",
            "List the free times on a day. Only for a customer who asks what is free, or whose "
            "time was taken. Do not use it when they ask to book a time: prepare_booking checks that.",
            {"day": day, "time": clock, "part_of_day": part, **extra},
            ["day", *needed],
        ),
        tool(
            "prepare_booking",
            "Use this when a customer wants to book. It checks that the time is free, reads the "
            "details back and asks for a yes. This does not save it.",
            {"name": name, "day": day, "time": clock, **extra},
            ["name", "day", "time", *needed],
        ),
        tool(
            "prepare_change",
            "Change some details of a booking and read it back. This does not save it. Give "
            "only what changes. Leave out booking_id if the booking has no number yet.",
            {"booking_id": number, "day": day, "time": clock, **extra},
            [],
        ),
        tool(
            "save_booking",
            "Save what was just read back. Use it only after the customer says yes to it.",
            {},
            [],
        ),
        tool("cancel_booking", "Cancel a saved booking by its number.", {"booking_id": number}, ["booking_id"]),
    ]


# ---------- running a tool ----------

def _run_sync(desk: Desk, name: str, arguments: str) -> dict:
    # Set this to make bookings slow on purpose, like a real booking system can be.
    time.sleep(float(os.getenv("BOOKING_DELAY_S", "0")))
    actions: dict[str, Callable[..., dict]] = {
        "find_free_times": desk.find_free_times,
        "prepare_booking": desk.prepare_booking,
        "prepare_change": desk.prepare_change,
        "save_booking": desk.save_booking,
        "cancel_booking": desk.cancel_booking,
    }
    try:
        return actions[name](**json.loads(arguments or "{}"))
    except NotPossible as exc:
        return {"ok": False, "error": str(exc), **exc.details}
    except (KeyError, TypeError, ValueError) as exc:
        return {"ok": False, "error": f"Bad request: {exc}"}
    except sqlite3.Error as exc:
        return {"ok": False, "error": f"Database error: {exc}"}


async def run(desk: Desk, name: str, arguments: str) -> dict:
    return await asyncio.to_thread(_run_sync, desk, name, arguments)
