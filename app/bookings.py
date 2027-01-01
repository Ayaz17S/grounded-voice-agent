"""The booking rules: which times are free, and saving a booking safely."""
import sqlite3
from dataclasses import dataclass, replace
from datetime import date, timedelta

from app import db
from app.business import WEEKDAYS, Unit, get_business, to_minutes, to_time

OFFER = 3  # how many times to say out loud. More are hard to remember.
PARTS_OF_DAY = {"morning": (0, 12 * 60), "afternoon": (12 * 60, 17 * 60), "evening": (17 * 60, 24 * 60)}
SEARCH_DAYS = 14  # how far to look for another day when one is full


class NotPossible(Exception):
    """The booking can't be made. The message says why, in words the agent can use."""

    def __init__(self, reason: str, **details) -> None:
        super().__init__(reason)
        self.details = details  # such as other times to offer


@dataclass(frozen=True)
class Wish:
    """What the customer wants, apart from the time."""

    day: date
    service: str
    party: int | None = None
    unit: str | None = None  # None means that any of them will do


@dataclass(frozen=True)
class Draft:
    """A booking that is ready to save, but not saved yet."""

    wish: Wish
    start: int  # minutes since midnight
    name: str
    changes: int | None = None  # the booking number, if this changes an old booking


# ---------- saying things ----------

def say_time(minutes: int) -> str:
    """1140 becomes "7 PM", and 1170 becomes "7:30 PM"."""
    hour, minute = divmod(minutes, 60)
    clock = f"{hour % 12 or 12}:{minute:02d}" if minute else f"{hour % 12 or 12}"
    return f"{clock} {'AM' if hour < 12 else 'PM'}"


def say_day(day: date) -> str:
    return f"{day:%A} {day.day} {day:%B}"


def describe(draft: Draft) -> str:
    """The booking in words, such as "a table for 4 people, for John, on ... at 7 PM"."""
    business, wish = get_business(), draft.wish
    text = business.services[wish.service].spoken
    if wish.party:
        text += f" for {wish.party} {'person' if wish.party == 1 else 'people'}"
    if wish.unit:
        text += f" with {wish.unit}"
    return f"{text}, for {draft.name}, on {say_day(wish.day)} at {say_time(draft.start)}"


# ---------- finding free times ----------

def check(wish: Wish) -> None:
    """Refuse wishes that no time could satisfy."""
    check_details(wish)
    business = get_business()
    today = business.now().date()
    if wish.day < today:
        raise NotPossible("That day is in the past.")
    if wish.day > today + timedelta(days=business.days_ahead):
        raise NotPossible(f"Bookings open {business.days_ahead} days ahead.")


def check_details(wish: Wish) -> None:
    """Refuse a service, a unit or a number of people that this business can't take."""
    business = get_business()
    if wish.service not in business.services:
        raise NotPossible(f"Ask what they want to book: {', '.join(business.services)}.")
    if wish.unit and wish.unit not in business.units:
        raise NotPossible(f"Unknown {business.unit_word}. There is: {', '.join(business.units)}.")
    if wish.unit and wish.service not in business.units[wish.unit].services:
        raise NotPossible(f"{wish.unit} does not do {business.services[wish.service].spoken}.")
    if business.largest_party:
        if not wish.party or wish.party < 1:
            raise NotPossible("Ask how many people are coming.")
        if wish.party > business.largest_party:
            raise NotPossible(f"The largest {business.unit_word} is for {business.largest_party} people.")


def suitable_units(wish: Wish) -> list[Unit]:
    """The tables or doctors that could take this booking, smallest table first."""
    units = [
        unit
        for unit in get_business().units.values()
        if wish.unit in (None, unit.name)
        and wish.service in unit.services
        and (not unit.seats or unit.seats >= (wish.party or 1))
    ]
    return sorted(units, key=lambda unit: unit.seats or 0)


def open_periods(unit: Unit | None, day: date) -> list[tuple[int, int]]:
    """When this unit takes bookings that day. Never outside the hours of the business."""
    business, weekday = get_business(), WEEKDAYS[day.weekday()]
    if day in business.closed:
        return []
    periods = business.hours.get(weekday, [])
    if not unit or unit.hours is None:
        return periods
    both = [
        (max(opens, own_opens), min(closes, own_closes))
        for opens, closes in periods
        for own_opens, own_closes in unit.hours.get(weekday, [])
    ]
    return [(opens, closes) for opens, closes in both if opens < closes]


