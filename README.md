# Grounded Voice Agent

[![Tests](https://github.com/Ayaz17S/grounded-voice-agent/actions/workflows/tests.yml/badge.svg)](https://github.com/Ayaz17S/grounded-voice-agent/actions/workflows/tests.yml)

A voice receptionist you can talk to in your browser. It tells people which times are free and takes their bookings. A settings file decides which business it works for: a restaurant and a clinic are included. You can interrupt it at any time, and it saves to a real database before it says a booking is made.

![The agent page: a plate that draws the conversation around its rim, next to the transcript and the free times](docs/agent.png)

*Screenshot from a test run, with recorded speech and made-up replies.*

## What it does

- **Knows when you are done talking.** There is no button to hold. It waits for 0.6 seconds of silence, then answers. If you were only pausing and carry on before you hear a reply, it joins both parts into one sentence.
- **Stops when you talk over it.** It lowers its voice in about 0.2 seconds and stops in about 0.35.
- **Ignores most noise.** A cough or a voice across the room makes it lower its voice for a moment, but most of the time it carries on.
- **Remembers only what you heard.** If you cut it off, the words that never played are left out of its memory.
- **Knows what is free.** It offers up to three times. If the one you want is taken, it offers the nearest ones, or the next day with room.
- **Reads the booking back.** Nothing is saved until you have heard all the details and answered. The code writes that sentence, not the language model, so you hear exactly what will be saved.
- **Never gives the last place away twice.** If two people want the last table at the same moment, one of them has to wait, and is then offered another time.
- **Works for other businesses.** Opening hours, tables or doctors, and how long a booking takes are in one file.
- **Has a page for the owner.** Behind a password, the owner sees, adds, changes and cancels bookings, and sets opening hours and days off. The agent uses new hours at once. Customers never see other people's names on their page.
- **Remembers you after a page reload.** With Redis running, a conversation is kept for an hour after its last change.
- **Measures itself.** Every turn is timed and shown on a Grafana dashboard.

## How it works

```mermaid
flowchart LR
    Mic[Your microphone] --> VAD[Silero<br>are you speaking?]
    VAD --> STT[Whisper<br>speech to text]
    STT --> LLM[Language model<br>decides what to say or do]
    LLM --> TTS[edge-tts<br>text to speech]
    TTS --> Speaker[Your speakers]
    LLM <--> Tools[Booking tools]
    Settings[Business settings] --> Tools
    Tools <--> DB[(SQLite)]
```

The browser and the server talk over one WebSocket. The reply is spoken phrase by phrase, and each phrase is sent in small pieces, so you hear the start while the rest is still being made.

To keep the wait short, some work starts before you finish. The server connects to the language model and the voice service while you are still talking, and Whisper starts on your words during the pause. If you go on talking, that early text is thrown away.

When it hears a sound while it is speaking, it lowers its voice and checks three things: does it sound like speech, is it about as loud as you usually are, and is Whisper sure of the words? Only then does it stop. Whisper makes up words when it hears noise, so words it doubts are never answered.

A booking takes two steps. First, the language model asks for a booking, and the code checks that the time is free and reads the details out. After your yes, the code checks again and saves it, while anyone else who wants to save has to wait.

Around that loop, in Docker:

| Part | Job |
| --- | --- |
| Redis | Keeps each conversation, so a reload doesn't lose it |
| Kafka | Carries events such as "turn started" to other programs |
| Analytics | A small program that reads those events and prints running totals |
| Prometheus | Collects the timings from the app every 5 seconds |
| Grafana | Draws the timings as a dashboard |

## Run it with Docker

You need [Docker Desktop](https://www.docker.com/products/docker-desktop/) and a [Groq API key](https://console.groq.com/keys).

1. Create a file named `.env` in the project folder. Never commit it.

   ```
   LLM_API_KEY=your_groq_key
   LLM_BASE_URL=https://api.groq.com/openai/v1
   LLM_MODEL=openai/gpt-oss-20b
   WHISPER_MODEL=small.en
   TTS_VOICE=en-US-AriaNeural
   BUSINESS=restaurant
   OWNER_PASSWORD=choose_your_own_password
   ```

   The owner password needs at least 10 characters. Use letters and numbers only, because Docker reads a `$` in this file in its own way. Without a password, the owner page stays shut.

2. Start everything:

   ```powershell
   docker compose up --build
   ```

   `small.en` hears better than `base.en`, but takes longer. If replies feel slow on your PC, try `base.en`.

3. Open the agent in Chrome or Edge, press **Start talking**, and allow the microphone.

| Page | Address |
| --- | --- |
| Agent | http://localhost:8000 |
| Owner page | http://localhost:8000/owner |
| Dashboard | http://localhost:3000 |
| Prometheus | http://localhost:9090 |

The first start is slower, because it downloads the Whisper model. Headphones help: without them, the agent can hear itself or the room and stop by mistake.

Things to try:

- "Which times are free tomorrow evening for two?"
- "Book a table for two for John tomorrow at 7 pm."
- "Actually, make it 8 pm instead." (say it while the agent is speaking)
- "Yes, please."
- "Cancel booking number 3."

## Use it for another business

Set `BUSINESS=clinic` in `.env` and start the app again. It now books visits with two doctors.

For your own business, copy `businesses/restaurant.toml` or `businesses/clinic.toml` to a new file, such as `businesses/salon.toml`, change it, and set `BUSINESS=salon`. With Docker, start it with `docker compose up --build`, so the new file is included. In the file you set:

- the opening hours, and days off
- what people can book, and how many minutes each takes
- what gets taken by a booking: tables with seats, or people such as doctors, with their own hours if needed
- anything else the agent should know, and what the page says

Once the owner saves opening hours or days off on the owner page, those are used instead of the ones in the file. Each business only sees its own bookings. The two included businesses are made up.

## Run it without Docker

This runs the agent alone, with no Redis, Kafka or dashboard. It needs 64-bit Python 3.12 or 3.13, and the same `.env` file.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000 --no-access-log
```

## The dashboard

![The Grafana dashboard: waiting times at the top, time per step in the middle, how turns ended at the bottom](docs/dashboard.png)

*Screenshot with made-up numbers.*

It answers three questions: how long you wait, which step takes the time, and how the turns ended. "95% are under" means that 95 out of 100 turns were faster than that number. With only a few turns, trust the "half the turns" number more.

## Test it

These tests check the booking rules, the owner page and its login, and the conversation: interruptions, noise, and saving only after a yes. Whisper, the language model and the voice are replaced by stand-ins, so they take a few seconds and use no Groq requests:

```powershell
.\.venv\Scripts\python.exe -m unittest
```

GitHub runs them after every push, and also checks that the Docker image builds and the app loads inside it. The steps are in `.github/workflows/tests.yml`.

The voice tester plays recorded speech to the real server, then checks the database. What the agent *says* doesn't count.

```powershell
.\.venv\Scripts\python.exe eval.py              # every test once
.\.venv\Scripts\python.exe eval.py side_talk    # one test
.\.venv\Scripts\python.exe eval.py --runs 3     # every test three times
```

| Test | What happens | What must be in the database |
| --- | --- | --- |
| `normal` | The user books a table for 7 pm and says yes | One booking, at 7 pm |
| `correction` | The user interrupts with "make it 8 pm", then says yes | One booking, at 8 pm |
| `short_stop` | The user pauses for 0.8 s in the middle of the sentence, then says yes | One booking, at 7 pm |
| `no_yes` | The user asks for a table but never says yes | Nothing |
| `side_talk` | The user talks to someone else | Nothing |
| `sneeze` | Someone sneezes while the agent is speaking | Nothing, and the agent must not stop |

The tester starts its own server and uses its own database, so your bookings are safe. It does use your Groq requests: about 11 for each full run.

## Results so far

| What | Result | Measured on |
| --- | --- | --- |
| First sound after you stop talking, before the speed work | Half the turns under 3.6 s | 7 turns in Docker |
| The same, after the speed work | Half the turns under about 2.2 s, 95% under about 2.5 s | 5 normal turns in Docker |
| First sound when your turn follows an interruption | Half the turns under about 1.9 s | 3 turns in Docker |
| First sound with the noise checks and `small.en` | Half the turns under about 2.6 s | 3 normal turns in Docker |
| Time to go quiet when interrupted | Half the stops under about 350 ms | One short run in Docker, with noise in the room |
| Quieter voices in the background that the agent answered | 0 of 12, down from 9 of 12 | Recordings with machine noise, played into Chrome, with `base.en` |
| Wrong words when a sentence has two pauses in it | 3%, down from 16% | 40 recorded sentences, joined and in pieces, with `small.en` |
| Booking rule tests passed | 25 of 25 | No language model needed |
| Voice tests after the booking changes | 6 of 6 | Each test once, with a scripted stand-in for the language model and a different voice |
| Voice tests before the booking changes | 10 of 10 | `normal` once, `correction` 3 times, `side_talk` 4 times (all before the noise work), `short_stop` and `sneeze` once each |

The "about" numbers are read from the dashboard, which estimates them. In these runs, a booking started with a short "One moment, let me check that", so the real answer came later. Bookings are no longer slowed down on purpose, so you should rarely hear that now.

These are small samples from one PC, so read them as a rough guide. [DEVLOG.md](DEVLOG.md) has the numbers and the bugs from every stage.

## Known problems

- **Some noise still gets through.** A background voice as loud as yours can interrupt it. Loud noise close to you makes it mishear words.
- **Replies take 2 to 3 seconds.** The language model and turning text into speech each take most of a second.
- **It runs on your PC only.** The owner page has a login, but the app has no HTTPS yet, so don't put it on the open internet as it is.
- **Anyone can cancel or move a booking if they know its number.** It doesn't check the name yet.

## Where things are

```
app/
  main.py        the server, and what happens in each turn
  vad.py         notices when you start and stop talking
  stt.py         speech to text (Whisper)
  llm.py         the language model and its instructions
  clauses.py     cuts the reply into phrases to speak
  tts.py         text to speech
  tools.py       the booking actions the model may ask for, and the read-back
  bookings.py    the booking rules: what is free, and saving safely
  business.py    reads the settings of the business
  owner.py       the owner page: login, bookings and opening hours
  db.py          the bookings database
  session.py     one conversation: its state and what was heard
  store.py       saves conversations in Redis
  events.py      sends events to Kafka
  analytics.py   reads the events from Kafka
  metrics.py     the numbers Prometheus collects
businesses/      one settings file for each business
static/          the web pages, for customers and for the owner
monitoring/      Prometheus and Grafana settings
scenarios/       recorded speech for the tests
tests/           tests for the booking rules, the conversation and the owner page
eval.py          the automatic voice tester
```

## Built in stages

1. A basic talking loop
2. Streaming, and noticing when you stop talking
3. Interruptions
4. Bookings with tools and SQLite
5. Automatic tests
6. Docker, Redis and Kafka
7. Prometheus and Grafana
8. Speed: a shorter wait before each reply
9. Noise: fewer false interruptions and fewer wrong words
10. Bookings: free times, a read-back before saving, and any business
11. Tests for the conversation, run by GitHub after every push
12. An owner page with a login

## Ideas used

- [Freeze-Omni](https://arxiv.org/abs/2411.00774): keep the language model as it is, and build around it
- [TurnGuide](https://arxiv.org/abs/2508.07375): turn-taking, and planning speech in text
- [Evaluating Real-Time Voice Agents](https://arxiv.org/abs/2609.30798): check real outcomes, not just words

The page uses the [Gabarito](https://github.com/naipefoundry/gabarito) font, under the SIL Open Font License (`static/fonts/OFL.txt`). The sneeze in the tests is a free recording, credited in `scenarios/CREDITS.txt`.
