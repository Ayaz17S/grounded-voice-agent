"""The server: one WebSocket per conversation, from microphone to spoken reply."""
import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
from dotenv import load_dotenv
from fastapi import FastAPI, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app import db, llm, metrics, stt, tools, tts
from app.clauses import split_clauses
from app.events import events
from app.session import Session, State, heard_text
from app.store import store
from app.vad import FRAME_BYTES, PAUSE_MS, START_MS, TurnDetector

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("voice")

STATIC = Path(__file__).parent.parent / "static"
FILLER_AFTER_S = 0.5  # if a booking takes longer than this, say something
MAX_TOOL_ROUNDS = 4  # stops the LLM from calling tools forever


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await store.connect()
    events.start()
    log.info("Loading Whisper (the first run downloads the model)...")
    stt.load_model()
    llm.create_client()
    db.create_tables()
    tts.open_connector()
    try:
        await tts.prepare_filler()
    except Exception as exc:
        log.warning("No filler phrase, the voice service failed: %s", exc)
    log.info("Ready: http://localhost:8000")
    yield
    await tts.close_connector()
    await events.stop()
    await store.close()


app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/ping")
async def ping() -> dict:
    return {"ok": True}


@app.get("/bookings")
async def bookings() -> list[dict]:
    return await asyncio.to_thread(db.list_bookings)


@app.get("/metrics")
async def metrics_page() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.websocket("/ws")
async def voice_socket(ws: WebSocket, session_id: str | None = None) -> None:
    await ws.accept()
    session = Session(ws, id=session_id or str(uuid.uuid4()))
    session.history = await store.load_history(session.id)
    detector = TurnDetector()
    log.info("Client connected")
    try:
        if session.history:
            await ws.send_json({"type": "restored", "messages": len(session.history)})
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
                session.early_text = None
                session.warm_up = asyncio.gather(llm.warm_up(), tts.warm_up())
                if session.state in (State.THINKING, State.SPEAKING):
                    await interrupt(session)
                await ws.send_json({"type": "speech_start"})
            elif event == "pause":
                # Don't waste the rest of the pause: turn the speech into text now.
                # If the user goes on talking, this text is thrown away.
                audio = np.concatenate([*session.pending, detector.utterance()])
                session.early_text = asyncio.create_task(stt.transcribe(audio))
            elif event == "resume":
                session.early_text = None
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
    session.was_interrupted = True
    session.turn.cancel()
    await asyncio.wait([session.turn])
    await session.set_state(State.INTERRUPTED)
    await session.ws.send_json({"type": "flush"})


async def handle_browser_event(session: Session, event: dict) -> None:
    if event["type"] == "playback_done":
        if session.state in (State.THINKING, State.SPEAKING):
            if session.sent:
                reply = " ".join(clip.text for clip in session.sent)
                await session.remember({"role": "assistant", "content": reply})
            await session.set_state(State.LISTENING)

    elif event["type"] == "flushed":
        stop_ms = START_MS + round((time.perf_counter() - session.interrupted_at) * 1000)
        heard = heard_text(session.sent, event["seconds"])
        if heard:
            await session.remember({"role": "assistant", "content": heard})
        events.publish("turn.interrupted", session.id, stop_ms=stop_ms)
        metrics.STOP.observe(stop_ms*0.001)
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
        metrics.TURNS.labels("error").inc()
        session.pending.clear()
        await session.ws.send_json({"type": "error", "message": f"{type(exc).__name__}: {exc}"})


