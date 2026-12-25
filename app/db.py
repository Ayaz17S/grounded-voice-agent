"""The restaurant's booking book. This is the truth, whatever the agent says."""
import os
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

# The tester sets BOOKINGS_DB, so it never touches your real bookings.
DB_PATH = Path(os.getenv("BOOKINGS_DB", Path(__file__).parent.parent / "bookings.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS bookings (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    name   TEXT NOT NULL,
    day    TEXT NOT NULL,
    time   TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'confirmed'
);
CREATE UNIQUE INDEX IF NOT EXISTS one_booking_per_slot
    ON bookings (day, time) WHERE status = 'confirmed';
"""


def connect() -> closing:
    """Open the database, and close it when the `with` block ends."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return closing(conn)


def create_tables() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


def create_booking(name: str, day: str, time: str) -> dict:
    day = date.fromisoformat(day).isoformat()
    time = datetime.strptime(time, "%H:%M").strftime("%H:%M")
    if day < date.today().isoformat():
        return {"ok": False, "error": "That day is in the past."}
    with connect() as conn:
        try:
            cursor = conn.execute(
                "INSERT INTO bookings (name, day, time) VALUES (?, ?, ?)",
                (name, day, time),
            )
        except sqlite3.IntegrityError:
            return {"ok": False, "error": "That day and time is already booked."}
        conn.commit()
        return {"ok": True, "booking_id": cursor.lastrowid, "name": name, "day": day, "time": time}


def cancel_booking(booking_id: int) -> dict:
    with connect() as conn:
        cursor = conn.execute(
            "UPDATE bookings SET status = 'cancelled' WHERE id = ? AND status = 'confirmed'",
            (booking_id,),
        )
        if cursor.rowcount == 0:
            return {"ok": False, "error": "There is no active booking with that number."}
        conn.commit()
        return {"ok": True, "booking_id": booking_id, "status": "cancelled"}


def list_bookings() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT id, name, day, time, status FROM bookings ORDER BY id DESC LIMIT 20")
        return [dict(row) for row in rows]
