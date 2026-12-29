<div align="center">

# Sahakara — Golden-Hour Cybercrime Intake

**Multilingual voice, text & screenshot intake assistant aligned with India's NCRP (`cybercrime.gov.in`).**

![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688?logo=fastapi&logoColor=white)
![Gnani.ai](https://img.shields.io/badge/Gnani.ai-Prisma%20v3.0%20%2B%20Timbre%20v3.0-6C5CE7)
![Supabase](https://img.shields.io/badge/Supabase-Postgres%20%2B%20Storage-3ECF8E?logo=supabase&logoColor=white)
![Telegram Bot](https://img.shields.io/badge/Telegram-Bot%20API-26A5E4?logo=telegram&logoColor=white)

</div>

---

Sahakara helps distressed cybercrime victims file structured, NCRP-aligned reports within the **golden hour** via Telegram using their **native Indian language** (voice notes, text, and screenshots). It masks sensitive IDs, hashes raw evidence for chain of custody, extracts details with a two-step Vision OCR → Reasoning pipeline, confirms details with the applicant via inline buttons, persists everything in Supabase, and sends back an **aesthetic A4 PDF acknowledgement receipt** paired with natural voice replies.

---

## Architecture & Intake Flow

```mermaid
flowchart TD
    A["Telegram User (Voice / Text / Screenshot)"] --> B["FastAPI Webhook (/webhook/telegram)"]
    B --> C["Per-Chat Lock + Raw Evidence Capture\n(SHA-256 + Supabase Storage + raw_ingest_events)"]
    C --> D["Gnani Prisma v3.0 STT\n(<=25s mono WAV chunk-loop + ITN + indic-auto)"]
    D --> E["ID/PII Masking & NCRP Sanitizer\n(Masks Aadhaar/PAN/Cards; preserves UTR)"]
    E --> F["Two-Step AMD Token Lab VLM\n1) Vision OCR & Doc Classification\n2) Reasoning with IST Date/Day/Time & Sliding Window"]
    F --> G{"Strict NCRP Mandatory Check\n(Name + National ID + Details + Evidence\n+ Financial Fields)"}
    G -- "Missing fields" --> H["Adaptive Native-Language Follow-Up\n+ Timbre v3.0 Voice Note"]
    G -- "All mandatory captured" --> I["Case Review Card\nInlineKeyboard: Confirm & Submit / Edit"]
    I -- "confirm_case callback" --> J["Persist to cybercrime_cases\n+ case_audit_log"]
    J --> K["Generate A4 PDF Receipt (pypdf)\n+ Native Confirmation Voice Note"]
```

---

## Key Features

- **Multilingual Voice & Text (Gnani.ai)** — Prisma v3.0 REST chunk-loop (`<=25s` mono WAV normalization, handles Telegram `.oga`), automatic language detection across 10 Indian languages, ITN digit normalization (`format="transcribe"`), and Timbre v3.0 voice replies with subtle `<exhales>`, `<pauses>`, and `<slow>` audio tags.
- **Two-Step Vision OCR → Reasoning (AMD Token Lab)** — Attached images are OCR-read and classified first (`national_id`, `transaction_evidence`, `suspect_photo`, `other`) with PII masked immediately, then reasoned over together with transcripts, conversation history, and live IST date/weekday/time (`+05:30`).
- **Privacy & Chain of Custody** — Redacts Aadhaar, PAN, card numbers, and bank account numbers (while preserving 12-digit UTRs), strips disallowed NCRP characters (`#$@^*`'~|!`), computes SHA-256 hashes on raw bytes, and writes immutable records to `raw_ingest_events` and `case_audit_log`.
- **Strict NCRP Mandatory Intake** — Requires applicant name (persisted per Telegram ID), National ID photo (`<=5 MB`, `.jpg/.jpeg/.png`), incident date/time & details, evidence screenshot (`<=10 MB`), and financial fields (bank/wallet, UTR, transaction date, fraud amount).
- **Interactive Telegram UX** — Lower-left persistent **`/new_case`** menu button, previous **`GH-XXXXXXXX`** case status lookup (scoped strictly to the owner's `chat_id`), `✅ Confirm & Submit` / `✏️ Edit / Add More` inline buttons, and per-chat concurrency locking so simultaneous photo uploads never overwrite each other.
- **PDF Acknowledgement Receipt (`pypdf`)** — Automatically generates and sends a clean, single-page A4 complaint receipt PDF upon confirmation (with 1930 / `cybercrime.gov.in` emergency guidance).
- **Persistent Supabase Backend (+ Local Fallback)** — Postgres tables with RLS, append-only chain-of-custody triggers, retry helper, and an in-memory 6-message sliding window hydrated from Postgres. Leaves Supabase blank? It seamlessly falls back to in-memory demo mode.

---

## Project Structure

```text
golden-hour-intake/
├── deploy.sh                        # One-command macOS setup, launch, ngrok & webhook script
├── requirements.txt                 # Pinned Python 3.12 dependencies
├── .env.example                     # Environment variable template
├── test_mvp.py                      # Offline smoke checks
├── supabase/
│   └── schema.sql                   # Postgres schema, RLS, triggers & storage bucket
└── app/
    ├── config.py                    # Pydantic settings & .env loader
    ├── schemas.py                   # NCRP-aligned Pydantic models
    ├── main.py                      # FastAPI app, Telegram webhook, callbacks & /api/intake/test
    └── services/
        ├── masking.py               # PII/ID masking, SHA-256 hashing & NCRP sanitizer
        ├── stt_tts.py               # Gnani Prisma v3.0 chunk-loop STT + Timbre v3.0 TTS
        ├── vlm_extractor.py         # Two-step Vision OCR → Reasoning + native reply generator
        ├── validator.py             # Strict NCRP mandatory readiness validator
        ├── storage.py               # Supabase storage/DB client, retries & sliding window
        ├── telegram_client.py       # Telegram Bot API helpers (voice, doc, menus, callbacks)
        ├── pdf_receipt.py           # Pure pypdf A4 complaint acknowledgement generator
        └── pipeline.py              # End-to-end orchestrator + per-chat lock + GH- lookup
```

---

## Quick Start (macOS — Recommended)

`deploy.sh` installs **Homebrew** (if missing), **Python 3.12**, **`ffmpeg`**, **`ngrok`**, copies `.env.example` → `.env`, creates `.venv`, installs `requirements.txt` (including `pydub` and `pypdf`), starts `uvicorn` + `ngrok`, and automatically registers your Telegram webhook.

```bash
git clone <your-repo-url>
cd golden-hour-intake
chmod +x deploy.sh

# First run: setup only so you can paste API keys into .env
./deploy.sh --setup-only

# Fill in your keys in .env (see table below), then launch everything:
./deploy.sh
```

> **Tip:** Press `Ctrl+C` to stop both `uvicorn` and `ngrok` cleanly. Override the port anytime with `PORT=8080 ./deploy.sh`.

---

## Manual Setup

### macOS / Linux

```bash
# 1. System prerequisites
brew install python@3.12 ffmpeg ngrok        # macOS (use apt on Ubuntu/Debian)

# 2. Environment file
cp .env.example .env                        # Fill in your API keys

# 3. Python 3.12 virtual environment (avoid 3.13/3.14; pydub needs audioop)
python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

# 4. Run the API server
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

### Windows (PowerShell)

```powershell
# 1. Prerequisites: Python 3.12, ffmpeg, ngrok (e.g. via winget)
winget install Gyan.FFmpeg Ngrok.Ngrok

# 2. Environment file
Copy-Item .env.example .env

# 3. Virtual environment (using uv or python 3.12)
uv venv --python 3.12
.venv\Scripts\activate
uv pip install -r requirements.txt

# 4. Run API server (Terminal 1)
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

# 5. Start ngrok (Terminal 2 — restart shell after installing ngrok)
ngrok config add-authtoken <YOUR_NGROK_TOKEN>
ngrok http 8000

# 6. Register Telegram webhook (replace placeholders)
Invoke-RestMethod -Uri "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/setWebhook" `
  -Method Post -Body @{ url = "https://<YOUR_NGROK_URL>/webhook/telegram" }
```

---

## Environment Variables (`.env`)

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `GNANI_API_KEY` | Yes | — | Gnani.ai API key for Prisma v3.0 STT & Timbre v3.0 TTS |
| `STT_LANGUAGE_CANDIDATES` | No | `hi-IN,en-IN,kn-IN,ta-IN` | 2–4 comma-separated candidate language hints for `indic-auto` |
| `AMD_TOKENLAB_API_KEY` | Yes | — | AMD Token Lab OpenAI-compatible API key |
| `AMD_TOKENLAB_BASE_URL` | No | `https://api.tokenlab.amd.com/v1` | Token Lab base URL |
| `AMD_VLM_MODEL` | No | `Qwen4-35B-A3B` | Vision model (e.g. `Gemma-4-31B-IT`, `Qwen4-35B-A3B`) |
| `TELEGRAM_BOT_TOKEN` | Yes | — | Bot token from [@BotFather](https://t.me/BotFather) |
| `SUPABASE_URL` | No | *(blank)* | **Root** project URL (`https://<ref>.supabase.co`, **no** `/rest/v1/`) |
| `SUPABASE_SERVICE_ROLE_KEY` | No | *(blank)* | Server-side `service_role` key (keep strictly secret!) |
| `SUPABASE_BUCKET` | No | `cybercrime-evidence` | Private Supabase Storage bucket name |
| `MAX_FOLLOWUP_LOOPS` | No | `2` | Follow-up tuning limit |
| `VLM_MAX_CONCURRENT` | No | `4` | Concurrency cap for Token Lab requests |

> Leaving `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` blank enables instant in-memory demo mode.

---

## Supabase Database Setup

1. Create a new project at [supabase.com](https://supabase.com).
2. Open **SQL Editor → New query**, paste the full contents of [`supabase/schema.sql`](supabase/schema.sql), and click **Run**.
3. Verify the following are created:
   - **Tables (all with RLS enabled):** `raw_ingest_events`, `cybercrime_cases`, `case_audit_log`, `applicant_profiles`, `case_conversations`.
   - **Append-only triggers:** `UPDATE`/`DELETE` blocked on `raw_ingest_events` and `case_audit_log`.
   - **Private Storage bucket:** `cybercrime-evidence`.
4. Copy **Project URL** (root only) and **`service_role` key** from **Project Settings → API** into `.env`, then restart `uvicorn`.

*(Re-running `supabase/schema.sql` is idempotent and safe for existing deployments.)*

---

## Using the Bot & Local Testing

### Telegram Bot Commands & Flow
1. Send any voice note, text message (any supported Indian language), or screenshot — Sahakara asks for all missing mandatory NCRP details.
2. Upload a **National ID photo** (`.jpg/.jpeg/.png`, `<=5 MB`) and **payment/evidence screenshot** (`<=10 MB`) — Vision OCR reads text first, masks ID numbers, and merges facts automatically.
3. Once all mandatory fields are ready, review the **Case Review** card and tap **`✅ Confirm & Submit`** (or **`✏️ Edit / Add More`**) to receive your official **A4 PDF receipt** + confirmation voice note.
4. Tap the lower-left **Menu → `/new_case`** (or type `NEW_CASE`) to start a new report while keeping your saved name and preferred language.
5. Type any previous case ID (e.g. `GH-ABCD1234`) to check its status securely (scoped to your Telegram chat ID).

### Swagger UI (Local Testing Without Telegram)
Open `http://127.0.0.1:8000/docs` and test **`POST /api/intake/test`** with text, audio, and/or image uploads directly from the browser.

---

## Troubleshooting

- **`pydantic-core` fails to build / asks for Rust or C++ linker:** You are using Python 3.13/3.14. Recreate `.venv` with **Python 3.12** (`pydub` also requires `audioop`, removed in Python 3.13+).
- **Audio fails to process or `.oga` error:** Ensure `ffmpeg` is installed (`ffmpeg -version`).
- **Supabase `404 Not Found` / `Missing response (204)`:** Make sure `SUPABASE_URL` is `https://<ref>.supabase.co` with **no** `/rest/v1/` suffix.
- **`ngrok` not found after install:** Restart your terminal shell so the updated `PATH` loads, then verify with `ngrok version`.
- **`.env` changes not picked up:** Restart `uvicorn` (`get_settings()` and `get_supabase()` are cached at process startup).

---

<div align="center">

**Emergency Cybercrime Assistance (India):** Call **1930** or report directly at [cybercrime.gov.in](https://cybercrime.gov.in)

</div>
