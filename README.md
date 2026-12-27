# Grounded Voice Agent

A voice agent you can talk to in your browser. It takes bookings for a small restaurant with one table. You can interrupt it at any time, and it checks a real database before it says a booking is made.

![The agent page: a plate that draws the conversation around its rim, next to the transcript and the bookings](docs/agent.png)

*Screenshot from a test run, with recorded speech and made-up replies.*

## What it does

- **Knows when you are done talking.** There is no button to hold. It waits for 0.6 seconds of silence, then answers.
- **Stops when you talk over it.** It usually goes quiet in under 0.2 seconds.
- **Remembers only what you heard.** If you cut it off, the words that never played are left out of its memory.
- **Does real work.** It makes and cancels bookings in SQLite. The database refuses two bookings for the same day and time.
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
    Tools <--> DB[(SQLite)]
```

The browser and the server talk over one WebSocket. The reply is spoken phrase by phrase, and each phrase is sent in small pieces, so you hear the start while the rest is still being made.

To keep the wait short, some work starts before you finish. The server connects to the language model and the voice service while you are still talking, and Whisper starts on your words during the pause. If you go on talking, that early text is thrown away.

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
   WHISPER_MODEL=base.en
   TTS_VOICE=en-US-AriaNeural
   ```

2. Start everything:

   ```powershell
   docker compose up --build
   ```

3. Open the agent in Chrome or Edge, press **Start talking**, and allow the microphone.

| Page | Address |
| --- | --- |
| Agent | http://localhost:8000 |
| Dashboard | http://localhost:3000 |
| Prometheus | http://localhost:9090 |

The first start is slower, because it downloads the Whisper model. Headphones help: without them, the agent can hear itself or the room and stop by mistake.

Things to try:

- "Book a table for John tomorrow at 7 pm."
- "Actually, make it 8 pm instead." (say it while the agent is speaking)
- "Cancel booking number 3."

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

The tester plays recorded speech to the real server, then checks the database. What the agent *says* doesn't count.

```powershell
.\.venv\Scripts\python.exe eval.py              # every test once
.\.venv\Scripts\python.exe eval.py side_talk    # one test
.\.venv\Scripts\python.exe eval.py --runs 3     # every test three times
```

| Test | What happens | What must be in the database |
| --- | --- | --- |
| `normal` | The user books a table for 7 pm | One booking, at 7 pm |
| `correction` | The user interrupts with "make it 8 pm" | One booking, at 8 pm |
| `side_talk` | The user talks to someone else | Nothing |

The tester starts its own server and uses its own database, so your bookings are safe. It does use your Groq requests: about 7 for each full run.

## Results so far

| What | Result | Measured on |
| --- | --- | --- |
| First sound after you stop talking, before the speed work | Half the turns under 3.6 s | 7 turns in Docker |
| The same, after the speed work | Half the turns under about 2.2 s, 95% under about 2.5 s | 5 normal turns in Docker |
| First sound when your turn follows an interruption | Half the turns under about 1.9 s | 3 turns in Docker |
| Time to go quiet when interrupted | Half the stops under about 175 ms | 3 interruptions in Docker |
| Automatic tests passed | 8 of 8 | `normal` once, `correction` 3 times, `side_talk` 4 times |

The "about" numbers are read from the dashboard, which estimates them. For a booking, the first sound is a short "One moment, let me check that", so the real answer comes later.

These are small samples from one PC, so read them as a rough guide. [DEVLOG.md](DEVLOG.md) has the numbers and the bugs from every stage.

## Known problems

- **Noise can interrupt it.** A cough or a voice in the room can stop the agent in the middle of a reply.
- **Replies are slow.** Turning text into speech is usually the slowest step, at 1.3 to 2.6 seconds.
- **It runs on your PC only.** There is no login, so don't put it on the open internet as it is.

## Where things are

```
app/
  main.py        the server, and what happens in each turn
  vad.py         notices when you start and stop talking
  stt.py         speech to text (Whisper)
  llm.py         the language model and its instructions
  clauses.py     cuts the reply into phrases to speak
  tts.py         text to speech
  tools.py       the booking actions the model may ask for
  db.py          the bookings database
  session.py     one conversation: its state and what was heard
  store.py       saves conversations in Redis
  events.py      sends events to Kafka
  analytics.py   reads the events from Kafka
  metrics.py     the numbers Prometheus collects
static/          the web page
monitoring/      Prometheus and Grafana settings
scenarios/       recorded speech for the tests
eval.py          the automatic tester
```

## Built in stages

1. A basic talking loop
2. Streaming, and noticing when you stop talking
3. Interruptions
4. Bookings with tools and SQLite
5. Automatic tests
6. Docker, Redis and Kafka
7. Prometheus and Grafana

## Ideas used

- [Freeze-Omni](https://arxiv.org/abs/2411.00774): keep the language model as it is, and build around it
- [TurnGuide](https://arxiv.org/abs/2508.07375): turn-taking, and planning speech in text
- [Evaluating Real-Time Voice Agents](https://arxiv.org/abs/2609.30798): check real outcomes, not just words

The page uses the [Gabarito](https://github.com/naipefoundry/gabarito) font, under the SIL Open Font License (`static/fonts/OFL.txt`).
