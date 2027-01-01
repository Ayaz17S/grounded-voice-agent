"""The owner page: log in, see and change bookings, and set the opening hours."""
import hashlib
import hmac
import os
import secrets
import threading
import time as clock
from datetime import date, time
from pathlib import Path

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app import bookings, db
from app.bookings import Draft, NotPossible, Wish
from app.business import WEEKDAYS, get_business, set_hours, to_minutes, to_time

PAGE = Path(__file__).parent.parent / "static" / "owner.html"
COOKIE = "owner_login"
STAY_LOGGED_IN_S = 7 * 24 * 60 * 60
SHORTEST_PASSWORD = 10
MAX_TRIES = 5  # wrong passwords from one address...
TRIES_WINDOW_S = 15 * 60  # ...in this long
SETUP_HELP = f"Put OWNER_PASSWORD in .env, with at least {SHORTEST_PASSWORD} characters, and start the app again."

router = APIRouter(prefix="/owner")


# ---------- logging in ----------

def password() -> str:
    """The owner's password, or "" if there is no good one, which keeps the page shut."""
    word = os.getenv("OWNER_PASSWORD", "")
    return word if len(word) >= SHORTEST_PASSWORD else ""


def hash_of(token: str) -> str:
    """What we store instead of the token, so a stolen database can't be used to log in.

    The password is part of it. So a new password logs everyone out.
    """
    return hmac.new(password().encode(), token.encode(), hashlib.sha256).hexdigest()


class Tries:
    """Counts login tries for each address, so nobody can guess passwords all day."""

    def __init__(self) -> None:
        self._times: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, address: str) -> bool:
        now = clock.monotonic()
        with self._lock:
            recent = {
                who: [at for at in times if now - at < TRIES_WINDOW_S] for who, times in self._times.items()
            }
            self._times = {who: times for who, times in recent.items() if times}
            times = self._times.setdefault(address, [])
            if len(times) >= MAX_TRIES:
                return False
            times.append(now)
            return True

    def forget(self, address: str) -> None:
        with self._lock:
            self._times.pop(address, None)


tries = Tries()


def logged_in(owner_login: str | None = Cookie(None)) -> bool:
    return bool(password() and owner_login and db.is_logged_in(hash_of(owner_login)))


def owner_only(response: Response, ok: bool = Depends(logged_in)) -> None:
    """Every address below that shows or changes something asks for this first."""
    if not ok:
        raise HTTPException(401, "Please log in.")
    response.headers["Cache-Control"] = "no-store"


class Login(BaseModel):
    password: str = Field(max_length=500)


@router.get("")
def page() -> FileResponse:
    """The page itself holds no bookings. It asks for them after the login."""
    return FileResponse(PAGE, headers={"X-Frame-Options": "DENY", "Cache-Control": "no-cache"})


@router.get("/status")
def status(ok: bool = Depends(logged_in)) -> dict:
    return {"name": get_business().name, "logged_in": ok, "help": "" if password() else SETUP_HELP}


@router.post("/login")
def login(form: Login, request: Request, response: Response) -> dict:
    if not password():
        raise HTTPException(503, SETUP_HELP)
    address = request.client.host if request.client else ""
    if not tries.allow(address):
        raise HTTPException(429, f"Too many wrong tries. Wait {TRIES_WINDOW_S // 60} minutes.")
    if not hmac.compare_digest(form.password.encode(), password().encode()):
        raise HTTPException(401, "That password is not right.")
    tries.forget(address)
    token = secrets.token_urlsafe(32)
    db.add_login(hash_of(token), clock.time() + STAY_LOGGED_IN_S)
    response.set_cookie(
        COOKIE, token, max_age=STAY_LOGGED_IN_S, path="/owner",
        httponly=True,  # scripts on the page can't read it
        samesite="strict",  # other websites can't use it
        secure=request.url.scheme == "https",
    )
    return {"ok": True}


@router.post("/logout")
def logout(response: Response, owner_login: str | None = Cookie(None)) -> dict:
    if owner_login:
        db.remove_login(hash_of(owner_login))
    response.delete_cookie(COOKIE, path="/owner")
    return {"ok": True}


# ---------- bookings ----------

class BookingForm(BaseModel):
    name: str = Field(max_length=80)
    day: date
    time: time
    service: str
    party: int | None = None
    unit: str | None = None  # None means that any free one will do
    outside_hours: bool = False  # the owner has seen the warning and wants it anyway


@router.get("/bookings", dependencies=[Depends(owner_only)])
def list_from(start: date | None = None) -> list[dict]:
    """All bookings from this day on. Without a day, from today on."""
    business = get_business()
    start = start or business.now().date()
    rows = db.bookings_from(business.key, start.isoformat())
    for row in rows:
        unit, day = business.units.get(row["unit"]), date.fromisoformat(row["day"])
        row["outside_hours"] = not bookings.is_open(unit, day, to_minutes(row["time"]), row["minutes"])
    return rows


@router.post("/bookings", dependencies=[Depends(owner_only)])
def add(form: BookingForm) -> dict:
    return save(form, None)


@router.put("/bookings/{number}", dependencies=[Depends(owner_only)])
def change(number: int, form: BookingForm) -> dict:
    return save(form, number)


def save(form: BookingForm, number: int | None) -> dict:
    name = " ".join(form.name.split())
    if not name:
        raise HTTPException(409, {"message": "Fill in a name."})
    party = form.party if get_business().largest_party else None
    wish = Wish(form.day, form.service, party, form.unit)
    draft = Draft(wish, form.time.hour * 60 + form.time.minute, name, number)
    try:
        return {"id": bookings.save_for_owner(draft, form.outside_hours)}
    except NotPossible as exc:
        raise HTTPException(409, {"message": str(exc), **exc.details}) from exc


@router.delete("/bookings/{number}", dependencies=[Depends(owner_only)])
def cancel(number: int) -> dict:
    if not db.cancel_booking(get_business().key, number):
        raise HTTPException(409, {"message": "That booking is already cancelled."})
    return {"ok": True}


# ---------- opening hours ----------

class HoursForm(BaseModel):
    hours: dict[str, list[str]]  # {"monday": ["12:00-15:00", "19:00-23:00"]}
    closed: list[date]


@router.get("/settings", dependencies=[Depends(owner_only)])
def settings() -> dict:
    """What the page needs for its forms."""
    business = get_business()
    today = business.now().date()
    return {
        "today": today.isoformat(),
        "unit_word": business.unit_word,
        "largest_party": business.largest_party,
        "services": list(business.services),
        "units": [
            {"name": unit.name, "seats": unit.seats, "services": unit.services, "own_hours": unit.hours is not None}
            for unit in business.units.values()
        ],
        "hours": {
            weekday: [f"{to_time(opens)}-{to_time(closes % (24 * 60))}" for opens, closes in business.hours.get(weekday, [])]
            for weekday in WEEKDAYS
        },
        "closed": [day.isoformat() for day in business.closed if day >= today],
    }


@router.put("/hours", dependencies=[Depends(owner_only)])
def change_hours(form: HoursForm) -> dict:
    try:
        set_hours(form.hours, form.closed)
    except ValueError as exc:
        raise HTTPException(409, {"message": str(exc)}) from exc
    return settings()
