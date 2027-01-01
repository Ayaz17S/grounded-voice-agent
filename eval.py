"""Stage 5: a robot tester. It talks to the real server, then checks the database."""
import argparse
import asyncio
import io
import json
import os
import subprocess
import sys
import time
import urllib.request
import wave
from collections import deque
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import edge_tts
import numpy as np
from faster_whisper.audio import decode_audio
from websockets.asyncio.client import connect

ROOT = Path(__file__).parent
os.environ["BOOKINGS_DB"] = str(ROOT / "eval.db")  # must be set before importing db
os.environ["BUSINESS"] = "restaurant"  # the sentences below are about tables

from app import db  # noqa: E402
from app.business import get_business  # noqa: E402
from app.tts import BYTES_PER_SECOND  # noqa: E402

PORT = 8001
SCENARIO_DIR = ROOT / "scenarios"
SAMPLE_RATE = 16_000
FRAME_SAMPLES = 512
FRAME_S = FRAME_SAMPLES / SAMPLE_RATE  # 0.032 seconds
SILENCE = bytes(FRAME_SAMPLES * 2)
TIMEOUT_S = 60
db.create_tables()  # the business reads its opening hours from there
TOMORROW = (get_business().now().date() + timedelta(days=1)).isoformat()
BOOK = "Book a table for two for John tomorrow at 7 pm."


@dataclass
class Scenario:
    first: str  # what the user says
    expected: list[tuple[str, str]]  # active bookings we want at the end: (day, time)
    then: str | None = None  # said when the first reply has ended
    interruption: str | None = None  # said half a second after the agent starts speaking
    gap_at_s: float | None = None  # stop for a moment after this many seconds of `first`
    noise: str | None = None  # a sound file played at that moment, which must not interrupt


SCENARIOS = {
    "normal": Scenario(
        first=BOOK,
        then="Yes, please.",
        expected=[(TOMORROW, "19:00")],
    ),
    "correction": Scenario(
        first=BOOK,
        interruption="Actually, make it 8 pm instead.",
        then="Yes, please.",
        expected=[(TOMORROW, "20:00")],
    ),
    "short_stop": Scenario(
        first=BOOK,
        gap_at_s=0.64,  # between "Book a table" and "for two"
        then="Yes, please.",
        expected=[(TOMORROW, "19:00")],
    ),
    "no_yes": Scenario(
        first=BOOK,  # and then the user says nothing more
        expected=[],
    ),
    "side_talk": Scenario(
        first="Mum, what time is dinner?",
        expected=[],
    ),
    "sneeze": Scenario(
        first="Mum, what time is dinner?",
        noise="sneeze.wav",
        expected=[],
    ),
}


@dataclass
class Result:
    name: str
    passed: bool
    found: list[tuple[str, str]]
    first_sound_s: list[float] = field(default_factory=list)
    stop_ms: int | None = None
    checks: int = 0  # how many times the agent turned its voice down to check a sound
    error: str = ""


# ---------- recorded speech ----------

async def load_speech(text: str) -> list[bytes]:
    """Return the phrase as microphone frames. Records it first if there is no WAV yet."""
    file_name = "".join(c if c.isalnum() else "_" for c in text.lower()).strip("_") + ".wav"
    path = SCENARIO_DIR / file_name
    if not path.exists():
        SCENARIO_DIR.mkdir(exist_ok=True)
        await record_with_tts(text, path)
    return load_sound(path)


def load_sound(path: Path) -> list[bytes]:
    samples = decode_audio(str(path), sampling_rate=SAMPLE_RATE)
    loud = np.flatnonzero(np.abs(samples) > 0.01)
    samples = samples[loud[0] : loud[-1] + 1]  # cut the silence at both ends
    pcm = (samples * 32767).astype("<i2").tobytes()
    size = FRAME_SAMPLES * 2
    return [pcm[i : i + size].ljust(size, b"\0") for i in range(0, len(pcm), size)]


async def record_with_tts(text: str, path: Path) -> None:
    mp3 = bytearray()
    async for chunk in edge_tts.Communicate(text, "en-US-GuyNeural").stream():
        if chunk["type"] == "audio":
            mp3.extend(chunk["data"])
    samples = decode_audio(io.BytesIO(mp3), sampling_rate=SAMPLE_RATE)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes((samples * 32767).astype("<i2").tobytes())


# ---------- a pretend browser ----------

