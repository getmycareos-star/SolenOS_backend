#!/usr/bin/env bash
set -Eeuo pipefail

# Core caregiver APIs must start independently of optional local inference.
# Ollama is a best-effort sidecar; model download or startup failure must not
# prevent FastAPI from serving authentication, care records, and readiness.
export OLLAMA_BASE_URL="${OLLAMA_BASE_URL:-http://127.0.0.1:11434}"
export OLLAMA_SIDECAR_ENABLED="${OLLAMA_SIDECAR_ENABLED:-true}"
export OLLAMA_MODEL="${OLLAMA_MODEL:-qwen3.5:4b}"
export OLLAMA_HOST="${OLLAMA_HOST:-127.0.0.1:11434}"
export OLLAMA_MODELS="${OLLAMA_MODELS:-/root/.ollama/models}"
export QWEN_INSTALL_STATE_FILE="${QWEN_INSTALL_STATE_FILE:-/tmp/qwen-installation-status.json}"
# Railway runs the API and model runtime inside one 8 GiB service. Keep the
# inference scheduler explicitly single-model/single-request and bound its
# internal queue; the Python gateway has its own per-process semaphore/deadline.
export OLLAMA_KEEP_ALIVE="${OLLAMA_KEEP_ALIVE:-5m}"
export OLLAMA_MAX_LOADED_MODELS="${OLLAMA_MAX_LOADED_MODELS:-1}"
export OLLAMA_NUM_PARALLEL="${OLLAMA_NUM_PARALLEL:-1}"
export OLLAMA_MAX_QUEUE="${OLLAMA_MAX_QUEUE:-8}"
export OLLAMA_READINESS_TIMEOUT_SECONDS="${OLLAMA_READINESS_TIMEOUT_SECONDS:-60}"

write_qwen_state() {
  local state="$1"
  local reason="${2:-}"
  QWEN_STATE="$state" QWEN_REASON="$reason" QWEN_MODEL="$OLLAMA_MODEL" QWEN_STATE_FILE="$QWEN_INSTALL_STATE_FILE" python - <<'PY'
import datetime, json, os, tempfile
path = os.environ["QWEN_STATE_FILE"]
payload = {
    "state": os.environ["QWEN_STATE"],
    "model": os.environ["QWEN_MODEL"],
    "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "failure_reason": os.environ.get("QWEN_REASON") or None,
}
directory = os.path.dirname(path) or "."
os.makedirs(directory, exist_ok=True)
fd, temporary = tempfile.mkstemp(prefix=".qwen-state-", dir=directory)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    os.replace(temporary, path)
finally:
    if os.path.exists(temporary):
        os.unlink(temporary)
PY
  printf 'QWEN_INSTALL_STATE state=%s model=%s reason=%s\n' "$state" "$OLLAMA_MODEL" "${reason:-none}" >&2
}

write_qwen_state "not_started"
OLLAMA_PID=""
UVICORN_PID=""
OLLAMA_MANAGER_PID=""

cleanup() {
  if [[ -n "$UVICORN_PID" ]]; then kill "$UVICORN_PID" 2>/dev/null || true; fi
  if [[ -n "$OLLAMA_MANAGER_PID" ]]; then
    kill "$OLLAMA_MANAGER_PID" 2>/dev/null || true
    wait "$OLLAMA_MANAGER_PID" 2>/dev/null || true
  fi
  if [[ -n "$OLLAMA_PID" ]]; then
    kill "$OLLAMA_PID" 2>/dev/null || true
    wait "$OLLAMA_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

if [[ "${OLLAMA_SIDECAR_ENABLED,,}" == "true" ]]; then
  # Keep the API and the optional inference runtime independent. Ollama can take
  # longer than a short startup probe on a cold Railway container; the manager
  # keeps checking while FastAPI starts immediately.
  ollama serve > >(tee -a /tmp/ollama-runtime.log >&2) 2>&1 &
  OLLAMA_PID=$!

  (
    OLLAMA_READY=0
    for attempt in $(seq 1 "$OLLAMA_READINESS_TIMEOUT_SECONDS"); do
      if curl -fsS "$OLLAMA_BASE_URL/api/tags" >/dev/null 2>&1; then
        OLLAMA_READY=1
        break
      fi
      if ! kill -0 "$OLLAMA_PID" 2>/dev/null; then
        echo "Optional Ollama sidecar exited before becoming ready." >&2
        break
      fi
      sleep 1
    done

    if [[ "$OLLAMA_READY" == "1" ]]; then
      if ollama show "$OLLAMA_MODEL" >/dev/null 2>&1; then
        write_qwen_state "installed"
      else
        write_qwen_state "downloading"
        if timeout "${OLLAMA_PULL_TIMEOUT_SECONDS:-1800}" ollama pull "$OLLAMA_MODEL"; then
          if ollama show "$OLLAMA_MODEL" >/dev/null 2>&1; then
            write_qwen_state "installed"
          else
            write_qwen_state "failed" "model_missing_after_successful_pull"
          fi
        else
          pull_exit_code=$?
          if [[ "$pull_exit_code" == "124" ]]; then
            write_qwen_state "failed" "ollama_pull_timeout"
          else
            write_qwen_state "failed" "ollama_pull_failed"
          fi
        fi
      fi
    else
      write_qwen_state "failed" "ollama_runtime_not_ready"
    fi
  ) > >(tee -a /tmp/qwen-model-pull.log >&2) 2>&1 &
  OLLAMA_MANAGER_PID=$!
else
  write_qwen_state "failed" "ollama_sidecar_disabled"
fi

python -m uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8080}" &
UVICORN_PID=$!
wait "$UVICORN_PID"
