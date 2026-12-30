"""Everything the server remembers about one open conversation."""
import asyncio
from dataclasses import dataclass, field
from enum import Enum

import numpy as np
from fastapi import WebSocket

from app.store import store
from app.stt import Heard
from app.tools import Desk
from app.tts import Clip
from app.vad import UsualVoice


class State(str, Enum):
    LISTENING = "LISTENING"
    THINKING = "THINKING"
    SPEAKING = "SPEAKING"
    INTERRUPTED = "INTERRUPTED"


@dataclass
class Session:
    ws: WebSocket
    id: str  # the same after a page reload, so we can find the old conversation
    state: State = State.LISTENING
    history: list[dict] = field(default_factory=list)
    pending: list[np.ndarray] = field(default_factory=list)  # audio not yet turned into text
    sent: list[Clip] = field(default_factory=list)  # phrases sent to the browser this turn
    asked: list[np.ndarray] = field(default_factory=list)  # audio of the turn being answered
    question: dict | None = None  # the same turn as a message in the history
    unclear_at: float = 0.0  # when we last gave up on real speech we couldn't understand
    early_text: asyncio.Task[Heard] | None = None  # Whisper's head start, see main.py
    early_parts: int = 0  # how many recordings from `pending` are included in early_text
    warm_up: asyncio.Future | None = None  # connecting to the LLM and voice early
    turn: asyncio.Task | None = None
    tool: asyncio.Task[str] | None = None  # the booking job in progress, if any
    desk: Desk = field(default_factory=Desk)  # the booking that is waiting for a yes
    sure: bool = False  # was the last sound surely someone talking?
    voice: UsualVoice = field(default_factory=UsualVoice)
    held: bool = False  # is the agent's voice turned down while we check a sound?
    held_at: float = 0.0
    flushed: asyncio.Event = field(default_factory=asyncio.Event)  # see interrupt() in main.py
    was_interrupted: bool = False  # did the user cut off the last reply?

    async def set_state(self, state: State) -> None:
        self.state = state
        await store.save_state(self.id, state.value)
        await self.ws.send_json({"type": "state", "state": state.value})

    async def remember(self, *messages: dict) -> None:
        """Add messages to the conversation, here and in Redis."""
        self.history.extend(messages)
        await store.add_messages(self.id, list(messages))

    async def join_with_last_turn(self) -> bool:
        """The user went on talking before hearing a reply, so it is all one sentence.

        Puts the last turn's sound back in front of the new sound. Does nothing if a
        booking was started, because then the last turn did more than ask.
        """
        if not self.asked or (self.tool and not self.tool.done()):
            return False
        if self.question:
            if not self.history or self.history[-1] is not self.question:
                return False
            self.history.pop()
            await store.remove_message(self.id, self.question)
        self.pending[:0] = self.asked
        self.asked = []
        self.question = None
        return True


def heard_text(sent: list[Clip], seconds: float) -> str:
    """The words the user heard, when `seconds` of this turn's sound were played."""
    heard = []
    for clip in sent:
        if seconds <= 0:
            break
        heard.append(clip.heard(seconds))
        seconds -= clip.sent_s
    return " ".join(heard).strip()
