"""Numbers about the agent, for Prometheus to collect from /metrics."""
from prometheus_client import Counter, Histogram

FIRST_SOUND = Histogram(
    "voice_first_sound_seconds",
    "From when the user stops talking to the first sound of the reply",
    ["kind"],
    buckets=(1, 1.5, 2, 2.5, 3, 3.5, 4, 4.5, 5, 6, 8, 10, 15, 20, 30),
)
STOP = Histogram(
    "voice_stop_seconds",
    "From when the user interrupts to silence",
    buckets=(0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.75, 1, 2),
)
STEP = Histogram(
    "voice_step_seconds",
    "How long each step of a turn takes",
    ["step"],
    buckets=(0.1, 0.25, 0.5, 1, 2, 3, 5, 10, 20, 30, 60),
)
FALSE_ALARMS = Counter("voice_false_alarms", "Sounds that paused the agent but were not speech")
TURNS = Counter("voice_turns", "Turns by how they ended", ["result"])

# Create every label now, so each one starts at 0. Prometheus can't see a change
# in a number that first appears as 1.
for kind in ("undisturbed", "after_interruption"):
    FIRST_SOUND.labels(kind)
for step in ("listen", "think", "speak", "tool", "whole_turn"):
    STEP.labels(step)
for result in ("ok", "empty", "error"):
    TURNS.labels(result)
