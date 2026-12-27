"""Mouth: text in, sound out, in small pieces as soon as they are made."""
import asyncio
import logging
import os
from collections.abc import AsyncIterator

import aiohttp
import av
import edge_tts
import numpy as np
from edge_tts.network import SSL_CTX

SAMPLE_RATE = 24_000
BYTES_PER_SECOND = SAMPLE_RATE * 2  # 16-bit audio uses 2 bytes per sample
QUIET = 0.005  # sound softer than this is cut from the start of a phrase
FILLER = "One moment, let me check that."
SAY_AGAIN = "Sorry, could you say that again?"
VOICE_SERVICE = "https://speech.platform.bing.com/"

log = logging.getLogger("voice")
_connector: aiohttp.TCPConnector | None = None  # keeps connections open for reuse


def open_connector() -> None:
    global _connector
    _connector = aiohttp.TCPConnector(keepalive_timeout=60)


async def close_connector() -> None:
    await _connector.close()


async def warm_up() -> None:
    """Connect to the voice service while the user is still talking.

    Setting up a connection takes about 0.3 s. The answer to this request doesn't
    matter. It leaves an open connection behind, and the next phrase uses it.
    """
    timeout = aiohttp.ClientTimeout(total=5)
    try:
        async with (
            aiohttp.ClientSession(
                connector=_connector, connector_owner=False, trust_env=True, timeout=timeout
            ) as http,
            http.get(VOICE_SERVICE, ssl=SSL_CTX) as answer,
        ):
            await answer.read()
    except (aiohttp.ClientError, TimeoutError) as exc:
        log.warning("Could not connect to the voice service early: %s", exc)


class Clip:
    """One spoken phrase. It can start playing while the rest is still being made."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.sent_s = 0.0  # seconds of sound sent to the browser so far
        self.complete = False  # has all of it been sent?
        self.words: list[tuple[float, str]] = []  # (second the word ends, word)
        self.skipped_s = 0.0  # silence cut from the start
        self.started = False  # has the first real sound arrived?
        self.waiting: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def record(self) -> None:
        """Ask the voice service for the phrase and queue each piece as it arrives."""
        try:
            if not any(char.isalnum() for char in self.text):
                return  # nothing to pronounce, such as a lone emoji
            voice = os.getenv("TTS_VOICE", "en-US-AriaNeural")
            # "mp3float" gives samples from -1 to 1. Plain "mp3" may give whole numbers up
            # to 32767, which _add() would cut to 1, and the voice comes out distorted.
            decoder = av.CodecContext.create("mp3float", "r")
            speech = edge_tts.Communicate(
                self.text, voice, boundary="WordBoundary", connector=_connector
            )
            async for chunk in speech.stream():
                if chunk["type"] == "audio":
                    self._add(decode(decoder, chunk["data"]))
                else:
                    ends_at = (chunk["offset"] + chunk["duration"]) / 10_000_000
                    self.words.append((ends_at, chunk["text"]))
            self._add(decode(decoder, None))
        finally:
            self.waiting.put_nowait(None)  # tells pieces() that nothing more will come

    def _add(self, samples: np.ndarray) -> None:
        if not self.started:
            loud = np.flatnonzero(np.abs(samples) > QUIET)
            silent = loud[0] if len(loud) else len(samples)
            self.skipped_s += silent / SAMPLE_RATE
            samples = samples[silent:]
            self.started = len(samples) > 0
        if len(samples):
            self.waiting.put_nowait((samples.clip(-1, 1) * 32767).astype("<i2").tobytes())

    async def pieces(self) -> AsyncIterator[bytes]:
        while (piece := await self.waiting.get()) is not None:
            yield piece
            self.sent_s += len(piece) / BYTES_PER_SECOND
        self.complete = True

    def heard(self, seconds: float) -> str:
        """The part of the text that was spoken in the first `seconds` of sound."""
        if self.complete and seconds >= self.sent_s - 0.05:
            return self.text
        end = 0  # how far into the text the heard words reach
        for ends_at, word in self.words:
            if ends_at - self.skipped_s > seconds:
                break
            found = self.text.find(word, end)
            if found >= 0:
                end = found + len(word)
        # "7:00" may be spoken as two words. Keep it only if all of it was heard.
        while end < len(self.text) and not self.text[end].isspace():
            if self.text[end].isalnum():
                return self.text[:end].rpartition(" ")[0]
            end += 1
        return self.text[:end]


def decode(decoder: av.CodecContext, mp3: bytes | None) -> np.ndarray:
    """Turn a piece of MP3 into sound samples from -1 to 1. None means the MP3 has ended."""
    frames = []
    for packet in decoder.parse(mp3):
        frames.extend(decoder.decode(packet))
    if mp3 is None:
        frames.extend(decoder.decode(None))
    return np.concatenate([frame.to_ndarray()[0] for frame in frames] or [np.zeros(0, np.float32)])


_ready: dict[str, tuple[Clip, list[bytes]]] = {}  # phrases made at startup, with their sound


async def prepare_phrases() -> None:
    """Make the fixed phrases once, at startup, so they can play without a delay."""
    for text in (FILLER, SAY_AGAIN):
        clip = Clip(text)
        await clip.record()
        _ready[text] = (clip, [piece async for piece in clip.pieces()])


def ready_clip(text: str) -> Clip:
    """A fresh copy of a fixed phrase, ready to send. It has no sound if startup failed."""
    clip = Clip(text)
    pieces: list[bytes] = []
    if text in _ready:
        made, pieces = _ready[text]
        clip.words = made.words
        clip.skipped_s = made.skipped_s
    for piece in [*pieces, None]:
        clip.waiting.put_nowait(piece)
    return clip