def is_open(unit: Unit | None, day: date, start: int, minutes: int) -> bool:
    """Does a booking at this time fit in the opening hours?"""
    return any(opens <= start and start + minutes <= closes for opens, closes in open_periods(unit, day))


def possible_starts(unit: Unit, day: date, minutes: int) -> list[int]:
    """Every start time that fits in the opening hours, whether it is taken or not."""
    business = get_business()
    starts = []
    for opens, closes in open_periods(unit, day):
        starts.extend(range(opens, closes - minutes + 1, business.step_minutes))
    now = business.now()
    if day == now.date():
        earliest = now.hour * 60 + now.minute + business.notice_minutes
        starts = [start for start in starts if start >= earliest]
    return starts


def overlaps(start: int, minutes: int, booking: sqlite3.Row) -> bool:
    """Would a booking at `start` still be going on during this other booking?"""
    other_start = to_minutes(booking["time"])
    other_end = other_start + booking["minutes"]
    return start < other_end and other_start < start + minutes


def free_slots(conn: sqlite3.Connection, wish: Wish, ignore: int | None = None) -> dict[int, list[Unit]]:
    """Each start time that is free on that day, with the units that are free then.

    `ignore` is the number of a booking that is being changed. It must not block itself.
    """
    business = get_business()
    minutes = business.services[wish.service].minutes
    taken = [row for row in db.bookings_on(conn, business.key, wish.day.isoformat()) if row["id"] != ignore]
    slots: dict[int, list[Unit]] = {}
    for unit in suitable_units(wish):
        own = [row for row in taken if row["unit"] == unit.name]
        for start in possible_starts(unit, wish.day, minutes):
            if not any(overlaps(start, minutes, row) for row in own):
                slots.setdefault(start, []).append(unit)
    return dict(sorted(slots.items()))


def nearest(times: list[int], wanted: int) -> list[int]:
    """The few times closest to the wanted one, earliest first."""
    return sorted(sorted(times, key=lambda time: abs(time - wanted))[:OFFER])


