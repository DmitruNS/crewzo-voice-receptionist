#!/usr/bin/env bash
# Talk to the receptionist from a browser on this machine: starts the agent and the browser phone on 127.0.0.1.
#   ./run_web_phone.sh [configuration] [output directory]      -> runs/web_phone_<date>
# Without a configuration the engine of every call is the deployment setting (the owner settings page or
# `.venv/bin/python -m receptionist.settings`); an explicit configuration (K9PG, K10P, ...) wins for the whole run.
# The secrets are new on every run and live only in this process: the call link and the owner link differ, and the
# owner link must not be given to a caller. Ctrl+C stops the bridge and the agent.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
K="${1:-}"
OUT="${2:-runs/web_phone_$(date +%Y%m%d_%H%M%S)}"
APORT="${SEKRETAR_PORT:-18781}"
TPORT="${SEKRETAR_TELEFON_PORT:-18780}"
PY=.venv/bin/python
[ -x "$PY" ] || { echo "no .venv: see README, section Quick start" >&2; exit 2; }
umask 077
mkdir -p "$OUT"
SEKRETAR_TELEFON_KLJUC="$("$PY" -c 'import secrets; print(secrets.token_urlsafe(24))')"
SEKRETAR_NASTAVKE_KLJUC="$("$PY" -c 'import secrets; print(secrets.token_urlsafe(24))')"
SEKRETAR_TOKEN="$("$PY" -c 'import secrets; print(secrets.token_hex(16))')"
export SEKRETAR_TELEFON_KLJUC SEKRETAR_NASTAVKE_KLJUC SEKRETAR_TOKEN
PIDS=()
trap 'kill "${PIDS[@]}" 2>/dev/null || true' EXIT
"$PY" -m receptionist.agent --port "$APORT" > "$OUT/agent.log" 2>&1 &
PIDS+=($!)
for _ in $(seq 1 120); do grep -q spreman "$OUT/agent.log" 2>/dev/null && break; sleep 0.5; done
grep -q spreman "$OUT/agent.log" || { echo "the agent did not start:" >&2; tail -20 "$OUT/agent.log" >&2; exit 3; }
"$PY" -m receptionist.web_phone --port "$TPORT" --agent "ws://127.0.0.1:$APORT" ${K:+--konfig "$K"} --out "$OUT" \
  > "$OUT/web_phone.log" 2>&1 &
PIDS+=($!)
for _ in $(seq 1 60); do
  curl -s -o /dev/null "http://127.0.0.1:$TPORT/" 2>/dev/null && break
  kill -0 "${PIDS[1]}" 2>/dev/null || break
  sleep 0.5
done
curl -s -o /dev/null "http://127.0.0.1:$TPORT/" 2>/dev/null \
  || { echo "the browser phone did not start:" >&2; tail -20 "$OUT/web_phone.log" >&2; exit 4; }
echo "engine: ${K:-deployment setting, read at the start of every call}"
echo "call page (allow the microphone): http://127.0.0.1:$TPORT/?k=$SEKRETAR_TELEFON_KLJUC"
echo "owner settings (not for callers):  http://127.0.0.1:$TPORT/nastavke?n=$SEKRETAR_NASTAVKE_KLJUC"
echo "calls and logs: $OUT; stop: Ctrl+C"
wait "${PIDS[1]}"
