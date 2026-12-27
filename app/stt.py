"""Ears: speech in, text out."""
import asyncio
import os

import numpy as np
from faster_whisper import WhisperModel

_model: WhisperModel | None = None


def load_model() -> None:
    """Load Whisper once, at startup, so no turn pays the loading cost."""
    global _model
    name = os.getenv("WHISPER_MODEL", "base.en")
    # Half the processor's threads was faster and steadier than the default of 4.
    threads = max(4, (os.cpu_count() or 4) // 2)
    _model = WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=threads)


def _transcribe_sync(audio: np.ndarray) -> str:
    # With temperature 0, Whisper answers once. By default it tries unclear audio
    # again, up to 5 more times, and the user waits for every try.
    segments, _info = _model.transcribe(
        audio, beam_size=1, temperature=0.0, without_timestamps=True
    )
    return " ".join(segment.text.strip() for segment in segments).strip()


async def transcribe(audio: np.ndarray) -> str:
    return await asyncio.to_thread(_transcribe_sync, audio)