def spread(times: list[int]) -> list[int]:
    """A few times from across the day, for someone who has not said when."""
    if len(times) <= OFFER:
        return times
    return [times[0], times[len(times) // 2], times[-1]]


def offer(day: date, times: list[int], wanted: int | None) -> dict:
    """A few of these free times to say, and the rest in case the customer asks for more."""
    chosen = spread(times) if wanted is None else nearest(times, wanted)
    return {
        "day": say_day(day),
        "offer_these": [say_time(time) for time in chosen],
        "also_free": [say_time(time) for time in times if time not in chosen],
    }


def suggestions(conn: sqlite3.Connection, wish: Wish, wanted: int | None, ignore: int | None = None) -> dict:
    """Times to offer: on the day they want, or else on the next day with room."""
    business = get_business()
    last_day = business.now().date() + timedelta(days=business.days_ahead)
    for days in range(SEARCH_DAYS + 1):
        day = wish.day + timedelta(days=days)
        if day > last_day:
            break
        times = list(free_slots(conn, replace(wish, day=day), ignore))
        if times:
            return offer(day, times, wanted)
    return {"offer_these": [], "also_free": []}


def find_free_times(wish: Wish, wanted: int | None = None, part: str | None = None) -> dict:
    """What is free. `part` is a part of the day, for "tomorrow evening"."""
    check(wish)
    with db.connect() as conn:
        times = free_slots(conn, wish)
        answer = {"ok": True, "asked_for": say_day(wish.day), "day_has_room": bool(times)}
        if wanted is not None:
            answer["asked_time"] = say_time(wanted)
            answer["asked_time_is_free"] = wanted in times
        if part and wanted is None:
            starts, ends = PARTS_OF_DAY[part]
            inside = [time for time in times if starts <= time < ends]
            answer[f"{part}_has_room"] = bool(inside)
            if inside:
                return answer | offer(wish.day, inside, None)
        return answer | suggestions(conn, wish, wanted)


def day_overview(wish: Wish) -> list[dict]:
    """Every start time of the day, free or taken, for the web page."""
    check(wish)
    minutes = get_business().services[wish.service].minutes
    with db.connect() as conn:
        free = free_slots(conn, wish)
    starts = {start for unit in suitable_units(wish) for start in possible_starts(unit, wish.day, minutes)}
    return [{"time": to_time(start), "free": start in free} for start in sorted(starts)]


# ---------- making and changing bookings ----------

def pick_unit(conn: sqlite3.Connection, draft: Draft) -> Unit:
    """The unit this booking gets. If the time is not free, offer others instead."""
    units = free_slots(conn, draft.wish, draft.changes).get(draft.start)
    if not units:
        others = suggestions(conn, draft.wish, draft.start, draft.changes)
        asked = f"{say_time(draft.start)} on {say_day(draft.wish.day)}"
        raise NotPossible(f"{asked} is not free.", **others)
    return units[0]


def prepare(draft: Draft) -> Draft:
    """Check that the booking is possible. Nothing is saved yet."""
    check(draft.wish)
    with db.connect() as conn:
        unit = pick_unit(conn, draft)
    if get_business().customer_picks:
        # The customer hears this doctor's name, so they must get this doctor.
        draft = replace(draft, wish=replace(draft.wish, unit=unit.name))
    return draft


def save(draft: Draft) -> int:
    """Save the booking and return its number."""
    business, wish = get_business(), draft.wish
    check(wish)
    with db.connect() as conn:
        # From here until commit, everyone else who wants to save has to wait.
        conn.execute("BEGIN IMMEDIATE")
        if draft.changes and not db.get_booking(conn, business.key, draft.changes):
            raise NotPossible("That booking no longer exists.")
        unit = pick_unit(conn, draft)
        return write(conn, draft, unit.name, business.services[wish.service].minutes)


def write(conn: sqlite3.Connection, draft: Draft, unit: str, minutes: int) -> int:
    """Put the booking in the database, without any checks. Returns its number."""
    values = {
        "business": get_business().key,
        "name": draft.name,
        "day": draft.wish.day.isoformat(),
        "time": to_time(draft.start),
        "service": draft.wish.service,
        "unit": unit,
        "party": draft.wish.party,
        "minutes": minutes,
    }
    if draft.changes:
        db.update_booking(conn, draft.changes, values)
        booking_id = draft.changes
    else:
        booking_id = db.insert_booking(conn, values)
    conn.commit()
    return booking_id


def save_for_owner(draft: Draft, outside_hours: bool = False) -> int:
    """Save a booking that the owner typed in, and return its number.

    The owner may book at any minute, at short notice, and outside the opening hours if
    they say so. Two bookings at the same table are still not possible.
    """
    business, wish = get_business(), draft.wish
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = db.get_booking(conn, business.key, draft.changes) if draft.changes else None
        if draft.changes and not old:
            raise NotPossible("That booking no longer exists.")
        new = (wish.day.isoformat(), to_time(draft.start), wish.service, wish.party, wish.unit)
        if old and new == tuple(old[key] for key in ("day", "time", "service", "party", "unit")):
            return write(conn, draft, old["unit"], old["minutes"])  # only the name is different

        check_details(wish)
        if wish.day < business.now().date():
            raise NotPossible("That day is in the past.")
        minutes = business.services[wish.service].minutes
        taken = [row for row in db.bookings_on(conn, business.key, wish.day.isoformat()) if row["id"] != draft.changes]
        free = [
            unit for unit in suitable_units(wish)
            if not any(row["unit"] == unit.name and overlaps(draft.start, minutes, row) for row in taken)
        ]
        if not free:
            what = wish.unit or f"Every {business.unit_word} that fits"
            raise NotPossible(f"{what} is taken at that time, or too small.")
        in_hours = [unit for unit in free if is_open(unit, wish.day, draft.start, minutes)]
        if not in_hours and not outside_hours:
            raise NotPossible("That is outside the opening hours.", outside_hours=True)
        choices = [unit.name for unit in in_hours or free]
        keep = old and old["unit"] in choices  # don't move people to another table for no reason
        return write(conn, draft, old["unit"] if keep else choices[0], minutes)


def saved_draft(booking_id: int) -> Draft | None:
    """A saved booking as a draft, ready to be changed. None if there is no such booking."""
    business = get_business()
    with db.connect() as conn:
        row = db.get_booking(conn, business.key, booking_id)
    if not row:
        return None
    unit = row["unit"] if business.customer_picks else None
    wish = Wish(date.fromisoformat(row["day"]), row["service"], row["party"], unit)
    return Draft(wish, to_minutes(row["time"]), row["name"], booking_id)


def revise(draft: Draft, start: int | None = None, **changes) -> Draft:
    """The same draft with some details changed. Whatever is None stays as it was."""
    changes = {field: value for field, value in changes.items() if value is not None}
    return replace(
        draft,
        wish=replace(draft.wish, **changes),
        start=draft.start if start is None else start,
    )
