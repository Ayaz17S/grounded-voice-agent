"""Mouth: text in, MP3 bytes out."""
import os

import edge_tts


async def synthesize(text: str) -> bytes:
    voice = os.getenv("TTS_VOICE", "en-US-AriaNeural")
    audio = bytearray()
    async for chunk in edge_tts.Communicate(text, voice).stream():
        if chunk["type"] == "audio":
            audio.extend(chunk["data"])
    return bytes(audio)
