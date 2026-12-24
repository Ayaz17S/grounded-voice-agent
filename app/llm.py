"""Brain: a frozen LLM behind an API. We only ever change what we send it."""
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date

from openai import AsyncOpenAI

from app.tools import TOOLS

SYSTEM_PROMPT = (
    "You are a friendly voice assistant. Your reply will be read aloud, so "
    "answer in one or two short sentences of plain text, unless the user asks "
    "for something longer. Do not use markdown, lists or emojis. "
    "You also take bookings for a small restaurant that has one table. "
    "To book, you need a name, a day and a time. Ask for whatever is missing "
    "and never guess it. Say that a booking was made or cancelled only when "
    "the tool result says ok is true. If it says false, explain why. "
    "Always tell the user their booking number."
)

_client: AsyncOpenAI | None = None


@dataclass
class ToolCall:
    """The LLM asking us to run one of our functions."""

    id: str = ""
    name: str = ""
    arguments: str = ""


def create_client() -> None:
    global _client
    _client = AsyncOpenAI(
        api_key=os.environ["LLM_API_KEY"],
        base_url=os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1"),
        timeout=30,
    )


async def stream_reply(history: list[dict]) -> AsyncIterator[str | ToolCall]:
    today = f"Today is {date.today():%A, %Y-%m-%d}."
    stream = await _client.chat.completions.create(
        model=os.getenv("LLM_MODEL", "openai/gpt-oss-20b"),
        messages=[{"role": "system", "content": f"{SYSTEM_PROMPT} {today}"}, *history],
        tools=TOOLS,
        stream=True,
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