class FakeBrowser:
    """Does what index.html does, but with recorded speech and no speakers."""

    def __init__(self, ws) -> None:
        self.ws = ws
        self.to_say: deque[bytes] = deque()
        self.pieces: list[tuple[float, float]] = []  # when each piece of sound starts and ends
        self.quiet: asyncio.Task | None = None  # waits for the sound to end
        self.said_everything = asyncio.Event()
        self.heard_sound = asyncio.Event()
        self.finished = asyncio.Event()
        self.speech_started = 0.0
        self.speech_ended = 0.0
        self.first_sound_s: list[float] = []
        self.samples = 0  # how much of the agent's voice we got
        self.too_loud = 0  # samples at the loudest possible level, a sign of distortion
        self.stop_ms: int | None = None
        self.checks = 0
        self.error = ""

    async def say(self, frames: list[bytes]) -> None:
        self.said_everything.clear()
        self.heard_sound.clear()
        self.finished.clear()
        self.speech_started = time.perf_counter()
        self.to_say.extend(frames)
        await self.said_everything.wait()
        self.finished.clear()  # a reply to the first half of a sentence doesn't count

    async def microphone(self) -> None:
        """Send one frame every 32 ms, like a real mic. Silence when there's nothing to say."""
        next_frame = time.perf_counter()
        while True:
            if self.to_say:
                await self.ws.send(self.to_say.popleft())
                if not self.to_say:
                    self.speech_ended = time.perf_counter()
                    self.said_everything.set()
            else:
                await self.ws.send(SILENCE)
            next_frame += FRAME_S
            await asyncio.sleep(max(0, next_frame - time.perf_counter()))

    async def listen(self) -> None:
        async for message in self.ws:
            if isinstance(message, bytes):
                self.samples += len(message) // 2
                self.too_loud += int(np.sum(np.abs(np.frombuffer(message, "<i2") / 32768) > 0.99))
                if not self.heard_sound.is_set():
                    self.first_sound_s.append(time.perf_counter() - self.speech_ended)
                    self.heard_sound.set()
                start = max(time.perf_counter(), self.sound_ends())
                self.pieces.append((start, start + len(message) / BYTES_PER_SECOND))
                continue
            event = json.loads(message)
            if event["type"] == "speech_end":
                self.pieces.clear()
            elif event["type"] == "joined":
                self.stop_ms = None  # that was a pause in a sentence, not an interruption
            elif event["type"] == "transcript":
                print(f"    you said : {event['text']}")
            elif event["type"] == "tool":
                print(f"    tool     : {event['text']}")
            elif event["type"] == "hold":
                self.checks += 1
            elif event["type"] == "flush":
                await self.flush()
            elif event["type"] in ("done", "empty"):
                self.quiet = asyncio.create_task(self.wait_until_quiet())
            elif event["type"] == "error":
                self.error = event["message"]
                self.heard_sound.set()
                self.finished.set()

    def sound_ends(self) -> float:
        return self.pieces[-1][1] if self.pieces else 0.0

    async def wait_until_quiet(self) -> None:
        """Pretend to listen until the last piece of sound has played."""
        await asyncio.sleep(max(0, self.sound_ends() - time.perf_counter()))
        await self.ws.send(json.dumps({"type": "playback_done"}))
        self.finished.set()

    async def flush(self) -> None:
        now = time.perf_counter()
        self.stop_ms = round((now - self.speech_started) * 1000)
        if self.quiet:
            self.quiet.cancel()
        seconds = sum(max(0, min(now, end) - start) for start, end in self.pieces)
        self.pieces.clear()
        await self.ws.send(json.dumps({"type": "flushed", "seconds": seconds}))


# ---------- the database check ----------

def clear_bookings() -> None:
    with db.connect() as conn:
        conn.execute("DELETE FROM bookings")
        conn.commit()


def active_bookings() -> list[tuple[str, str]]:
    return sorted((row["day"], row["time"]) for row in db.list_bookings("restaurant") if row["status"] == "confirmed")


def matches(found: list[tuple[str, str]], expected: list[tuple[str, str]]) -> bool:
    return found == expected


# ---------- running the scenarios ----------

