"""The actions the LLM may ask for, and the code that really does them."""
import asyncio
import json
import os
import sqlite3
import time

from app import db

FUNCTIONS = {
    "create_booking": db.create_booking,
    "cancel_booking": db.cancel_booking,
}

# The menu we show the LLM. It never sees our Python code, only this.
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "create_booking",
            "description": "Book the restaurant table. Use only when the name, day and time are all known.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Who the booking is for"},
                    "day": {"type": "string", "description": "Date as YYYY-MM-DD"},
                    "time": {"type": "string", "description": "24-hour time as HH:MM"},
                },
                "required": ["name", "day", "time"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_booking",
            "description": "Cancel a booking by its number.",
            "parameters": {
                "type": "object",
                "properties": {
                    "booking_id": {"type": "integer", "description": "The booking number"},
                },
                "required": ["booking_id"],
            },
        },
    },
]


def _run_sync(name: str, arguments: str) -> dict:
    # Real booking systems are slow. This pretends ours is too.
    time.sleep(float(os.getenv("BOOKING_DELAY_S", "1.5")))
    try:
        return FUNCTIONS[name](**json.loads(arguments))
    except (KeyError, TypeError, ValueError) as exc:
        return {"ok": False, "error": f"Bad request: {exc}"}
    except sqlite3.Error as exc:
        return {"ok": False, "error": f"Database error: {exc}"}


async def run(name: str, arguments: str) -> dict:
    return await asyncio.to_thread(_run_sync, name, arguments)
