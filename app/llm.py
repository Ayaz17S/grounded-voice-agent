"""Brain: a frozen LLM behind an API. We only ever change what we send it."""
import logging
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta

import httpx2
from openai import APIError, AsyncOpenAI, DefaultAsyncHttpx2Client

from app.business import get_business, to_time
from app.tools import menu

RULES = (
    "Your reply will be read aloud, so answer in one or two short sentences of plain "
    "text. Do not use markdown, lists or emojis. "
    "You take bookings. Ask for whatever is missing and never guess it. "
    "When someone asks what is free, use find_free_times. Offer only the times in "
    "offer_these, and mention also_free only if they ask for more. If they name a "
    "time that is not in the list, call find_free_times again with that time, to get the "
    "nearest ones. Say at most three times in one reply. Never name a free time that did not "
    "come from a tool. "
    "Once you know everything a booking needs, call prepare_booking at once, without "
    "writing anything. It checks if the time is free, so don't use find_free_times first. "
    "It also reads the details to the customer and asks if they are right, so never do "
    "that yourself. If they say yes, call save_booking. If they "
    "correct something, call prepare_change with only what is different. "
    "A booking is made only when save_booking says it is saved. "
    "To change a saved booking, call prepare_change, then save_booking after a yes. "
    "If a tool result says ok is false, explain why in plain words."
)

log = logging.getLogger("voice")
_client: AsyncOpenAI | None = None
_http: httpx2.AsyncClient | None = None


@dataclass
class ToolCall:
    """The LLM asking us to run one of our functions."""

    id: str = ""
    name: str = ""
    arguments: str = ""


def create_client() -> None:
    global _client, _http
    # Keep the connection open between turns. By default it closes after 5 seconds,
    # and the next turn has to wait while a new one is set up.
    _http = DefaultAsyncHttpx2Client(limits=httpx2.Limits(keepalive_expiry=300))
    _client = AsyncOpenAI(
        api_key=os.environ["LLM_API_KEY"],
        base_url=os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1"),
        timeout=30,
        http_client=_http,
    )


async def warm_up() -> None:
    """Connect to the LLM while the user is still talking.

    This asks the LLM nothing and sends no API key. It only leaves an open
    connection behind for the real request.
    """
    try:
        await _http.get(str(_client.base_url), timeout=5)
    except httpx2.HTTPError as exc:
        log.warning("Could not connect to the LLM early: %r", exc)


def thinking_options(model: str) -> dict:
    """gpt-oss models think silently before they answer. "low" keeps that short."""
    return {"reasoning_effort": "low"} if "gpt-oss" in model else {}


def opening_hours() -> str:
    """Such as "monday 10:00-13:00 and 17:00-20:00, saturday 10:00-13:00"."""
    days = []
    for weekday, periods in get_business().hours.items():
        times = " and ".join(f"{to_time(opens)}-{to_time(closes)}" for opens, closes in periods)
        days.append(f"{weekday} {times or 'closed'}")
    return ", ".join(days)


def days_off() -> str:
    """The coming days off, or "" if there are none."""
    business = get_business()
    days = [f"{day:%A %Y-%m-%d}" for day in business.closed if day >= business.now().date()]
    return f"Closed all day on: {', '.join(days)}. " if days else ""


def system_prompt() -> str:
    business = get_business()
    now = business.now()
    # Working out "next Friday" is a common mistake for a small model, so give it the dates.
    days = ", ".join(f"{now + timedelta(days=n):%A %Y-%m-%d}" for n in range(1, 8))
    return (
        f"You are the friendly voice receptionist of {business.name}, {business.about}. "
        f"{RULES} {business.notes} "
        f"Opening hours: {opening_hours()}. {days_off()}If a customer says a time without am or pm, "
        "take the one that is inside the opening hours. "
        f"Today is {now:%A %Y-%m-%d} and the time is {now:%H:%M}. The next days are {days}."
    )


async def stream_reply(history: list[dict]) -> AsyncIterator[str | ToolCall]:
    """Ask the LLM. If it writes a tool call that the service rejects, ask once more."""
    started = False
    try:
        async for item in _ask(history):
            started = True
            yield item
    except APIError as exc:
        if started or exc.code != "tool_use_failed":
            raise
        log.warning("The LLM wrote a broken tool call, asking again: %s", exc)
        async for item in _ask(history):
            yield item


async def _ask(history: list[dict]) -> AsyncIterator[str | ToolCall]:
    model = os.getenv("LLM_MODEL", "openai/gpt-oss-20b")
    stream = await _client.chat.completions.create(
        model=model,
        messages=[{"role": "system", "content": system_prompt()}, *history],
        tools=menu(),
        stream=True,
        **thinking_options(model),
    )
    calls: dict[int, ToolCall] = {}
    async for chunk in stream:
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta
        if delta.content:
            yield delta.content
        for part in delta.tool_calls or []:
            call = calls.setdefault(part.index, ToolCall())
            call.id = part.id or call.id
            call.name = part.function.name or call.name
            call.arguments += part.function.arguments or ""
    for call in calls.values():
        yield call