async def run_scenario(name: str, scenario: Scenario) -> Result:
    first = await load_speech(scenario.first)
    if scenario.gap_at_s:
        # Longer than the pause that ends a turn, so the server takes it as two turns.
        cut = round(scenario.gap_at_s / FRAME_S)
        first[cut:cut] = [SILENCE] * round(0.8 / FRAME_S)
    interruption = await load_speech(scenario.interruption) if scenario.interruption else None
    then = await load_speech(scenario.then) if scenario.then else None
    if scenario.noise:
        interruption = load_sound(SCENARIO_DIR / scenario.noise)

    async with connect(f"ws://127.0.0.1:{PORT}/ws", max_size=None, proxy=None) as ws:
        browser = FakeBrowser(ws)
        tasks = [asyncio.create_task(browser.microphone()), asyncio.create_task(browser.listen())]
        try:
            async with asyncio.timeout(TIMEOUT_S):
                await asyncio.sleep(0.5)
                await browser.say(first)
                if interruption:
                    await browser.heard_sound.wait()
                    await asyncio.sleep(0.5)
                    if scenario.noise:
                        browser.to_say.extend(interruption)
                    elif not browser.error:
                        await browser.say(interruption)
                await browser.finished.wait()
                if then and not browser.error:
                    await browser.say(then)
                    await browser.finished.wait()
        except TimeoutError:
            browser.error = f"no finished reply within {TIMEOUT_S} seconds"
        finally:
            for task in [*tasks, browser.quiet]:
                if task:
                    task.cancel()

    if scenario.noise and not browser.error:
        if browser.stop_ms is not None:
            browser.error = "the noise interrupted the agent"
        elif not browser.checks:
            browser.error = "the noise never reached the agent, so this tested nothing"

    if not browser.error and browser.too_loud > browser.samples * 0.01:
        browser.error = "the agent's voice is distorted"

    found = active_bookings()
    return Result(
        name=name,
        passed=not browser.error and matches(found, scenario.expected),
        found=found,
        first_sound_s=browser.first_sound_s,
        stop_ms=browser.stop_ms,
        checks=browser.checks,
        error=browser.error,
    )


def report(result: Result, scenario: Scenario) -> None:
    print(f"    first sound after : {', '.join(f'{s:.2f}s' for s in result.first_sound_s) or '-'}")
    if result.stop_ms is not None:
        print(f"    stopped after     : {result.stop_ms} ms")
    if result.checks:
        print(f"    checked a sound   : {result.checks} time(s)")
    print(f"    database expected : {scenario.expected or 'no bookings'}")
    print(f"    database found    : {result.found or 'no bookings'}")
    if result.error:
        print(f"    error             : {result.error}")
    print(f"    {'PASS' if result.passed else 'FAIL'}\n")


async def run_all(names: list[str], runs: int) -> list[Result]:
    results = []
    
    for run in range(1, runs + 1):
        for name in names:
            clear_bookings()
            print(f"[{name}] run {run} of {runs}")
            result = await run_scenario(name, SCENARIOS[name])
            report(result, SCENARIOS[name])
            results.append(result)
    return results


def print_summary(results: list[Result]) -> None:
    print("SUMMARY")
    print(f"  {'scenario':<12}{'passed':<9}{'first sound':<14}{'stopped after'}")
    for name in dict.fromkeys(result.name for result in results):
        group = [result for result in results if result.name == name]
        passed = f"{sum(result.passed for result in group)}/{len(group)}"
        sounds = [result.first_sound_s[0] for result in group if result.first_sound_s]
        stops = [result.stop_ms for result in group if result.stop_ms is not None]
        sound = f"{sum(sounds) / len(sounds):.2f}s" if sounds else "-"
        stop = f"{sum(stops) / len(stops):.0f} ms" if stops else "-"
        print(f"  {name:<12}{passed:<9}{sound:<14}{stop}")


# ---------- the test server ----------

def start_server(log_file) -> subprocess.Popen:
    """Start a second copy of the app on its own port, using the test database."""
    command = [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(PORT), "--no-access-log"]
    return subprocess.Popen(command, cwd=ROOT, stdout=log_file, stderr=subprocess.STDOUT)


def wait_until_ready(server: subprocess.Popen) -> None:
    for _ in range(120):
        if server.poll() is not None:
            sys.exit("The test server stopped. Look in eval_server.log for the reason.")
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/ping", timeout=1)
            return
        except OSError:
            time.sleep(0.5)
    sys.exit("The test server took too long to start. Look in eval_server.log.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Test the voice agent against the database.")
    parser.add_argument("names", nargs="*", metavar="scenario", help=f"any of: {', '.join(SCENARIOS)}")
    parser.add_argument("--runs", type=int, default=1, help="how many times to run each scenario")
    args = parser.parse_args()
    names = args.names or list(SCENARIOS)
    for name in names:
        if name not in SCENARIOS:
            parser.error(f"unknown scenario {name!r}, choose from: {', '.join(SCENARIOS)}")

    with open(ROOT / "eval_server.log", "w", encoding="utf-8") as log_file:
        server = start_server(log_file)
        try:
            print("Starting the test server...")
            wait_until_ready(server)
            results = asyncio.run(run_all(names, args.runs))
        finally:
            server.terminate()
            server.wait()
    print_summary(results)
    sys.exit(0 if all(result.passed for result in results) else 1)


if __name__ == "__main__":
    main()