async def run_turn(session: Session) -> None:
    ws = session.ws
    session.sent = []
    kind = "after_interruption" if session.was_interrupted else "undisturbed"
    session.was_interrupted = False
    events.publish("turn.started", session.id)
    audio = np.concatenate(session.pending)
    early_text, session.early_text = session.early_text, None
    t0 = time.perf_counter()
    text = await (early_text or stt.transcribe(audio))
    t1 = time.perf_counter()
    session.pending.clear()
    if not text:
        metrics.TURNS.labels("empty").inc()
        await ws.send_json({"type": "empty"})
        return
    await ws.send_json({"type": "transcript", "text": text})

    if session.tool:
        await asyncio.wait([session.tool])  # a booking may still be finishing
    await session.remember({"role": "user", "content": text})
    log.info("MEMORY SENT TO LLM %s", session.history)
    reply_parts: list[str] = []
    marks: dict[str, float] = {}
    jobs: asyncio.Queue[tts.Clip | None] = asyncio.Queue()

    def say_filler() -> None:
        marks.setdefault("first_clause", time.perf_counter())
        jobs.put_nowait(tts.filler())

    async def tokens() -> AsyncIterator[str]:
        for _ in range(MAX_TOOL_ROUNDS):
            calls: list[llm.ToolCall] = []
            async for item in llm.stream_reply(session.history):
                if isinstance(item, llm.ToolCall):
                    calls.append(item)
                    continue
                reply_parts.append(item)
                await ws.send_json({"type": "reply_delta", "text": item})
                yield item
            if not calls:
                return
            for call in calls:
                await use_tool(session, call, say_filler)
            yield " "

    async with asyncio.TaskGroup() as group:
        group.create_task(send_in_order(session, jobs, marks))
        async for clause in split_clauses(tokens()):
            marks.setdefault("first_clause", time.perf_counter())
            clip = tts.Clip(clause)
            group.create_task(clip.record())
            jobs.put_nowait(clip)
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
    events.publish("latency.recorded", session.id, **timings)
    record_metrics(kind, timings, whole_turn=time.perf_counter() - t0)
    await ws.send_json({"type": "done", "timings": timings})


def record_metrics(kind: str, timings: dict[str, float], whole_turn: float) -> None:
    metrics.TURNS.labels("ok").inc()
    metrics.STEP.labels("whole_turn").observe(whole_turn)
    metrics.STEP.labels("listen").observe(timings["stt"])
    if "ttfa" in timings:
        metrics.STEP.labels("think").observe(timings["llm"])
        metrics.STEP.labels("speak").observe(timings["tts"])
        metrics.FIRST_SOUND.labels(kind).observe(timings["ttfa"])


async def use_tool(session: Session, call: llm.ToolCall, say_filler: Callable[[], None]) -> None:
    """Run one tool. If it is slow, say something so the user isn't left waiting."""
    log.info("TOOL START %s %s", call.name, call.arguments)
    await session.ws.send_json({"type": "tool", "text": f"{call.name} {call.arguments}"})
    session.tool = asyncio.create_task(run_and_remember(session, call))
    try:
        await asyncio.wait_for(asyncio.shield(session.tool), timeout=FILLER_AFTER_S)
    except TimeoutError:
        say_filler()
        await asyncio.shield(session.tool)
    await session.ws.send_json({"type": "tool", "text": f"result {session.history[-1]['content']}"})


async def run_and_remember(session: Session, call: llm.ToolCall) -> None:
    """Do the work, then write the request and its result into the history together."""
    started = time.perf_counter()
    result = await tools.run(call.name, call.arguments)
    seconds = round(time.perf_counter() - started, 3)
    events.publish("tool.executed", session.id, tool=call.name, ok=result["ok"], seconds=seconds)
    metrics.STEP.labels("tool").observe(seconds)
    log.info("TOOL RESULT %s", result)
    function = {"name": call.name, "arguments": call.arguments}
    await session.remember(
        {"role": "assistant", "tool_calls": [{"id": call.id, "type": "function", "function": function}]},
        {"role": "tool", "tool_call_id": call.id, "content": json.dumps(result)},
    )


async def send_in_order(session: Session, jobs: asyncio.Queue, marks: dict[str, float]) -> None:
    while (clip := await jobs.get()) is not None:
        async for piece in clip.pieces():
            if "first_audio" not in marks:
                marks["first_audio"] = time.perf_counter()
                await session.set_state(State.SPEAKING)
            if clip not in session.sent:
                session.sent.append(clip)
            await session.ws.send_bytes(piece)
