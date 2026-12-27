"""Turn detector: decides when you start and stop talking."""
from collections import deque

import numpy as np
from faster_whisper.vad import get_vad_model

SAMPLE_RATE = 16_000
FRAME_SAMPLES = 512  # the frame size Silero expects at 16 kHz
FRAME_BYTES = FRAME_SAMPLES * 2  # 16-bit audio uses 2 bytes per sample
FRAME_MS = FRAME_SAMPLES * 1000 // SAMPLE_RATE  # 32 ms

START_THRESHOLD = 0.5
STOP_THRESHOLD = 0.35
START_FRAMES = 5  # 160 ms of speech opens a turn, or interrupts the agent
PAUSE_MS = 600  # this much silence closes it
START_MS = START_FRAMES * FRAME_MS
PAUSE_FRAMES = PAUSE_MS // FRAME_MS
EARLY_FRAMES = 7  # after about 220 ms of silence, Whisper gets a head start
PREROLL_FRAMES = 10  # about 320 ms kept from before the turn opened
MAX_FRAMES = 30_000 // FRAME_MS  # Whisper works on 30 seconds at a time


class SileroStream:
    """Runs Silero one frame at a time, remembering what came before."""

    def __init__(self) -> None:
        self._session = get_vad_model().session
        self._h = np.zeros((1, 1, 128), dtype=np.float32)
        self._c = np.zeros((1, 1, 128), dtype=np.float32)
        self._context = np.zeros(64, dtype=np.float32)

    def probability(self, frame: np.ndarray) -> float:
        window = np.concatenate([self._context, frame])[np.newaxis, :]
        output, self._h, self._c = self._session.run(
            None, {"input": window, "h": self._h, "c": self._c}
        )
        self._context = frame[-64:]
        return float(output.reshape(-1)[0])


class TurnDetector:
    """Feed it frames. After each one it says None, or one of:

    "start"   you began talking
    "pause"   you went quiet, but may not be done
    "resume"  you were not done
    "end"     you were quiet for PAUSE_MS, so the turn is over
    """

    def __init__(self) -> None:
        self._silero = SileroStream()
        self._preroll: deque[np.ndarray] = deque(maxlen=PREROLL_FRAMES)
        self._frames: list[np.ndarray] = []
        self._in_turn = False
        self._speech_run = 0
        self._silence_run = 0

    def process(self, pcm: bytes) -> str | None:
        frame = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
        probability = self._silero.probability(frame)

        if not self._in_turn:
            self._preroll.append(frame)
            self._speech_run = self._speech_run + 1 if probability >= START_THRESHOLD else 0
            if self._speech_run < START_FRAMES:
                return None
            self._in_turn = True
            self._silence_run = 0
            self._frames.clear()
            self._frames.extend(self._preroll)
            return "start"

        self._frames.append(frame)
        was_paused = self._silence_run >= EARLY_FRAMES
        self._silence_run = self._silence_run + 1 if probability < STOP_THRESHOLD else 0
        if self._silence_run < PAUSE_FRAMES and len(self._frames) < MAX_FRAMES:
            if self._silence_run == EARLY_FRAMES:
                return "pause"
            return "resume" if was_paused and not self._silence_run else None
        self._in_turn = False
        self._speech_run = 0
        self._preroll.clear()
        return "end"

    def utterance(self) -> np.ndarray:
        """The audio of this turn so far. All of it, once the turn has ended."""
        return np.concatenate(self._frames)
