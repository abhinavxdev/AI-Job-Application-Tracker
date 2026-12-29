# AI-powered job application tracker

## Overview

This application tracks job applications locally using SQLite and an Excel workbook, combining read-only Gmail polling, a deterministic local privacy gate, structured extraction via Groq + Pydantic, and an independent Streamlit dashboard.

## Architecture

```text
Gmail -> candidate search -> local privacy gate -> Groq -> Pydantic
                                                         |
                                              SQLite transaction
                                               /              \
                                   Excel export           Streamlit
                                                             |
                                                        manual entry
```

### Components

- `config/settings.py`: Pydantic settings loaded from `.env` and `JOB_TRACKER_*` environment variables.
- `services/gmail_service.py`: Read-only Gmail OAuth (`gmail.readonly`) and paginated candidate search with overlapping cursor support.
- `services/privacy_gate.py`: Deterministic local filter that blocks sensitive non-job content (OTP codes, financial/medical/order alerts) and redacts PII before Groq requests.
- `services/groq_service.py`: Structured JSON extraction via Groq, validated strictly with `ExtractedJobEvent`. Requires explicit `JOB_TRACKER_ENABLE_EXTERNAL_LLM=true` opt-in.
- `database/schema.py` & `database/repository.py`: Transactional SQLite persistence (`applications`, `emails`, `status_history`, `review_queue`, `sync_state`) with conservative matching, out-of-order status protection, and retryable failures.
- `services/excel_service.py`: Atomic multi-sheet `.xlsx` export via temporary file + `os.replace`.
- `services/worker.py` & `main.py`: Independent sync worker and APScheduler daemon (`--daemon`, `--once`, `--privacy-check`, `--auth-gmail`, `--export-only`, `--init-db`).
- `dashboard/app.py`: Streamlit dashboard for viewing applications, inspecting history, adding manual entries, and resolving ambiguous matches in the review queue. Never starts APScheduler.

> [!NOTE]
> `credentials/.gitkeep`, `data/.gitkeep`, and `logs/.gitkeep` are intentionally empty placeholder files so Git tracks those directories while `.gitignore` excludes your private OAuth secrets, database, workbook, and logs.

## Install

On Windows PowerShell:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python -m config.settings
python -m unittest discover -s tests -v
```

On macOS/Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
python -m config.settings
python -m unittest discover -s tests -v
```

## Usage

1. Place your Google Cloud OAuth Desktop Client JSON at `credentials/client_secret.json` (gitignored).
2. Authorize read-only Gmail access:
   ```bash
   python main.py --auth-gmail
   ```
3. Run a local privacy-gate check without sending anything to Groq:
   ```bash
   python main.py --privacy-check
   ```
4. Once you have reviewed `services/privacy_gate.py` and Groq's data policies, set `JOB_TRACKER_GROQ_API_KEY` and `JOB_TRACKER_ENABLE_EXTERNAL_LLM=true` in `.env`, then run a single sync or start the background worker:
   ```bash
   python main.py --once
   python main.py --daemon
   ```
5. Launch the Streamlit dashboard in a separate terminal:
   ```bash
   streamlit run dashboard/app.py
   ```


## Features

- Read-only Gmail polling for job-related emails.
- Local privacy gate that blocks sensitive non-job content and redacts PII before any LLM request.
- Structured extraction with Groq and strict Pydantic validation (explicit opt-in required).
- Transactional SQLite storage with status history and a review queue for ambiguous matches.
- Atomic multi-sheet Excel export.
- Streamlit dashboard for applications, history and manual entries.

## Tech stack

Python, Gmail API, Groq LLM, Pydantic, SQLite, Streamlit, APScheduler.

## Architecture diagram

```mermaid
flowchart LR
    G[Gmail read-only] --> S[Candidate search]
    S --> P[Local privacy gate]
    P --> L[Groq structured extraction]
    L --> V[Pydantic validation]
    V --> DB[(SQLite)]
    DB --> X[Excel export]
    DB --> UI[Streamlit dashboard]
```
