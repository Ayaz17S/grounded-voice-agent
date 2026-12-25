"""Tells Kafka what happened, without ever making the conversation wait."""
import asyncio
import json
import logging
import os
import time

from aiokafka import AIOKafkaProducer
from aiokafka.errors import KafkaError

TOPIC = "voice-events"
RETRY_S = 5

log = logging.getLogger("voice")


class EventLog:
    """Uses Kafka when KAFKA_SERVERS is set. Otherwise events are ignored."""

    def __init__(self) -> None:
        self._waiting: asyncio.Queue[dict] = asyncio.Queue(maxsize=1000)
        self._sender: asyncio.Task | None = None

    def start(self) -> None:
        if os.getenv("KAFKA_SERVERS"):
            self._sender = asyncio.create_task(self._send_forever())

    async def stop(self) -> None:
        if not self._sender:
            return
        try:
            await asyncio.wait_for(self._waiting.join(), timeout=5)
        except TimeoutError:
            log.warning("Stopped with %d events not sent", self._waiting.qsize())
        self._sender.cancel()
        await asyncio.wait([self._sender])

    def publish(self, event_type: str, session_id: str, **details) -> None:
        """Drop the event in the queue and return at once. There is no await here."""
        if not self._sender:
            return
        event = {"type": event_type, "session": session_id, "at": time.time(), **details}
        try:
            self._waiting.put_nowait(event)
        except asyncio.QueueFull:
            log.warning("Too many events waiting, dropped %s", event_type)

    async def _send_forever(self) -> None:
        while True:
            producer = AIOKafkaProducer(bootstrap_servers=os.environ["KAFKA_SERVERS"])
            try:
                await producer.start()
                log.info("Connected to Kafka")
                while True:
                    event = await self._waiting.get()
                    try:
                        await producer.send_and_wait(
                            TOPIC, json.dumps(event).encode(), key=event["session"].encode()
                        )
                    finally:
                        self._waiting.task_done()
            except (KafkaError, OSError) as exc:
                log.warning("Kafka problem, trying again in %ds: %s", RETRY_S, exc)
                await asyncio.sleep(RETRY_S)
            finally:
                await producer.stop()


events = EventLog()
