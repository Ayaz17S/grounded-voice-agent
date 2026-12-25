# Grounded Voice Agent

A real-time voice agent built in stages, from a simple talking loop to a
measured, interruptible agent that completes real tasks.

**Current stage: 7 - Prometheus and Grafana**

## Run (Windows PowerShell, 64-bit Python 3.12 or 3.13)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Create a file named `.env` (never commit it):

```
LLM_API_KEY=your_groq_key
LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_MODEL=openai/gpt-oss-20b
WHISPER_MODEL=base.en
TTS_VOICE=en-US-AriaNeural
```

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000 --no-access-log
```

Open http://localhost:8000 in Chrome or Edge.

## Run everything in Docker

With Docker Desktop running and the `.env` file from above in place:

```powershell
docker compose up --build
```

This starts the app, Redis (conversations), Kafka (events) and a small
analytics program that reads the events. Open http://localhost:8000.

Prometheus collects numbers from the app every 5 seconds, and Grafana draws them:

- Dashboard: http://localhost:3000
- Prometheus: http://localhost:9090

## Test it

```powershell
.\.venv\Scripts\python.exe eval.py              # every scenario once
.\.venv\Scripts\python.exe eval.py side_talk    # one scenario
.\.venv\Scripts\python.exe eval.py --runs 3     # every scenario three times
```

The tester starts its own server and uses its own database.

## Ideas used

- Freeze-Omni (arXiv:2411.00774): keep the LLM frozen, build around it
- TurnGuide (arXiv:2508.07375): turn-taking and planning speech in text
- Evaluating Real-Time Voice Agents (arXiv:2609.30798): check real outcomes
