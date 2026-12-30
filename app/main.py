"""The server: one WebSocket per conversation, from microphone to spoken reply."""
import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

import numpy as np
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app import bookings, db, llm, metrics, stt, tools, tts
from app.business import get_business
from app.clauses import split_clauses
from app.events import events
from app.session import Session, State, heard_text
from app.store import store
from app.vad import FRAME_BYTES, PAUSE_MS, SAMPLE_RATE, START_MS, TurnDetector

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("voice")

STATIC = Path(__file__).parent.parent / "static"
FILLER_AFTER_S = 0.5  # if a booking takes longer than this, say something
JOIN_WITHIN_S = 1.5  # speech this soon after an unclear part belongs to the same sentence
MAX_TOOL_ROUNDS = 4  # stops the LLM from calling tools forever


@asynccontextmanager
async def lifespan(_app: FastAPI):
    log.info("Working for: %s", get_business().name)  # stops here if its settings are wrong
    await store.connect()
    events.start()
    log.info("Loading Whisper (the first run downloads the model)...")
    stt.load_model()
    llm.create_client()
    db.create_tables()
    tts.open_connector()
    try:
        await tts.prepare_phrases()
    except Exception as exc:
        log.warning("Some fixed phrases are missing, the voice service failed: %s", exc)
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


@app.get("/business")
async def business_page() -> dict:
    """What the page needs to know to show itself for this business."""
    business = get_business()
    return {
        "name": business.name,
        **business.page,
        "services": list(business.services),
        "largest_party": business.largest_party,
        "today": business.now().date().isoformat(),
    }


@app.get("/free-times")
async def free_times(day: date, service: str, party: int | None = None) -> list[dict]:
    wish = bookings.Wish(day=day, service=service, party=party)
    try:
        return await asyncio.to_thread(bookings.day_overview, wish)
    except bookings.NotPossible as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/bookings")
async def saved_bookings() -> list[dict]:
    return await asyncio.to_thread(db.list_bookings, get_business().key)


@app.get("/metrics")
async def metrics_page() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.websocket("/ws")
async def voice_socket(ws: WebSocket, session_id: str | None = None) -> None:
    await ws.accept()
    # The business is part of the id, so a clinic never picks up a restaurant conversation.
    session = Session(ws, id=f"{get_business().key}:{session_id or uuid.uuid4()}")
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
                session.sure = False
                session.warm_up = asyncio.gather(llm.warm_up(), tts.warm_up())
                if session.state in (State.THINKING, State.SPEAKING):
                    await hold(session)  # turn the voice down now, decide in a moment
                await ws.send_json({"type": "speech_start"})
            elif event == "sure":
                session.sure = True
                if session.held and not session.voice.is_far(detector.utterance()):
                    await interrupt(session)
            elif event == "unsure" and session.held:
                start_transcribing(session, detector.utterance())
                if not await was_speech(session, detector.utterance()):
                    detector.reset()
                session.early_text = None  # it only covers the start of the speech
            elif event == "pause":
                # Don't waste the rest of the pause: turn the speech into text now.
                # If the user goes on talking, this text is thrown away.
                start_transcribing(session, detector.utterance())
            elif event == "resume":
                session.early_text = None
            elif event == "end":
                if not session.early_text:
                    start_transcribing(session, detector.utterance())
                if session.held and not await was_speech(session, detector.utterance()):
                    continue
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


def start_transcribing(session: Session, audio: np.ndarray) -> None:
    """Start turning speech into text, together with any earlier part of the sentence."""
    # While we check a sound, only that sound matters.
    earlier = [] if session.held else session.pending
    session.early_parts = len(earlier)
    session.early_text = asyncio.create_task(stt.transcribe(np.concatenate([*earlier, audio])))


async def hold(session: Session) -> None:
    """Turn the agent's voice down. It keeps talking until we know it was interrupted."""
    session.held = True
    session.held_at = time.perf_counter()
    await session.ws.send_json({"type": "hold"})


