"""Ears: speech in, text out."""
import asyncio
import io
import os

from faster_whisper import WhisperModel

_model: WhisperModel | None = None


def load_model() -> None:
    """Load Whisper once, at startup, so no turn pays the loading cost."""
    global _model
    name = os.getenv("WHISPER_MODEL", "base.en")
    _model = WhisperModel(name, device="cpu", compute_type="int8")

def _transcribe_sync(audio:bytes) -> str:
    segments,_info = _model.transcribe(io.BytesIO(audio),beam_size=1)
    return " ".join(segment.text.strip() for segment in segments).strip()

async def transcribe(audio: bytes) -> str:
    return await asyncio.to_thread(_transcribe_sync,audio)
