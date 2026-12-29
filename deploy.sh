#!/usr/bin/env bash
# Sahakara — Golden-Hour Cybercrime Intake
# End-to-end macOS setup & launch script.
# Usage:
#   chmod +x deploy.sh && ./deploy.sh
#   ./deploy.sh --setup-only   # Install deps & configure .env without starting servers
#   PORT=8080 ./deploy.sh      # Override default port (8000)

set -euo pipefail

# --- Styling ---
BOLD="\033[1m"
GREEN="\033[0;32m"
YELLOW="\033[0;33m"
RED="\033[0;31m"
CYAN="\033[0;36m"
RESET="\033[0m"

info()  { printf "${CYAN}[INFO]${RESET} %s\n" "$*"; }
ok()    { printf "${GREEN}[OK]${RESET} %s\n" "$*"; }
warn()  { printf "${YELLOW}[WARN]${RESET} %s\n" "$*"; }
fail()  { printf "${RED}[ERROR]${RESET} %s\n" "$*" >&2; exit 1; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

PORT="${PORT:-8000}"
SETUP_ONLY=false
if [[ "${1:-}" == "--setup-only" ]]; then
  SETUP_ONLY=true
fi

UVICORN_PID=""
NGROK_PID=""
NGROK_LOG="$(mktemp -t sahakara_ngrok.XXXXXX.log)"

cleanup() {
  echo ""
  info "Shutting down Sahakara services..."
  if [[ -n "$NGROK_PID" ]] && kill -0 "$NGROK_PID" 2>/dev/null; then
    kill "$NGROK_PID" 2>/dev/null || true
    wait "$NGROK_PID" 2>/dev/null || true
  fi
  if [[ -n "$UVICORN_PID" ]] && kill -0 "$UVICORN_PID" 2>/dev/null; then
    kill "$UVICORN_PID" 2>/dev/null || true
    wait "$UVICORN_PID" 2>/dev/null || true
  fi
  rm -f "$NGROK_LOG"
  ok "Stopped cleanly."
}
trap cleanup EXIT INT TERM

printf "\n${BOLD}========================================================${RESET}\n"
printf "${BOLD}   Sahakara — Golden-Hour Cybercrime Intake (macOS)${RESET}\n"
printf "${BOLD}========================================================${RESET}\n\n"

# 1. Verify macOS
if [[ "$(uname -s)" != "Darwin" ]]; then
  warn "This script is tuned for macOS (detected: $(uname -s)). Continuing where possible..."
fi

# 2. Ensure Homebrew is installed (macOS)
if [[ "$(uname -s)" == "Darwin" ]]; then
  if ! command -v brew >/dev/null 2>&1; then
    info "Homebrew not found. Installing Homebrew..."
    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
  fi
  # Load brew into PATH for Apple Silicon & Intel Macs
  if [[ -x /opt/homebrew/bin/brew ]]; then
    eval "$(/opt/homebrew/bin/brew shellenv)"
  elif [[ -x /usr/local/bin/brew ]]; then
    eval "$(/usr/local/bin/brew shellenv)"
  fi
  ok "Homebrew ready ($(brew --version | head -n1))"
fi

# 3. Install Python 3.12 (required for pydantic-core 2.27.2 wheels & pydub audioop)
if ! command -v python3.12 >/dev/null 2>&1; then
  if command -v brew >/dev/null 2>&1; then
    info "Installing Python 3.12 via Homebrew..."
    brew install python@3.12
    export PATH="$(brew --prefix python@3.12)/bin:$PATH"
  else
    fail "Python 3.12 is required (pydub needs audioop, removed in Python 3.13+). Install Python 3.12 and re-run."
  fi
fi
PY_BIN="$(command -v python3.12)"
ok "Python ready ($("$PY_BIN" --version))"

# 4. Install ffmpeg (required by pydub for .oga / .ogg / .mp3 / .wav conversion)
if ! command -v ffmpeg >/dev/null 2>&1; then
  if command -v brew >/dev/null 2>&1; then
    info "Installing ffmpeg via Homebrew (required by pydub)..."
    brew install ffmpeg
  else
    fail "ffmpeg is required by pydub. Install ffmpeg and re-run."
  fi
fi
ok "ffmpeg ready ($(ffmpeg -version | head -n1 | awk '{print $1, $2, $3}'))"

# 5. Install ngrok
if ! command -v ngrok >/dev/null 2>&1; then
  if command -v brew >/dev/null 2>&1; then
    info "Installing ngrok via Homebrew..."
    brew install ngrok
  else
    fail "ngrok not found. Install from https://ngrok.com/download and re-run."
  fi
fi
ok "ngrok ready ($(ngrok version))"

# 6. Copy .env.example -> .env if missing
if [[ ! -f ".env" ]]; then
  if [[ -f ".env.example" ]]; then
    cp .env.example .env
    warn "Created .env from .env.example. Fill in your API keys before live traffic works."
  else
    fail ".env.example not found in $SCRIPT_DIR"
  fi
else
  ok ".env already exists (leaving it untouched)."
fi

# 7. Create / verify Python 3.12 virtual environment
VENV_DIR="$SCRIPT_DIR/.venv"
RECREATE_VENV=false
if [[ ! -x "$VENV_DIR/bin/python" ]]; then
  RECREATE_VENV=true
else
  VENV_VER="$("$VENV_DIR/bin/python" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
  if [[ "$VENV_VER" != "3.12" ]]; then
    warn "Existing .venv uses Python $VENV_VER; recreating with Python 3.12..."
    RECREATE_VENV=true
  fi
fi

if [[ "$RECREATE_VENV" == true ]]; then
  rm -rf "$VENV_DIR"
  if command -v uv >/dev/null 2>&1; then
    info "Creating .venv with uv (Python 3.12)..."
    uv venv --python 3.12 "$VENV_DIR"
  else
    info "Creating .venv with python3.12..."
    "$PY_BIN" -m venv "$VENV_DIR"
  fi
fi

# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"
ok "Activated .venv ($("$VENV_DIR/bin/python" --version))"

# 8. Install dependencies (requirements.txt includes pydub, pypdf, fastapi, gnani-vachana, supabase, etc.)
if command -v uv >/dev/null 2>&1; then
  info "Installing requirements.txt with uv..."
  uv pip install -r requirements.txt
else
  info "Upgrading pip & installing requirements.txt..."
  python -m pip install --upgrade pip wheel setuptools
  python -m pip install -r requirements.txt
fi
# Ensure pydub is importable explicitly (covers edge cases if requirements.txt is customized)
python -c "import pydub, pypdf, fastapi, openai, supabase; from gnani.stt import GnaniSTTClient"
ok "All Python packages installed and verified."

# 9. Quick import smoke test (catches syntax/missing dep errors before booting server)
python -c "import app.main" >/dev/null
ok "FastAPI app import check passed."

# 10. Validate .env placeholders (without printing secrets!)
read_env_val() {
  local key="$1"
  grep -E "^${key}=" .env | tail -n1 | cut -d'=' -f2- | sed -E 's/[[:space:]]+#.*$//; s/^[[:space:]]+|[[:space:]]+$//g; s/^["'"'"']|["'"'"']$//g' || true
}

GNANI_KEY="$(read_env_val GNANI_API_KEY)"
AMD_KEY="$(read_env_val AMD_TOKENLAB_API_KEY)"
TG_TOKEN="$(read_env_val TELEGRAM_BOT_TOKEN)"
SB_URL="$(read_env_val SUPABASE_URL)"
SB_KEY="$(read_env_val SUPABASE_SERVICE_ROLE_KEY)"

MISSING_KEYS=()
[[ -z "$GNANI_KEY" || "$GNANI_KEY" == "your_gnani_api_key" ]] && MISSING_KEYS+=("GNANI_API_KEY")
[[ -z "$AMD_KEY" || "$AMD_KEY" == "your_amd_tokenlab_key" ]] && MISSING_KEYS+=("AMD_TOKENLAB_API_KEY")
[[ -z "$TG_TOKEN" || "$TG_TOKEN" == "your_botfather_token" ]] && MISSING_KEYS+=("TELEGRAM_BOT_TOKEN")

if (( ${#MISSING_KEYS[@]} > 0 )); then
  warn "Missing/placeholder keys in .env: ${MISSING_KEYS[*]}"
  if [[ "$SETUP_ONLY" == false ]]; then
    warn "Edit .env with real values, then re-run ./deploy.sh (or press Enter to launch Swagger-only mode)."
    read -r -p "Continue launching anyway? [y/N]: " CONT || true
    if [[ ! "${CONT:-}" =~ ^[Yy]$ ]]; then
      exit 0
    fi
  fi
fi

if [[ -z "$SB_URL" || -z "$SB_KEY" ]]; then
  warn "Supabase env vars blank -> running in local in-memory fallback mode."
elif [[ "$SB_URL" == *"/rest/v1"* ]]; then
  warn "SUPABASE_URL contains /rest/v1 (app strips it automatically, but root URL is recommended)."
else
  ok "Supabase credentials detected (make sure supabase/schema.sql has been executed)."
fi

# 11. Configure ngrok authtoken if needed
NGROK_CFG="$(ngrok config check 2>&1 || true)"
if ! ngrok config check >/dev/null 2>&1 || ! grep -q "authtoken" "${HOME}/Library/Application Support/ngrok/ngrok.yml" "${HOME}/.config/ngrok/ngrok.yml" 2>/dev/null; then
  if [[ -n "${NGROK_AUTHTOKEN:-}" ]]; then
    info "Configuring ngrok authtoken from NGROK_AUTHTOKEN env var..."
    ngrok config add-authtoken "$NGROK_AUTHTOKEN"
    ok "ngrok authtoken saved."
  else
    warn "ngrok authtoken is not configured yet (get yours at https://dashboard.ngrok.com/get-started/your-authtoken)."
    read -r -p "Paste ngrok authtoken (or press Enter to skip): " INPUT_TOKEN || true
    if [[ -n "${INPUT_TOKEN:-}" ]]; then
      ngrok config add-authtoken "$INPUT_TOKEN"
      ok "ngrok authtoken saved."
    else
      warn "Skipping ngrok authtoken setup. Public webhook tunnel will not start."
    fi
  fi
else
  ok "ngrok configuration verified."
fi

if [[ "$SETUP_ONLY" == true ]]; then
  ok "Setup complete! Run './deploy.sh' to start the backend, ngrok tunnel, and Telegram webhook."
  exit 0
fi

# 12. Start FastAPI (uvicorn)
info "Starting FastAPI server on http://127.0.0.1:${PORT} ..."
uvicorn app.main:app --host 0.0.0.0 --port "$PORT" &
UVICORN_PID=$!

# Wait until server responds (docs returns 200)
SERVER_READY=false
for _ in $(seq 1 30); do
  if curl -sf "http://127.0.0.1:${PORT}/docs" >/dev/null 2>&1; then
    SERVER_READY=true
    break
  fi
  if ! kill -0 "$UVICORN_PID" 2>/dev/null; then
    fail "uvicorn exited unexpectedly. Check the error output above."
  fi
  sleep 0.5
done
[[ "$SERVER_READY" == true ]] || fail "FastAPI server did not become ready on port ${PORT}."
ok "FastAPI server is live at http://127.0.0.1:${PORT}"

# 13. Start ngrok tunnel & register Telegram webhook
PUBLIC_URL=""
if grep -q "authtoken" "${HOME}/Library/Application Support/ngrok/ngrok.yml" "${HOME}/.config/ngrok/ngrok.yml" 2>/dev/null; then
  info "Starting ngrok tunnel on port ${PORT}..."
  ngrok http "$PORT" --log=stdout >"$NGROK_LOG" 2>&1 &
  NGROK_PID=$!

  for _ in $(seq 1 30); do
    PUBLIC_URL="$(python - <<'PY'
import json, urllib.request
try:
    with urllib.request.urlopen("http://127.0.0.1:4040/api/tunnels", timeout=2) as r:
        data = json.load(r)
    for t in data.get("tunnels", []):
        url = t.get("public_url", "")
        if url.startswith("https://"):
            print(url)
            break
except Exception:
    pass
PY
)"
    if [[ -n "$PUBLIC_URL" ]]; then
      break
    fi
    if ! kill -0 "$NGROK_PID" 2>/dev/null; then
      warn "ngrok exited early. Inspect log:"
      tail -n 20 "$NGROK_LOG" || true
      break
    fi
    sleep 0.5
  done

  if [[ -n "$PUBLIC_URL" ]]; then
    ok "ngrok HTTPS URL: ${PUBLIC_URL}"
    if [[ -n "$TG_TOKEN" && "$TG_TOKEN" != "your_botfather_token" ]]; then
      WEBHOOK_URL="${PUBLIC_URL}/webhook/telegram"
      info "Registering Telegram webhook -> ${WEBHOOK_URL} ..."
      TG_RESP="$(curl -sS "https://api.telegram.org/bot${TG_TOKEN}/setWebhook" -d "url=${WEBHOOK_URL}")"
      if echo "$TG_RESP" | python -c "import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get('ok') else 1)" 2>/dev/null; then
        ok "Telegram webhook registered successfully!"
      else
        warn "Telegram setWebhook returned: ${TG_RESP}"
      fi
    else
      warn "TELEGRAM_BOT_TOKEN not set — skipped automatic webhook registration."
    fi
  else
    warn "Could not fetch ngrok public URL from http://127.0.0.1:4040."
  fi
fi

# 14. Ready banner
printf "\n${BOLD}========================================================${RESET}\n"
printf "${GREEN}${BOLD}   Sahakara is running!${RESET}\n"
printf "${BOLD}========================================================${RESET}\n"
printf "  Local API Docs : http://127.0.0.1:%s/docs\n" "$PORT"
printf "  Test Endpoint  : http://127.0.0.1:%s/api/intake/test\n" "$PORT"
if [[ -n "$PUBLIC_URL" ]]; then
  printf "  Public URL     : %s\n" "$PUBLIC_URL"
  printf "  Webhook URL    : %s/webhook/telegram\n" "$PUBLIC_URL"
  printf "  ngrok Inspect  : http://127.0.0.1:4040\n"
fi
printf "\n  Press ${BOLD}Ctrl+C${RESET} to stop both uvicorn and ngrok.\n"
printf "${BOLD}========================================================${RESET}\n\n"

# Wait for background server process
wait "$UVICORN_PID"
