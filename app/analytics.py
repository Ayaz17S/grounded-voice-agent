"""A separate program that reads the events and keeps simple statistics."""
import asyncio
import json
import os
import time

from aiokafka import AIOKafkaConsumer

from app.events import TOPIC


async def main() -> None:
    consumer = AIOKafkaConsumer(
        TOPIC,
        bootstrap_servers=os.environ["KAFKA_SERVERS"],
        auto_offset_reset="earliest",  # with no bookmark, begin at the oldest event
        group_id = "analytics"
    )
    await consumer.start()
    print("Waiting for events...")
    turns = interruptions = tools = 0
    first_sounds: list[float] = []
    try:
        async for message in consumer:
            event = json.loads(message.value)
            details = {k: v for k, v in event.items() if k not in ("type", "session", "at")}
            when = time.strftime("%H:%M:%S", time.gmtime(event["at"]))
            print(f"{when} UTC  {event['type']:<17} {details}")

            turns += event["type"] == "turn.started"
            interruptions += event["type"] == "turn.interrupted"
            tools += event["type"] == "tool.executed"
            if event["type"] == "latency.recorded" and "ttfa" in event:
                first_sounds.append(event["ttfa"])
                average = sum(first_sounds) / len(first_sounds)
                print(
                    f"    so far: {turns} turns, {interruptions} interruptions, "
                    f"{tools} tools, average first sound {average:.2f}s"
                )
    finally:
        await consumer.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Stopped.")
