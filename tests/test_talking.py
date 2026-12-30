"""Tests for the conversation: hearing, speaking and being interrupted.

Whisper, the language model and the voice service are all replaced by stand-ins, so
these tests need no internet, no API key and no Groq requests.
"""
import asyncio
import json
import logging
import time
import unittest
from collections.abc import AsyncIterator
from unittest.mock import patch

import numpy as np

from app import llm, main, stt, tts, vad
from app.clauses import split_clauses
from app.session import Session, State
from app.stt import Heard
from tests.test_bookings import BookingTest

WORD_S = 0.3  # the stand-in voice takes this long to say each word
SPEECH = np.full(16_000, 0.1, dtype=np.float32)  # one second of sound


# ---------- the stand-ins ----------

class FakeSocket:
    """Stands in for the browser. It only remembers what the server sent."""

    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def send_json(self, message: dict) -> None:
        self.messages.append(message)

    async def send_bytes(self, sound: bytes) -> None:
        pass

    def types(self) -> list[str]:
        return [message["type"] for message in self.messages]


async def fake_record(clip: tts.Clip) -> None:
    """Stands in for the voice service. Every word takes WORD_S seconds."""
    words = clip.text.split()
    clip.words = [((n + 1) * WORD_S, word) for n, word in enumerate(words)]
    clip.waiting.put_nowait(bytes(round(len(words) * WORD_S * tts.BYTES_PER_SECOND)))
    clip.waiting.put_nowait(None)


def call(tool: str, /, **arguments) -> llm.ToolCall:
    return llm.ToolCall(id="1", name=tool, arguments=json.dumps(arguments))


BOOK = call("prepare_booking", name="John", day="2027-01-04", time="19:00", party_size=2)
READ_BACK = "That's a table for 2 people, for John, on Monday 4 January at 7 PM. Shall I book it?"
SAVE = call("save_booking")


# ---------- whole turns ----------

