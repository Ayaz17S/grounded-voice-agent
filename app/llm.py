"""Brain: a frozen LLM behind an API. We only ever change what we send it."""
import os
from collections.abc import AsyncIterator

from openai import AsyncOpenAI

SYSTEM_PROMPT = (
    "You are a friendly voice assistant. Your reply will be read aloud, so "
    "answer in one or two short sentences of plain text, unless the user asks "
    "for something longer. Do not use markdown, lists or emojis."
)

_client: AsyncOpenAI | None = None


def create_client() -> None:
    global _client
    _client = AsyncOpenAI(
        api_key=os.environ["LLM_API_KEY"],
        base_url=os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1"),
        timeout=30,
    )


async def stream_reply(history: list[dict]) -> AsyncIterator[str]:
    stream = await _client.chat.completions.create(
        model=os.getenv("LLM_MODEL", "openai/gpt-oss-20b"),
        messages=[{"role": "system", "content": SYSTEM_PROMPT}, *history],
        stream=True,
    )
    async for chunk in stream:
        if chunk.choices and chunk.choices[0].delta.content:
            yield chunk.choices[0].delta.content
