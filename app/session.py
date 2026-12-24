"""Everything the server remembers about one open conversation."""
import asyncio
from dataclasses import dataclass, field
from enum import Enum

import numpy as np
from fastapi import WebSocket


class State(str, Enum):
    LISTENING = "LISTENING"
    THINKING = "THINKING"
    SPEAKING = "SPEAKING"
    INTERRUPTED = "INTERRUPTED"


@dataclass
class Session:
    ws: WebSocket
    state: State = State.LISTENING
    history: list[dict] = field(default_factory=list)
    pending: list[np.ndarray] = field(default_factory=list)  # audio not yet turned into text
    sent: list[str] = field(default_factory=list)  # phrases sent to the browser this turn
    turn: asyncio.Task | None = None
    tool: asyncio.Task | None = None  # the booking job in progress, if any
    interrupted_at: float = 0.0

    async def set_state(self, state: State) -> None:
        self.state = state
        await self.ws.send_json({"type": "state", "state": state.value})


def heard_text(sent: list[str], clips: int, fraction: float) -> str:
    """The words the user heard: every finished phrase, plus part of the next."""
    heard = " ".join(sent[:clips])
    if clips < len(sent):
        words = sent[clips].split()
        heard += " " + " ".join(words[: int(len(words) * fraction)])
    return heard.strip()