class ConversationTest(BookingTest, unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        super().setUp()
        logging.disable(logging.INFO)  # keep the test output short
        self.addCleanup(logging.disable, logging.NOTSET)
        self.ws = FakeSocket()
        self.session = Session(self.ws, id="test")
        self.llm_answers: list = []  # what the language model will say, one per request
        self.llm_saw: list[list[dict]] = []  # the history it was given each time
        for change in (
            patch.object(llm, "stream_reply", self.fake_llm),
            patch.object(stt, "transcribe", self.fake_whisper),
            patch.object(tts.Clip, "record", fake_record),
        ):
            change.start()
            self.addCleanup(change.stop)

    async def fake_llm(self, history: list[dict]) -> AsyncIterator:
        self.llm_saw.append(list(history))
        yield self.llm_answers.pop(0)

    async def fake_whisper(self, _audio: np.ndarray) -> Heard:
        return self.heard

    async def say(self, text: str, *answers, heard: Heard | None = None) -> None:
        """The user says something, and the agent answers."""
        self.heard = heard or Heard(text, no_speech=0.0, score=0.0)
        self.llm_answers = list(answers)
        self.session.pending.append(SPEECH)
        await self.session.set_state(State.THINKING)
        self.session.turn = asyncio.create_task(main.run_turn(self.session))
        await self.session.turn

    async def hear_it_all(self) -> None:
        await main.handle_browser_event(self.session, {"type": "playback_done"})

    async def cut_off_after(self, seconds: float) -> None:
        """The user talks over the agent when this much of the reply has played."""
        await main.hold(self.session)
        await main.interrupt(self.session)
        await main.handle_browser_event(self.session, {"type": "flushed", "seconds": seconds})

    def last_message(self) -> dict:
        return self.session.history[-1]

    async def test_booking_is_saved_after_a_yes(self) -> None:
        await self.say("A table for two for John on Monday at 7 pm", BOOK)
        await self.hear_it_all()
        self.assertEqual(self.last_message()["content"], READ_BACK)
        self.assertEqual(self.active(), [])
        await self.say("Yes, please", SAVE)
        self.assertEqual([row["time"] for row in self.active()], ["19:00"])

    async def test_booking_is_not_saved_if_the_read_back_was_cut_off(self) -> None:
        await self.say("A table for two for John on Monday at 7 pm", BOOK)
        await self.cut_off_after(3 * WORD_S)
        await self.say("Yes, please", SAVE)
        self.assertEqual(self.active(), [])
        await self.hear_it_all()
        self.assertEqual(self.last_message()["content"], READ_BACK)

    async def test_only_the_words_that_were_heard_are_remembered(self) -> None:
        await self.say("Are you open?", "We are open every evening until eleven.")
        await self.cut_off_after(4 * WORD_S + 0.1)
        self.assertEqual(self.last_message(), {"role": "assistant", "content": "We are open every"})
        self.assertEqual(self.session.state, State.LISTENING)

    async def test_talking_on_before_the_reply_makes_one_sentence(self) -> None:
        await self.say("Book a table", "For how many?")
        await self.cut_off_after(0)
        self.assertIn("joined", self.ws.types())
        await self.say("Book a table for two", "For when?")
        self.assertEqual(self.llm_saw[-1], [{"role": "user", "content": "Book a table for two"}])

    async def test_interrupting_does_not_lose_a_booking_in_progress(self) -> None:
        await self.say("A table for two for John on Monday at 7 pm", BOOK)
        await self.hear_it_all()
        started = asyncio.Event()
        loop = asyncio.get_running_loop()
        really_run = main.tools._run_sync

        def slow_save(*args) -> dict:
            loop.call_soon_threadsafe(started.set)
            time.sleep(0.2)  # long enough to be interrupted
            return really_run(*args)

        with patch.object(main.tools, "_run_sync", slow_save):
            turn = asyncio.create_task(self.say("Yes, please", SAVE))
            await started.wait()
            await self.cut_off_after(0)
            await asyncio.wait([turn, self.session.tool])
        self.assertEqual(len(self.active()), 1)
        self.assertEqual(json.loads(self.last_message()["content"])["status"], "saved")

    async def test_words_that_whisper_doubts_are_not_answered(self) -> None:
        await self.say("Yeah", heard=Heard("Yeah", no_speech=0.9, score=-1.5))
        self.assertEqual(self.llm_saw, [])
        self.assertEqual(self.session.history, [])


# ---------- the small parts ----------

class ClauseTest(unittest.IsolatedAsyncioTestCase):
    async def cut(self, *pieces: str) -> list[str]:
        async def tokens() -> AsyncIterator[str]:
            for piece in pieces:
                yield piece

        return [clause async for clause in split_clauses(tokens())]

    async def test_reply_is_cut_where_a_sentence_ends(self) -> None:
        clauses = await self.cut("We have a table ", "at 7:30 PM", ". Shall I ", "book it?")
        self.assertEqual(clauses, ["We have a table at 7:30 PM.", "Shall I book it?"])

    async def test_a_title_is_not_the_end_of_a_sentence(self) -> None:
        self.assertEqual(await self.cut("Your visit is with Dr. Rao today."), ["Your visit is with Dr. Rao today."])


class TurnDetectorTest(unittest.TestCase):
    def events(self, *parts: tuple[float, int]) -> list[str]:
        """Each part is (how likely it is speech, for how many frames of 32 ms)."""
        chances = iter([chance for chance, frames in parts for _ in range(frames)])
        with patch.object(vad.SileroStream, "probability", lambda _self, _frame: next(chances)):
            detector = vad.TurnDetector()
            found = [detector.process(bytes(vad.FRAME_BYTES)) for _ in range(sum(frames for _, frames in parts))]
        return [event for event in found if event]

    def test_a_click_does_not_open_a_turn(self) -> None:
        self.assertEqual(self.events((0.9, 4), (0.0, 30)), [])

    def test_a_short_pause_does_not_end_the_turn(self) -> None:
        self.assertEqual(self.events((0.9, 20), (0.0, 10), (0.9, 5)), ["start", "sure", "pause", "resume"])

    def test_a_long_pause_ends_the_turn(self) -> None:
        self.assertEqual(self.events((0.9, 20), (0.0, 18)), ["start", "sure", "pause", "end"])


class UsualVoiceTest(unittest.TestCase):
    def test_a_much_quieter_voice_is_someone_else(self) -> None:
        voice = vad.UsualVoice()
        self.assertFalse(voice.is_far(SPEECH * 0.1))  # nobody to compare with yet
        voice.accept(SPEECH)
        self.assertFalse(voice.is_far(SPEECH * 0.5))
        self.assertTrue(voice.is_far(SPEECH * 0.1))


if __name__ == "__main__":
    unittest.main()
