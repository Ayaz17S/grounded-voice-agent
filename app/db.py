"""The booking book. This is the truth, whatever the agent says."""
import json
import os
import sqlite3
import time
from contextlib import closing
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
-- From when there was one table. Now several people can book the same time.
DROP INDEX IF EXISTS one_booking_per_slot;

-- What the owner changed on the owner page. It wins over the file in businesses/.
CREATE TABLE IF NOT EXISTS settings (
    business TEXT NOT NULL,
    key      TEXT NOT NULL,
    value    TEXT NOT NULL,
    PRIMARY KEY (business, key)
);

-- Who is logged in to the owner page.
CREATE TABLE IF NOT EXISTS logins (
    token_hash TEXT PRIMARY KEY,
    expires_at REAL NOT NULL
);
"""

# Columns added later. Bookings made before then get the default value.
NEW_COLUMNS = {
    "business": "TEXT NOT NULL DEFAULT 'restaurant'",
    "service": "TEXT NOT NULL DEFAULT 'table'",
    "unit": "TEXT NOT NULL DEFAULT 'Table 1'",
    "party": "INTEGER",
    "minutes": "INTEGER NOT NULL DEFAULT 90",
}


def connect() -> closing:
    """Open the database, and close it when the `with` block ends."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return closing(conn)


def create_tables() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(bookings)")}
        for column, kind in NEW_COLUMNS.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE bookings ADD COLUMN {column} {kind}")
        conn.commit()


def bookings_on(conn: sqlite3.Connection, business: str, day: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM bookings WHERE business = ? AND day = ? AND status = 'confirmed'",
        (business, day),
    ).fetchall()


def get_booking(conn: sqlite3.Connection, business: str, booking_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM bookings WHERE business = ? AND id = ? AND status = 'confirmed'",
        (business, booking_id),
    ).fetchone()


def insert_booking(conn: sqlite3.Connection, values: dict) -> int:
    columns = ", ".join(values)
    marks = ", ".join(f":{column}" for column in values)
    return conn.execute(f"INSERT INTO bookings ({columns}) VALUES ({marks})", values).lastrowid


def update_booking(conn: sqlite3.Connection, booking_id: int, values: dict) -> None:
    changes = ", ".join(f"{column} = :{column}" for column in values)
    conn.execute(f"UPDATE bookings SET {changes} WHERE id = :id", {**values, "id": booking_id})


def cancel_booking(business: str, booking_id: int) -> bool:
    """Returns False if there is no active booking with that number."""
    with connect() as conn:
        cursor = conn.execute(
            "UPDATE bookings SET status = 'cancelled' "
            "WHERE business = ? AND id = ? AND status = 'confirmed'",
            (business, booking_id),
        )
        conn.commit()
        return cursor.rowcount == 1


def list_bookings(business: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, name, day, time, service, unit, party, status FROM bookings "
            "WHERE business = ? ORDER BY id DESC LIMIT 20",
            (business,),
        )
        return [dict(row) for row in rows]


def bookings_from(business: str, day: str) -> list[dict]:
    """Every booking on this day or later, cancelled ones too. For the owner page."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, name, day, time, service, unit, party, minutes, status FROM bookings "
            "WHERE business = ? AND day >= ? ORDER BY day, time, id",
            (business, day),
        )
        return [dict(row) for row in rows]


# ---------- the owner's settings ----------

def load_setting(business: str, key: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE business = ? AND key = ?", (business, key)
        ).fetchone()
    return json.loads(row["value"]) if row else None


def save_setting(business: str, key: str, value: dict) -> None:
    with connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings VALUES (?, ?, ?)", (business, key, json.dumps(value)))
        conn.commit()


# ---------- who is logged in ----------

def add_login(token_hash: str, expires_at: float) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM logins WHERE expires_at < ?", (time.time(),))
        conn.execute("INSERT INTO logins VALUES (?, ?)", (token_hash, expires_at))
        conn.commit()


def is_logged_in(token_hash: str) -> bool:
    with connect() as conn:
        return conn.execute(
            "SELECT 1 FROM logins WHERE token_hash = ? AND expires_at > ?", (token_hash, time.time())
        ).fetchone() is not None


def remove_login(token_hash: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM logins WHERE token_hash = ?", (token_hash,))
        conn.commit()
