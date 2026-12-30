"""Cuts the LLM's stream of small text pieces into clauses worth speaking."""
import re
from collections.abc import AsyncIterator

CLAUSE_END = re.compile(r"(?<!Dr)(?<!Mr)(?<!Ms)(?<!Mrs)[.!?,;:]\s")
MIN_CHARS = 20


async def split_clauses(tokens: AsyncIterator[str]) -> AsyncIterator[str]:
    buffer = ""
    async for token in tokens:
        buffer += token
        while match := CLAUSE_END.search(buffer, MIN_CHARS):
            yield buffer[: match.end()].strip()
            buffer = buffer[match.end() :]
    if buffer.strip():
        yield buffer.strip()
