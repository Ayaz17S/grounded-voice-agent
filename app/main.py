"""Stage 2: hands-free loop. Audio streams in, and speech streams out."""
import asyncio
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
from app.vad import FRAME_BYTES, PAUSE_MS, TurnDetector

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
    history: list[dict] = []
    detector = TurnDetector()
    log.info("Client connected")
    try:
        while True:
            frame = await ws.receive_bytes()
            if len(frame) != FRAME_BYTES:
                continue
            event = detector.process(frame)
            if event == "start":
                await ws.send_json({"type": "speech_start"})
            elif event == "end":
                await ws.send_json({"type": "speech_end", "pause_ms": PAUSE_MS})
                await run_turn_safely(ws, detector.utterance(), history)
    except WebSocketDisconnect:
        log.info("Client disconnected")


async def run_turn_safely(ws: WebSocket, audio: np.ndarray, history: list[dict]) -> None:
    try:
        await run_turn(ws, audio, history)
    except Exception as exc:
        while isinstance(exc, ExceptionGroup):
            exc = exc.exceptions[0]
        if isinstance(exc, WebSocketDisconnect):
            raise exc
        log.error("Turn failed", exc_info=exc)
        await ws.send_json({"type": "error", "message": f"{type(exc).__name__}: {exc}"})


async def run_turn(ws: WebSocket, audio: np.ndarray, history: list[dict]) -> None:
    t0 = time.perf_counter()
    text = await stt.transcribe(audio)
    t1 = time.perf_counter()
    if not text:
        await ws.send_json({"type": "empty"})
        return
    await ws.send_json({"type": "transcript", "text": text})

    messages = [*history, {"role": "user", "content": text}]
    reply_parts: list[str] = []
    marks: dict[str, float] = {}

    async def tokens() -> AsyncIterator[str]:
        async for token in llm.stream_reply(messages):
            reply_parts.append(token)
            await ws.send_json({"type": "reply_delta", "text": token})
            yield token

    async with asyncio.TaskGroup() as group:
        jobs: asyncio.Queue[asyncio.Task[bytes] | None] = asyncio.Queue()
        group.create_task(send_in_order(ws, jobs, marks))
        async for clause in split_clauses(tokens()):
            marks.setdefault("first_clause", time.perf_counter())
            log.info("CLAUSE %r", clause)
            jobs.put_nowait(group.create_task(tts.synthesize(clause)))
        jobs.put_nowait(None)

    reply = "".join(reply_parts).strip()
    if not reply:
        raise RuntimeError("The LLM returned an empty reply")
    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": reply})

    timings = {"audio_in": round(len(audio) / 16_000, 2), "stt": round(t1 - t0, 3)}
    if "first_audio" in marks:
        timings["llm"] = round(marks["first_clause"] - t1, 3)
        timings["tts"] = round(marks["first_audio"] - marks["first_clause"], 3)
        timings["ttfa"] = round(PAUSE_MS / 1000 + marks["first_audio"] - t0, 3)
    log.info("LATENCY %s", timings)
    await ws.send_json({"type": "done", "timings": timings})


async def send_in_order(ws: WebSocket, jobs: asyncio.Queue, marks: dict[str, float]) -> None:
    while (job := await jobs.get()) is not None:
        audio = await job
        if audio:
            marks.setdefault("first_audio", time.perf_counter())
            await ws.send_bytes(audio)
