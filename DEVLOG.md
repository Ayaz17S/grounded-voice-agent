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

## Noise: fewer false interruptions and wrong words

- **Metric:**
  - Of 2,000 recorded noise clips, 44 interrupted the agent, down from 196. This was the first version, with `base.en`.
  - Of 12 quieter background voices, the agent answered none, down from 9. All 16 sentences from the main speaker got through.
  - In Docker, with noise around me: half of the normal replies started in under about 2.6s (3 turns), and stops took about 0.35s. Very few turns, so this is only a rough guide.
- **What changed:**
  - On a sound, the agent lowers its voice and keeps talking while it checks. My first version paused completely, which chopped up the speech.
  - It learns how loud I usually am and ignores much quieter voices. I also turned off the browser setting that makes quiet sounds louder.
  - Whisper makes up words when it hears noise, such as "Yeah" for a sneeze. Its own scores show when it is guessing, and those words are now ignored.
  - If I pause and then carry on before hearing a reply, both parts become one sentence. In pieces, `small.en` got 16% of words wrong. Joined, 3%.
  - If I interrupt and it can't understand me, it says "Sorry, could you say that again?"
  - I moved from `base.en` to `small.en`. Whisper now gets 15s of sound to work on instead of 30s, so listening takes about 0.3s instead of 1.1 to 1.4s.
- **Bugs:** after an interruption the speaker stayed paused, because `flush` never called `speaker.resume()`, so every later reply was silent. The noise check used `>` where it needed `<`, so clear words like "stop" were treated as noise.
- **Takeaway:** a higher speech threshold blocks noise, but it blocks "stop" too. It worked better to react at once and decide a moment later. Limits also belong to one model: the ones for `base.en` let too much noise through with `small.en`.
- **The cost:** stopping fully takes about 0.35s, up from under 0.2s.
- **Tests:** `short_stop` and `sneeze` each passed once with the real language model.
- **Still open:** loud noise close to me still causes wrong words.

## Voice: a distortion bug

- **Problem:** the agent's voice had been unclear since the speed work. The same voice saved straight to a file sounded clear, so the fault had to be in my code.
- **Bug:** the MP3 decoder gave samples as whole numbers up to 32767, but my code expected -1 to 1 and cut off everything above 1. In a test with that clear file, about 80% of the samples ended up at full volume.
- **Fix:** use the `mp3float` decoder, which gives -1 to 1. In a Chrome test, the sound now matches the clear file almost exactly.
- **Takeaway:** test each part alone. One clear file showed that the voice service was fine. No error appeared, because distorted sound is still sound.
- **New check:** `eval.py` now fails if the voice is distorted. It also no longer reports a pause inside a sentence as a slow stop.

## Bookings: free times, for any business

- **Metric:** 25 of 25 booking tests passed. They need no language model. All 6 voice tests passed once each, with a scripted stand-in for the language model and a different voice.
- **What changed:**
  - The agent says which times are free. If one is taken, it offers the nearest ones.
  - It reads the booking back, and saves it only after I have heard all of it and answered. The code writes that sentence, not the language model.
  - Opening hours, tables or doctors, and booking lengths moved into a settings file. The same code now runs a restaurant and a clinic.
  - Several tables can be booked at the same time. Moving a booking keeps its number.
  - I removed the pretend 1.5s booking delay.
- **Bugs:**
  - The clash check used `<=` where it needed `<`. A table booked until 8:30 was not free at 8:30.
  - `save()` looked for a free table first and locked the database after. Two people could both see the last table as free, and both got it. The lock has to come before the look.
- **Found while testing with a copy of the language model:** when I asked for the evening, it offered noon. When I corrected a booking that wasn't saved yet, it asked for a booking number. Both are fixed.
- **Takeaway:** checking and saving have to be one step that nobody can get in between. And if something must always be true, put it in the code, not in the instructions to the language model.
- **Still open:** not tried yet with the real language model on Groq or with my own mic. Anyone who knows a booking number can cancel or move that booking.

## Tests on every push

- **Metric:** 37 tests pass in about a second, up from 25. They use no Groq requests.
- **What changed:**
  - 12 new tests cover the conversation: remembering only the words that were heard, joining a split sentence, ignoring words Whisper doubts, and not losing a booking when interrupted.
  - Whisper, the language model and the voice are replaced by stand-ins that give fixed answers.
  - GitHub runs all the tests after every push. It also builds the Docker image and checks that the app loads inside it.
- **How the tests were tested:** the app was broken on purpose in 8 ways, and each time at least one test failed.
- **Takeaway:** a test that has never failed proves little. An `async` test inside a plain `TestCase` never runs, but still counts as passed. It needs `IsolatedAsyncioTestCase`.
- **Still open:** the real Whisper, language model and voice are only checked by `eval.py`, which GitHub doesn't run.

## Owner page with a login

- **Metric:** 58 tests pass, up from 37. The page was also clicked through in Chrome, on a computer and at phone size.
- **What changed:**
  - The owner logs in at `/owner` and can see, add, change and cancel bookings.
  - The owner sets opening hours and days off. They are kept in the database, and the agent uses them from the next question on.
  - Bookings that no longer fit new hours are kept and marked, so the owner can call those people.
  - The customer page used to list everyone's bookings by name. Now it shows only what was booked in that tab.
- **How the login works:** the password is in `.env`. After a login the browser gets a random token in a cookie that scripts can't read. The database only has a hash of it, mixed with the password, so a new password logs everyone out. After 5 wrong tries, that address has to wait 15 minutes.
- **Takeaway:** hiding names on the page is not enough. The address that sent them to the page had to go too.
- **Still open:** by voice, anyone who knows a booking number can still hear, move or cancel that booking.
