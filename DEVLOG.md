## Stage 1: Basic talking loop

- **Metric:** average release to first sound was 4.33s over 5 turns (ears 1.51s, brain 0.78s, mouth 1.98s).
- **Bugs:** a missing `await` sent a coroutine instead of audio. Whisper's lazy segments ran on the main loop and froze the server, with no error shown.
- **Takeaway:** an app can give the right answer and still block. Measure it, don't just listen to it.

## Stage 2: Streaming and voice detection

- **Metric:** average time from when I stopped speaking to first sound was 4.58s over 4 turns, including a 0.6s quiet wait. Without that wait it was about 3.98s, against 4.33s in Stage 1.
- **Bugs:** old audio was never cleared, so every turn repeated earlier ones. The last phrase of each reply was never sent to the voice. Neither showed an error.
- **Takeaway:** reset what belongs to one turn, and flush your buffers at the end. Streaming helps little when replies are short.
