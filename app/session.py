"""Everything the server remembers about one open conversation."""
import asyncio
from dataclasses import dataclass, field
from enum import Enum

import numpy as np
from fastapi import WebSocket

from app.store import store
from app.tts import Clip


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
    early_text: asyncio.Task[str] | None = None  # Whisper's head start, see main.py
    warm_up: asyncio.Future | None = None  # connecting to the LLM and voice early
    turn: asyncio.Task | None = None
    tool: asyncio.Task | None = None  # the booking job in progress, if any
    interrupted_at: float = 0.0
    was_interrupted: bool = False  # did the user cut off the last reply?

    async def set_state(self, state: State) -> None:
        self.state = state
        await store.save_state(self.id, state.value)
        await self.ws.send_json({"type": "state", "state": state.value})

    async def remember(self, *messages: dict) -> None:
        """Add messages to the conversation, here and in Redis."""
        self.history.extend(messages)
        await store.add_messages(self.id, list(messages))


def heard_text(sent: list[Clip], seconds: float) -> str:
    """The words the user heard, when `seconds` of this turn's sound were played."""
    heard = []
    for clip in sent:
        if seconds <= 0:
            break
        heard.append(clip.heard(seconds))
        seconds -= clip.sent_s
    return " ".join(heard).strip()