async def was_speech(session: Session, audio: np.ndarray) -> bool:
    """The agent heard a sound while talking. Interrupt if it was the user, else carry on."""
    heard = await session.early_text
    far = session.voice.is_far(audio)
    if heard.believable(session.sure) and not far:
        await interrupt(session)
        return True
    log.info("FALSE ALARM (%s), the agent carries on", "far away" if far else "unclear")
    if far:
        session.voice.ignore()
    metrics.FALSE_ALARMS.inc()
    session.held = False
    session.early_text = None
    await session.ws.send_json({"type": "carry_on"})
    await session.set_state(session.state)  # puts the page's status line back
    return False


async def interrupt(session: Session) -> None:
    session.held = False
    if session.state not in (State.THINKING, State.SPEAKING):
        # The reply had just ended when the sound came, so there is nothing to cut off.
        await session.ws.send_json({"type": "carry_on"})
        return
    session.was_interrupted = True
    session.flushed.clear()  # the next turn waits until we know what the user heard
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
                session.desk.customer_heard(reply)
            await session.set_state(State.LISTENING)

    elif event["type"] == "flushed":
        stop_ms = START_MS + round((time.perf_counter() - session.held_at) * 1000)
        heard = heard_text(session.sent, event["seconds"])
        if heard:
            await session.remember({"role": "assistant", "content": heard})
            session.desk.customer_heard(heard)
        elif await session.join_with_last_turn():
            log.info("JOINED with the last turn, because no reply was heard yet")
            events.publish("turn.joined", session.id)
            session.flushed.set()
            await session.ws.send_json({"type": "joined"})
            if session.state == State.INTERRUPTED:
                await session.set_state(State.LISTENING)
            return
        events.publish("turn.interrupted", session.id, stop_ms=stop_ms)
        metrics.STOP.observe(stop_ms*0.001)
        log.info("INTERRUPTED after %d ms, heard %r", stop_ms, heard)
        session.flushed.set()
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
    latest = session.pending[-1]
    sure = session.sure
    # An interruption has already passed this check.
    far = not session.was_interrupted and session.voice.is_far(latest)
    if session.was_interrupted:
        await session.flushed.wait()
    began_at = time.perf_counter() - len(latest) / SAMPLE_RATE
    if began_at - session.unclear_at < JOIN_WITHIN_S and await session.join_with_last_turn():
        log.info("JOINED with the part before it, which was unclear")
    session.unclear_at = 0.0
    session.sent = []
    session.asked = []
    session.question = None
    kind = "after_interruption" if session.was_interrupted else "undisturbed"
    session.was_interrupted = False
    events.publish("turn.started", session.id)
    audio = np.concatenate(session.pending)
    early_text, session.early_text = session.early_text, None
    if session.early_parts != len(session.pending) - 1:
        early_text = None  # an earlier part of the sentence was added since
    t0 = time.perf_counter()
    heard = await (early_text or stt.transcribe(audio))
    t1 = time.perf_counter()
    recordings = session.pending.copy()
    session.pending.clear()
    if far or not heard.believable(sure):
        # Whisper makes up words for noise, so words it doubts are not worth answering.
        log.info("IGNORED %r (%s)", heard.text, "far away" if far else "unclear")
        if far:
            session.voice.ignore()
        metrics.TURNS.labels("empty").inc()
        if kind == "after_interruption" and not far:
            session.asked = recordings
            await ask_again(session)
            return
        if sure and not far:
            session.asked = recordings
            session.unclear_at = time.perf_counter()
        await ws.send_json({"type": "empty", "reason": "far" if far else "unclear"})
        return
    session.voice.accept(latest)
    text = heard.text
    await ws.send_json({"type": "transcript", "text": text})

    if session.tool:
        await asyncio.wait([session.tool])  # a booking may still be finishing
    session.asked = recordings
    session.question = {"role": "user", "content": text}
    await session.remember(session.question)
    log.info("MEMORY SENT TO LLM %s", session.history)
    reply_parts: list[str] = []
    marks: dict[str, float] = {}
    jobs: asyncio.Queue[tts.Clip | None] = asyncio.Queue()

    def say_filler() -> None:
        marks.setdefault("first_clause", time.perf_counter())
        jobs.put_nowait(tts.ready_clip(tts.FILLER))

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
            if reply_parts:
                yield " "
            for call in calls:
                if words := await use_tool(session, call, say_filler):
                    # The code has decided what to say, so the LLM isn't asked again.
                    words = f" {words}" if reply_parts else words
                    reply_parts.append(words)
                    await ws.send_json({"type": "reply_delta", "text": words})
                    yield words
                    return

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


