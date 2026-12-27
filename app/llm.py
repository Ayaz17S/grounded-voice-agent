"""Brain: a frozen LLM behind an API. We only ever change what we send it."""
import logging
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date

import httpx2
from openai import AsyncOpenAI, DefaultAsyncHttpx2Client

from app.tools import TOOLS

SYSTEM_PROMPT = (
    "You are a friendly voice assistant. Your reply will be read aloud, so "
    "answer in one or two short sentences of plain text, unless the user asks "
    "for something longer. Do not use markdown, lists or emojis. "
    "You also take bookings for a small restaurant that has one table. "
    "To book, you need a name, a day and a time. Ask for whatever is missing "
    "and never guess it. Say that a booking was made or cancelled only when "
    "the tool result says ok is true. If it says false, explain why. "
    "Always tell the user their booking number. "
    "When the user changes the day or time of a booking they already have, "
    "make the new booking first. If ok is true, you must also cancel the old "
    "booking, so that only one is left."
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


async def stream_reply(history: list[dict]) -> AsyncIterator[str | ToolCall]:
    today = f"Today is {date.today():%A, %Y-%m-%d}."
    model = os.getenv("LLM_MODEL", "openai/gpt-oss-20b")
    stream = await _client.chat.completions.create(
        model=model,
        messages=[{"role": "system", "content": f"{SYSTEM_PROMPT} {today}"}, *history],
        tools=TOOLS,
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
