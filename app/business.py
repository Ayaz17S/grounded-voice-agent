"""The business this agent works for, read from a settings file in businesses/."""
import os
import tomllib
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from app import db

FOLDER = Path(__file__).parent.parent / "businesses"
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

Hours = dict[str, list[tuple[int, int]]]  # weekday: [(opens, closes)], in minutes since midnight


@dataclass(frozen=True)
class Service:
    """Something people can book, such as a table or a follow-up visit."""

    name: str
    spoken: str
    minutes: int


@dataclass(frozen=True)
class Unit:
    """One thing that can be taken by one booking at a time: a table, or a doctor."""

    name: str
    hours: Hours | None  # None means whenever the business is open
    seats: int | None
    services: list[str]


@dataclass(frozen=True)
class Business:
    key: str  # the file name, stored with each booking
    name: str
    about: str
    notes: str
    timezone: ZoneInfo
    hours: Hours
    unit_word: str
    customer_picks: bool
    step_minutes: int
    notice_minutes: int
    days_ahead: int
    closed: list[date]
    services: dict[str, Service]
    units: dict[str, Unit]
    page: dict

    @property
    def largest_party(self) -> int:
        """0 if this business doesn't care how many people come."""
        return max(unit.seats or 0 for unit in self.units.values())

    def now(self) -> datetime:
        """The time at the business. Inside Docker, the computer's own clock is on UTC."""
        return datetime.now(self.timezone).replace(tzinfo=None)


def to_minutes(time: str) -> int:
    """ "19:30" becomes 1170."""
    parsed = datetime.strptime(time.strip(), "%H:%M")
    return parsed.hour * 60 + parsed.minute


def to_time(minutes: int) -> str:
    """1170 becomes "19:30"."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def read_hours(table: dict[str, list[str]]) -> Hours:
    hours: Hours = {}
    for weekday, periods in table.items():
        if weekday not in WEEKDAYS:
            raise ValueError(f"{weekday!r} is not a day. Use names like 'monday'.")
        hours[weekday] = []
        for period in periods:
            opens, closes = (to_minutes(time) for time in period.split("-"))
            closes = closes or 24 * 60  # closing at 00:00 means midnight
            if opens >= closes:
                raise ValueError(f"{weekday.title()} {period}: closing must be after opening, and not after midnight.")
            hours[weekday].append((opens, closes))
        hours[weekday].sort()
        for (_, closes), (opens, _) in zip(hours[weekday], hours[weekday][1:]):
            if opens < closes:
                raise ValueError(f"{weekday.title()}: two of the opening times overlap.")
    return hours


def load(key: str) -> Business:
    path = FOLDER / f"{key}.toml"
    if not path.exists():
        choices = ", ".join(sorted(file.stem for file in FOLDER.glob("*.toml")))
        raise ValueError(f"There is no businesses/{key}.toml. BUSINESS can be: {choices}")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    services = {row["name"]: Service(**row) for row in data["services"]}
    units = {}
    for row in data["units"]:
        can_do = row.get("services", list(services))
        if unknown := set(can_do) - set(services):
            raise ValueError(f"{row['name']}: unknown services {unknown}")
        own_hours = read_hours(row["hours"]) if "hours" in row else None
        units[row["name"]] = Unit(row["name"], own_hours, row.get("seats"), can_do)
    return Business(
        key=key,
        name=data["name"],
        about=data["about"],
        notes=data["notes"].strip(),
        timezone=ZoneInfo(data["timezone"]),
        hours=read_hours(data["hours"]),
        unit_word=data["unit"],
        customer_picks=data["customer_picks"],
        step_minutes=data["step_minutes"],
        notice_minutes=data["notice_minutes"],
        days_ahead=data["days_ahead"],
        closed=data["closed"],
        services=services,
        units=units,
        page=data["page"],
    )


@lru_cache
def get_business() -> Business:
    """The business named by BUSINESS in .env, with the hours its owner has set.

    Read on first use, and again after the owner saves new hours.
    """
    business = load(os.getenv("BUSINESS", "restaurant"))
    saved = db.load_setting(business.key, "hours")
    if not saved:
        return business
    closed = [date.fromisoformat(day) for day in saved["closed"]]
    return replace(business, hours=read_hours(saved["hours"]), closed=closed)


def set_hours(hours: dict[str, list[str]], closed: list[date]) -> None:
    """Save the owner's opening hours and days off. They count from the next question on."""
    read_hours(hours)  # refuses hours that make no sense
    days = sorted({day.isoformat() for day in closed})
    db.save_setting(get_business().key, "hours", {"hours": hours, "closed": days})
    get_business.cache_clear()
