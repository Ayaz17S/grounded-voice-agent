"""Stage 1: push-to-talk loop. One recording in, one spoken reply out."""
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

from app import llm, stt, tts

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("voice")

INDEX = Path(__file__).parent.parent / "static" / "index.html"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    log.info("Loading Whisper (the first run downloads the model)...")
    stt.load_model()
    llm.create_client()
    log.info("Ready: http://localhost:8000")
    yield


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(INDEX)


@app.get("/ping")
async def ping() -> dict:
    return {"ok": True}


@app.websocket("/ws")
async def voice_socket(ws: WebSocket) -> None:
    await ws.accept()
    history: list[dict] = []
    log.info("Client connected")
    try:
        while True:
            recording = await ws.receive_bytes()
            try:
                await run_turn(ws, recording, history)
            except WebSocketDisconnect:
                raise
            except Exception as exc:
                log.exception("Turn failed")
                await ws.send_json(
                    {"type": "error", "message": f"{type(exc).__name__}: {exc}"}
                )
    except WebSocketDisconnect:
        log.info("Client disconnected")


async def run_turn(ws: WebSocket, recording: bytes, history: list[dict]) -> None:
    t0 = time.perf_counter()

    text = await stt.transcribe(recording)
    t1 = time.perf_counter()
    if not text:
        await ws.send_json({"type": "empty"})
        return
    await ws.send_json({"type": "transcript", "text": text})

    reply = await llm.generate_reply([*history, {"role": "user", "content": text}])
    t2 = time.perf_counter()
    if not reply:
        raise RuntimeError("The LLM returned an empty reply")
    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": reply})
    await ws.send_json({"type": "reply", "text": reply})

    audio = await tts.synthesize(reply)
    t3 = time.perf_counter()
    await ws.send_bytes(audio)

    timings = {
        "stt": round(t1 - t0, 3),
        "llm": round(t2 - t1, 3),
        "tts": round(t3 - t2, 3),
        "total": round(t3 - t0, 3),
    }
    log.info("LATENCY %s", timings)
    await ws.send_json({"type": "timings", **timings})
