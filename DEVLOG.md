## Stage 1: Basic talking loop

- **Metric:** average release to first sound was 4.33s over 5 turns (ears 1.51s, brain 0.78s, mouth 1.98s).
- **Bugs:** a missing `await` sent a coroutine instead of audio. Whisper's lazy segments ran on the main loop and froze the server, with no error shown.
- **Takeaway:** an app can give the right answer and still block. Measure it, don't just listen to it.

## Stage 2: Streaming and voice detection

- **Metric:** average time from when I stopped speaking to first sound was 4.58s over 4 turns, including a 0.6s quiet wait. Without that wait it was about 3.98s, against 4.33s in Stage 1.
- **Bugs:** old audio was never cleared, so every turn repeated earlier ones. The last phrase of each reply was never sent to the voice. Neither showed an error.
- **Takeaway:** reset what belongs to one turn, and flush your buffers at the end. Streaming helps little when replies are short.

## Stage 3: Interrupting the agent

- **Metric:** it stopped about 162 ms after I started talking, over 4 interruptions. Average time to first sound was 4.36s over 5 turns, including the 0.6s quiet wait.
- **Bugs:** after an interruption, the page still thought a sound was playing, so later replies were silent. The server also saved the full reply to memory before I had heard it.
- **Takeaway:** something that can end in two ways needs the right clean-up for both. "Sent" doesn't mean "heard".
- **Still open:** background noise can interrupt the agent.

## Stage 4: Doing real tasks

- **Metric:** 4 of 4 task tests passed (book, refuse a double booking, cancel, ask for missing details), checked against the database.
- **Bugs:** a timeout cancelled the booking job, so the agent went silent. Cancelling never called `commit()`, so the agent said "cancelled" while the booking was still active.
- **Takeaway:** don't trust what the agent says, or even an "ok" from your own code. Check the database.

## Stage 5: Testing the agent automatically

- **Metric:** 3 of 3 scenarios passed (normal, correction, side-talk), checked against the database. First sound: 2.58s, 2.72s and 3.91s. It stopped 222 ms after I started interrupting. This is one run of each.
- **Bugs:** both were in the tester. It checked that the expected bookings existed but ignored extra ones, so side-talk could never fail on a wrong booking. The table was also emptied only once, so one test's bookings leaked into the next.
- **Takeaway:** test the tester. Each test needs a clean start, and it must be able to fail.

## Stage 6: Docker, Redis and Kafka

- **Metric:** all four programs (app, analytics, Redis, Kafka) start with one command. First sound was 4.21s in Docker, from one booking turn.
- **Bugs:** the app looked for Redis at `localhost`, which inside a container means the container itself. The analytics reader had no group name, so Kafka kept no bookmark and it read every old event again after a restart.
- **Takeaway:** containers find each other by name, and a reader needs a name to keep its place.
- **Not tested yet:** whether the conversation survives a page reload and an app restart.

## Stage 7: Prometheus and Grafana

- **Metric:** in one run of 7 turns, first sound was 3.2 to 6.3s, with a median of 3.6s. Six interruptions stopped in 164 to 169 ms.
- **Bugs:** the stop time was sent in milliseconds to a histogram that expects seconds, so the dashboard was stuck at 2.00 s. The "was interrupted" flag was never turned off, so every turn after the first interruption was counted as "after an interruption".
- **Takeaway:** a dashboard can be wrong without any error. Check it against numbers you wrote down yourself.
- **Not tested on its own yet:** the flag fix, because every run had several interruptions.

## Speed: a shorter wait before each reply

- **Metric:** in Docker, half of the normal replies now start in under about 2.2s (5 turns). Before, the median was 3.6s (7 turns). Replies after an interruption: about 1.9s (3 turns). It still goes quiet in under 0.2s.
- **What changed:**
  - The voice plays in small pieces as they arrive, instead of waiting for the whole phrase.
  - The server connects to Groq and the voice service while I am still talking.
  - Whisper starts during the 0.6s pause. If I go on talking, that text is thrown away.
  - The language model spends less time thinking before it answers.
- **Bug:** in the first test run, "make it 8 pm instead" booked 8 pm but left the 7 pm booking active. The instructions never said what to do when a booking changes. With that added, the test passed 3 of 3 times.
- **Takeaway:** a lot of the wait was work that could start earlier. Run the tests after a speed change too, because faster can also mean wrong.
- **Still open:** Whisper sometimes takes more than 1s (2 of 8 test turns), and I don't know why. It also misheard some words in one live talk. I haven't found out if the mic, the small `base.en` model or the speed changes caused it.
