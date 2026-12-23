# Grounded Voice Agent

A real-time voice agent built in stages, from a simple talking loop to a
measured, interruptible agent that completes real tasks.

**Current stage: 1 - basic talking loop (push-to-talk, no streaming)**

## Run (Windows PowerShell, 64-bit Python 3.12 or 3.13)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env    # then add your LLM_API_KEY
.\.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000 --no-access-log
```

Open http://localhost:8000.

## Ideas used

- Freeze-Omni (arXiv:2411.00774): keep the LLM frozen, build around it
- TurnGuide (arXiv:2508.07375): turn-taking and planning speech in text
- Evaluating Real-Time Voice Agents (arXiv:2609.30798): check real outcomes
