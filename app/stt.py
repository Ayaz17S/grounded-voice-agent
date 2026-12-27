"""Ears: speech in, text out."""
import asyncio
import logging
import os
from dataclasses import dataclass

import numpy as np
from faster_whisper import WhisperModel
from faster_whisper.tokenizer import Tokenizer

SAMPLE_RATE = 16_000
FRAMES_PER_S = 100  # Whisper cuts sound into frames of 10 ms
WINDOW_S = 15  # give Whisper this much sound. Its usual 30 s takes over twice as long
ROOM_S = 2.5  # quiet needed after the speech, or Whisper starts to mishear


@dataclass(frozen=True)
class Limits:
    """How sure Whisper has to be before we believe its words."""

    no_speech: float  # how likely it may be, from 0 to 1, that nobody spoke
    score: float  # Whisper's own score for its words. 0 is certain, lower is a guess


LOOSE = Limits(no_speech=0.35, score=-1.0)  # for sound that is surely someone talking
# For any other sound. Each model gives different scores, so each has its own limits.
STRICT = {
    "base.en": Limits(no_speech=0.2, score=-0.8),
    "small.en": Limits(no_speech=0.2, score=-0.6),
}
STRICT_DEFAULT = STRICT["small.en"]

log = logging.getLogger("voice")
_model: WhisperModel | None = None


@dataclass
class Heard:
    """What Whisper made of a sound. It makes words up when it hears noise."""

    text: str
    no_speech: float = 1.0
    score: float = -10.0

    def believable(self, surely_speech: bool) -> bool:
        limits = LOOSE if surely_speech else STRICT.get(model_name(), STRICT_DEFAULT)
        return (
            bool(self.text)
            and self.no_speech < limits.no_speech
            and self.score > limits.score
        )


def model_name() -> str:
    return os.getenv("WHISPER_MODEL", "base.en")


def load_model() -> None:
    """Load Whisper once, at startup, so no turn pays the loading cost."""
    global _model
    # Half the processor's threads was faster and steadier than the default of 4.
    threads = max(4, (os.cpu_count() or 4) // 2)
    _model = WhisperModel(model_name(), device="cpu", compute_type="int8", cpu_threads=threads)


def _transcribe_sync(audio: np.ndarray) -> Heard:
    short = len(audio) / SAMPLE_RATE <= WINDOW_S - ROOM_S
    heard = _short(audio) if short else _long(audio)
    log.info("HEARD %r, no speech %.2f, score %.2f", heard.text, heard.no_speech, heard.score)
    return heard


def _short(audio: np.ndarray) -> Heard:
    """Whisper's steps done by hand, because transcribe() always fills up to 30 seconds."""
    frames = _model.feature_extractor(audio)[:, : WINDOW_S * FRAMES_PER_S]
    frames = np.pad(frames, ((0, 0), (0, WINDOW_S * FRAMES_PER_S - frames.shape[1])))
    words = Tokenizer(_model.hf_tokenizer, multilingual=False)
    seconds = len(audio) / SAMPLE_RATE
    result = _model.model.generate(
        _model.encode(frames),
        [[words.sot, words.no_timestamps]],
        beam_size=1,
        max_length=round(20 + 10 * seconds),  # stops it when it repeats itself forever
        return_scores=True,
        return_no_speech_prob=True,
    )[0]
    tokens = result.sequences_ids[0]
    # The score is an average that leaves out the end mark. transcribe() counts it too.
    score = result.scores[0] * len(tokens) / (len(tokens) + 1)
    return Heard(words.decode(tokens).strip(), result.no_speech_prob, score)


def _long(audio: np.ndarray) -> Heard:
    # With temperature 0, Whisper answers once. By default it tries unclear audio
    # again, up to 5 more times, and the user waits for every try.
    found, _info = _model.transcribe(
        audio, beam_size=1, temperature=0.0, without_timestamps=True
    )
    segments = list(found)
    if not segments:
        return Heard("")
    return Heard(
        " ".join(segment.text.strip() for segment in segments).strip(),
        max(segment.no_speech_prob for segment in segments),
        min(segment.avg_logprob for segment in segments),
    )


async def transcribe(audio: np.ndarray) -> Heard:
    return await asyncio.to_thread(_transcribe_sync, audio)
