## Stage 1: Basic talking loop

- **Metric:** average release to first sound was 4.33s over 5 turns (ears 1.51s, brain 0.78s, mouth 1.98s).
- **Bugs:** a missing `await` sent a coroutine instead of audio. Whisper's lazy segments ran on the main loop and froze the server, with no error shown.
- **Takeaway:** an app can give the right answer and still block. Measure it, don't just listen to it.
