"""Stage 3: full-duplex loop. The server keeps listening while it speaks."""
import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import llm, stt, tts
from app.clauses import split_clauses
from app.session import Session, State, heard_text
from app.vad import FRAME_BYTES, PAUSE_MS, START_MS, TurnDetector

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("voice")

STATIC = Path(__file__).parent.parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    log.info("Loading Whisper (the first run downloads the model)...")
    stt.load_model()
    llm.create_client()
    log.info("Ready: http://localhost:8000")
    yield


app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/ping")
async def ping() -> dict:
    return {"ok": True}


@app.websocket("/ws")
async def voice_socket(ws: WebSocket) -> None:
    await ws.accept()
    session = Session(ws)
    detector = TurnDetector()
    log.info("Client connected")
    try:
        await session.set_state(State.LISTENING)
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                break
            if message.get("text"):
                await handle_browser_event(session, json.loads(message["text"]))
                continue
            frame = message.get("bytes") or b""
            if len(frame) != FRAME_BYTES:
                continue
            event = detector.process(frame)
            if event == "start":
                if session.state in (State.THINKING, State.SPEAKING):
                    await interrupt(session)
                await ws.send_json({"type": "speech_start"})
            elif event == "end":
                session.pending.append(detector.utterance())
                await ws.send_json({"type": "speech_end", "pause_ms": PAUSE_MS})
                await session.set_state(State.THINKING)
                session.turn = asyncio.create_task(run_turn_safely(session))
    except WebSocketDisconnect:
        pass
    finally:
        if session.turn:
            session.turn.cancel()
        log.info("Client disconnected")


async def interrupt(session: Session) -> None:
    session.interrupted_at = time.perf_counter()
    session.turn.cancel()
    await asyncio.wait([session.turn])
    await session.set_state(State.INTERRUPTED)
    await session.ws.send_json({"type": "flush"})


async def handle_browser_event(session: Session, event: dict) -> None:
    if event["type"] == "playback_done":
        if session.state in (State.THINKING, State.SPEAKING):
            if session.sent:
                session.history.append({"role": "assistant", "content": " ".join(session.sent)})
            await session.set_state(State.LISTENING)    

            

    elif event["type"] == "flushed":
        stop_ms = START_MS + round((time.perf_counter() - session.interrupted_at) * 1000)
        heard = heard_text(session.sent, event["clips"], event["fraction"])
        if heard:
            session.history.append({"role": "assistant", "content": heard})
        log.info("INTERRUPTED after %d ms, heard %r", stop_ms, heard)
        await session.ws.send_json({"type": "interrupted", "heard": heard, "stop_ms": stop_ms})
        if session.state == State.INTERRUPTED:
            await session.set_state(State.LISTENING)


async def run_turn_safely(session: Session) -> None:
    try:
        await run_turn(session)
    except Exception as exc:
        while isinstance(exc, ExceptionGroup):
            exc = exc.exceptions[0]
        if isinstance(exc, WebSocketDisconnect):
            return
        log.error("Turn failed", exc_info=exc)
        session.pending.clear()
        await session.ws.send_json({"type": "error", "message": f"{type(exc).__name__}: {exc}"})


async def run_turn(session: Session) -> None:
    ws = session.ws
    session.sent = []
    audio = np.concatenate(session.pending)
    t0 = time.perf_counter()
    text = await stt.transcribe(audio)
    t1 = time.perf_counter()
    session.pending.clear()
    if not text:
        await ws.send_json({"type": "empty"})
        return
    await ws.send_json({"type": "transcript", "text": text})

    session.history.append({"role": "user", "content": text})
    log.info("MEMORY SENT TO LLM %s", session.history)
    reply_parts: list[str] = []
    marks: dict[str, float] = {}

    async def tokens() -> AsyncIterator[str]:
        async for token in llm.stream_reply(session.history):
            reply_parts.append(token)
            await ws.send_json({"type": "reply_delta", "text": token})
            yield token

    async with asyncio.TaskGroup() as group:
        jobs: asyncio.Queue[tuple[str, asyncio.Task[bytes]] | None] = asyncio.Queue()
        group.create_task(send_in_order(session, jobs, marks))
        async for clause in split_clauses(tokens()):
            marks.setdefault("first_clause", time.perf_counter())
            jobs.put_nowait((clause, group.create_task(tts.synthesize(clause))))
        jobs.put_nowait(None)

    reply = "".join(reply_parts).strip()
    if not reply:
        raise RuntimeError("The LLM returned an empty reply")
    

    timings = {"audio_in": round(len(audio) / 16_000, 2), "stt": round(t1 - t0, 3)}
    if "first_audio" in marks:
        timings["llm"] = round(marks["first_clause"] - t1, 3)
        timings["tts"] = round(marks["first_audio"] - marks["first_clause"], 3)
        timings["ttfa"] = round(PAUSE_MS / 1000 + marks["first_audio"] - t0, 3)
    log.info("LATENCY %s", timings)
    await ws.send_json({"type": "done", "timings": timings})


async def send_in_order(session: Session, jobs: asyncio.Queue, marks: dict[str, float]) -> None:
    while (job := await jobs.get()) is not None:
        clause, task = job
        audio = await task
        if not audio:
            continue
        if "first_audio" not in marks:
            marks["first_audio"] = time.perf_counter()
            await session.set_state(State.SPEAKING)
        session.sent.append(clause)
        await session.ws.send_bytes(audio)