async def ask_again(session: Session) -> None:
    """The user cut off our reply, but we couldn't understand why. Don't just go silent."""
    await session.ws.send_json({"type": "reply_delta", "text": tts.SAY_AGAIN})
    jobs: asyncio.Queue[tts.Clip | None] = asyncio.Queue()
    jobs.put_nowait(tts.ready_clip(tts.SAY_AGAIN))
    jobs.put_nowait(None)
    await send_in_order(session, jobs, {})
    await session.ws.send_json({"type": "empty", "reason": "asked_again"})


def record_metrics(kind: str, timings: dict[str, float], whole_turn: float) -> None:
    metrics.TURNS.labels("ok").inc()
    metrics.STEP.labels("whole_turn").observe(whole_turn)
    metrics.STEP.labels("listen").observe(timings["stt"])
    if "ttfa" in timings:
        metrics.STEP.labels("think").observe(timings["llm"])
        metrics.STEP.labels("speak").observe(timings["tts"])
        metrics.FIRST_SOUND.labels(kind).observe(timings["ttfa"])


async def use_tool(session: Session, call: llm.ToolCall, say_filler: Callable[[], None]) -> str:
    """Run one tool. If it is slow, say something so the user isn't left waiting.

    Returns the words to read out, or "" if the LLM should decide what to say.
    """
    log.info("TOOL START %s %s", call.name, call.arguments)
    await session.ws.send_json({"type": "tool", "text": f"{call.name} {call.arguments}"})
    session.tool = asyncio.create_task(run_and_remember(session, call))
    try:
        await asyncio.wait_for(asyncio.shield(session.tool), timeout=FILLER_AFTER_S)
    except TimeoutError:
        say_filler()
        await asyncio.shield(session.tool)
    await session.ws.send_json({"type": "tool", "text": f"result {session.history[-1]['content']}"})
    return session.tool.result()


async def run_and_remember(session: Session, call: llm.ToolCall) -> str:
    """Do the work, then write the request and its result into the history together."""
    started = time.perf_counter()
    result = await tools.run(session.desk, call.name, call.arguments)
    seconds = round(time.perf_counter() - started, 3)
    events.publish("tool.executed", session.id, tool=call.name, ok=result["ok"], seconds=seconds)
    metrics.STEP.labels("tool").observe(seconds)
    log.info("TOOL RESULT %s", result)
    # Not kept here, because the user may cut it off. What they hear is saved later.
    words = result.pop("say", "")
    function = {"name": call.name, "arguments": call.arguments or "{}"}
    await session.remember(
        {"role": "assistant", "tool_calls": [{"id": call.id, "type": "function", "function": function}]},
        {"role": "tool", "tool_call_id": call.id, "content": json.dumps(result)},
    )
    return words


async def send_in_order(session: Session, jobs: asyncio.Queue, marks: dict[str, float]) -> None:
    while (clip := await jobs.get()) is not None:
        async for piece in clip.pieces():
            if "first_audio" not in marks:
                marks["first_audio"] = time.perf_counter()
                await session.set_state(State.SPEAKING)
            if clip not in session.sent:
                session.sent.append(clip)
            await session.ws.send_bytes(piece)
