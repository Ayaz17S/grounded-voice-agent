"""Mouth: text in, MP3 bytes out."""
import os

import edge_tts

FILLER = "One moment, let me check that."
_filler_audio = b""


async def synthesize(text: str) -> bytes:
    if not any(char.isalnum() for char in text):
        return b""  # nothing to pronounce, such as a lone emoji
    voice = os.getenv("TTS_VOICE", "en-US-AriaNeural")
    audio = bytearray()
    async for chunk in edge_tts.Communicate(text, voice).stream():
        if chunk["type"] == "audio":
            audio.extend(chunk["data"])
    return bytes(audio)


async def prepare_filler() -> None:
    """Make the filler once, at startup, so it can play without a delay."""
    global _filler_audio
    _filler_audio = await synthesize(FILLER)


async def filler() -> bytes:
    return _filler_audio
