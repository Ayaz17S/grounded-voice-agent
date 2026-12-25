"""Everything the server remembers about one open conversation."""
import asyncio
from dataclasses import dataclass, field
from enum import Enum

import numpy as np
from fastapi import WebSocket

from app.store import store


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
    sent: list[str] = field(default_factory=list)  # phrases sent to the browser this turn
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


def heard_text(sent: list[str], clips: int, fraction: float) -> str:
    """The words the user heard: every finished phrase, plus part of the next."""
    heard = " ".join(sent[:clips])
    if clips < len(sent):
        words = sent[clips].split()
        heard += " " + " ".join(words[: int(len(words) * fraction)])
    return heard.strip()
