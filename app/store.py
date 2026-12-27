"""Keeps each conversation in Redis, so it survives a page reload or a server restart."""
import json
import os

from redis.asyncio import Redis

KEEP_SECONDS = 60 * 60  # forget a conversation after an hour without changes


class Store:
    """Uses Redis when REDIS_URL is set. Otherwise it saves nothing, as in Stage 5."""

    def __init__(self) -> None:
        self._redis: Redis | None = None

    async def connect(self) -> None:
        url = os.getenv("REDIS_URL")
        if url:
            self._redis = Redis.from_url(url, decode_responses=True)
            await self._redis.ping()

    async def close(self) -> None:
        if self._redis:
            await self._redis.aclose()

    async def load_history(self, session_id: str) -> list[dict]:
        if not self._redis:
            return []
        rows = await self._redis.lrange(f"history:{session_id}", 0, -1)
        return [json.loads(row) for row in rows]

    async def add_messages(self, session_id: str, messages: list[dict]) -> None:
        if not self._redis:
            return
        key = f"history:{session_id}"
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.rpush(key, *[json.dumps(message) for message in messages])
            pipe.expire(key, KEEP_SECONDS)
            await pipe.execute()

    async def remove_message(self, session_id: str, message: dict) -> None:
        """Remove the newest copy of this message."""
        if self._redis:
            await self._redis.lrem(f"history:{session_id}", -1, json.dumps(message))

    async def save_state(self, session_id: str, state: str) -> None:
        if self._redis:
            await self._redis.set(f"state:{session_id}", state, ex=KEEP_SECONDS)


store = Store()
