"""Turn detector: decides when you start and stop talking."""
from collections import deque
from statistics import median

import numpy as np
from faster_whisper.vad import get_vad_model

SAMPLE_RATE = 16_000
FRAME_SAMPLES = 512  # the frame size Silero expects at 16 kHz
FRAME_BYTES = FRAME_SAMPLES * 2  # 16-bit audio uses 2 bytes per sample
FRAME_MS = FRAME_SAMPLES * 1000 // SAMPLE_RATE  # 32 ms

START_THRESHOLD = 0.5
STOP_THRESHOLD = 0.35
START_FRAMES = 5  # 160 ms of speech opens a turn, or makes the agent pause
SURE_THRESHOLD = 0.8  # a frame this likely to be speech counts as strong
SURE_FRAMES = 8  # this many strong frames (256 ms) and it is surely someone talking
UNSURE_FRAMES = 1_600 // FRAME_MS  # still not sure after this long, so check the words
PAUSE_MS = 600  # this much silence closes it
START_MS = START_FRAMES * FRAME_MS
PAUSE_FRAMES = PAUSE_MS // FRAME_MS
EARLY_FRAMES = 7  # after about 220 ms of silence, Whisper gets a head start
PREROLL_FRAMES = 10  # about 320 ms kept from before the turn opened
MAX_FRAMES = 30_000 // FRAME_MS  # Whisper works on 30 seconds at a time


FAR_DB = 10  # speech this much quieter than the user's usual voice is someone else's
FORGIVE_DB = 1.5  # each time we ignore a quiet voice, expect a little less next time


def loudness(audio: np.ndarray) -> float:
    """How loud the speech in a recording is, in decibels. 0 is the loudest possible."""
    frames = audio[: len(audio) // FRAME_SAMPLES * FRAME_SAMPLES].reshape(-1, FRAME_SAMPLES)
    power = np.percentile((frames**2).mean(axis=1), 80)  # skips the quiet gaps between words
    return 10 * float(np.log10(power + 1e-10))


class UsualVoice:
    """Remembers how loud the user usually is, to tell them from people further away."""

    def __init__(self) -> None:
        self._recent: deque[float] = deque(maxlen=5)
        self._forgiven = 0.0

    def is_far(self, audio: np.ndarray) -> bool:
        if not self._recent:
            return False  # nobody to compare with yet
        return loudness(audio) < median(self._recent) - FAR_DB - self._forgiven

    def accept(self, audio: np.ndarray) -> None:
        self._recent.append(loudness(audio))
        self._forgiven = 0.0

    def ignore(self) -> None:
        """If the user moved back from the mic, they get through after a few tries."""
        self._forgiven += FORGIVE_DB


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

    "start"   it sounds like you began talking
    "sure"    it is surely speech, and not a cough or a door
    "unsure"  it has gone on for a while and still isn't clearly speech
    "pause"   you went quiet, but may not be done
    "resume"  you were not done
    "end"     you were quiet for PAUSE_MS, so the turn is over
    """

    def __init__(self) -> None:
        self._silero = SileroStream()
        self._preroll: deque[np.ndarray] = deque(maxlen=PREROLL_FRAMES)
        self._frames: list[np.ndarray] = []
        self.reset()

    def reset(self) -> None:
        """Forget the current turn and wait for the next one."""
        self._in_turn = False
        self._speech_run = 0
        self._silence_run = 0
        self._strong = 0  # strong frames so far
        self._verdict: str | None = None  # "sure" or "unsure", once we have said it
        self._preroll.clear()

    def process(self, pcm: bytes) -> str | None:
        frame = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
        probability = self._silero.probability(frame)

        if not self._in_turn:
            self._preroll.append(frame)
            if probability >= START_THRESHOLD:
                self._speech_run += 1
                self._strong += probability >= SURE_THRESHOLD
            else:
                self._speech_run = self._strong = 0
            if self._speech_run < START_FRAMES:
                return None
            self._in_turn = True
            self._frames.clear()
            self._frames.extend(self._preroll)
            return "start"

        self._frames.append(frame)
        self._strong += probability >= SURE_THRESHOLD
        was_paused = self._silence_run >= EARLY_FRAMES
        self._silence_run = self._silence_run + 1 if probability < STOP_THRESHOLD else 0
        if self._silence_run < PAUSE_FRAMES and len(self._frames) < MAX_FRAMES:
            if self._silence_run == EARLY_FRAMES:
                return "pause"
            if was_paused and not self._silence_run:
                return "resume"
            return self._judge()
        self.reset()
        return "end"

    def _judge(self) -> str | None:
        """Say "sure" or "unsure", each at most once per turn."""
        if self._strong >= SURE_FRAMES and self._verdict != "sure":
            self._verdict = "sure"
        elif len(self._frames) >= UNSURE_FRAMES and self._verdict is None:
            self._verdict = "unsure"
        else:
            return None
        return self._verdict

    def utterance(self) -> np.ndarray:
        """The audio of this turn so far. All of it, once the turn has ended."""
        return np.concatenate(self._frames)
