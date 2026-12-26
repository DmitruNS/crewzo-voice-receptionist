#!/usr/bin/env bash
# Answer a real phone number: starts the agent, the Twilio Media Streams bridge and a public https tunnel (cloudflared).
#   ./run_twilio.sh <on duty> [configuration] [output directory]      -> runs/twilio_<date>
# <on duty> is the E.164 number a transfer dials, or client:<identity> for the on-call browser page (Twilio Voice
# JavaScript SDK; needs TWILIO_ACCOUNT_SID, TWILIO_API_KEY_SID, TWILIO_API_KEY_SECRET and TWILIO_TWIML_APP_SID, see
# README); the script then prints the on-call link.
# Needs TWILIO_AUTH_TOKEN (environment or the key file, see README). With TWILIO_ACCOUNT_SID and TWILIO_NUMBER_SID
# (the PN... id of the phone number) set, the number's voice webhook is pointed at the new tunnel address
# automatically; otherwise the script prints the address to set in the Twilio console. Ctrl+C stops everything.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
DEZURNI="${1:?usage: ./run_twilio.sh <on-duty number, E.164, or client:<identity>> [configuration] [output directory]}"
K="${2:-}"
OUT="${3:-runs/twilio_$(date +%Y%m%d_%H%M%S)}"
APORT="${SEKRETAR_PORT:-18781}"
BPORT="${SEKRETAR_TWILIO_PORT:-18782}"
PY=.venv/bin/python
[ -x "$PY" ] || { echo "no .venv: see README, section Quick start" >&2; exit 2; }
command -v cloudflared >/dev/null || { echo "cloudflared is not installed" >&2; exit 2; }
umask 077
mkdir -p "$OUT"
SEKRETAR_TOKEN="$("$PY" -c 'import secrets; print(secrets.token_hex(16))')"
export SEKRETAR_TOKEN
if [[ "$DEZURNI" == client:* ]]; then
  SEKRETAR_DEZURNI_KLJUC="$("$PY" -c 'import secrets; print(secrets.token_urlsafe(24))')"
  export SEKRETAR_DEZURNI_KLJUC
fi
PIDS=()
trap 'kill "${PIDS[@]}" 2>/dev/null || true' EXIT
"$PY" -m receptionist.agent --port "$APORT" > "$OUT/agent.log" 2>&1 &
PIDS+=($!)
for _ in $(seq 1 120); do grep -q spreman "$OUT/agent.log" 2>/dev/null && break; sleep 0.5; done
grep -q spreman "$OUT/agent.log" || { echo "the agent did not start:" >&2; tail -20 "$OUT/agent.log" >&2; exit 3; }
cloudflared tunnel --no-autoupdate --url "http://127.0.0.1:$BPORT" > "$OUT/tunnel.log" 2>&1 &
PIDS+=($!)
URL=""
for _ in $(seq 1 60); do
  URL="$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$OUT/tunnel.log" | head -1 || true)"
  [ -n "$URL" ] && break
  sleep 1
done
[ -n "$URL" ] || { echo "the tunnel gave no address:" >&2; tail -20 "$OUT/tunnel.log" >&2; exit 4; }
"$PY" -m receptionist.twilio_bridge --port "$BPORT" --agent "ws://127.0.0.1:$APORT" --public-url "$URL" \
  --dezurni "$DEZURNI" ${K:+--konfig "$K"} --out "$OUT" > "$OUT/twilio_bridge.log" 2>&1 &
PIDS+=($!)
for _ in $(seq 1 60); do
  curl -s -o /dev/null "http://127.0.0.1:$BPORT/" 2>/dev/null && break
  kill -0 "${PIDS[2]}" 2>/dev/null || break
  sleep 0.5
done
curl -s -o /dev/null "http://127.0.0.1:$BPORT/" 2>/dev/null \
  || { echo "the bridge did not start:" >&2; tail -20 "$OUT/twilio_bridge.log" >&2; exit 5; }
if [ -n "${TWILIO_ACCOUNT_SID:-}" ] && [ -n "${TWILIO_NUMBER_SID:-}" ]; then
  # the auth token goes to curl through a config on stdin: it never appears in the process list
  "$PY" -c 'from receptionist import keys; import sys; print("user = \"" + sys.argv[1] + ":" + keys.get("TWILIO_AUTH_TOKEN") + "\"")' \
    "$TWILIO_ACCOUNT_SID" | curl -sS -f -K - -o /dev/null \
    "https://api.twilio.com/2010-04-01/Accounts/$TWILIO_ACCOUNT_SID/IncomingPhoneNumbers/$TWILIO_NUMBER_SID.json" \
    --data-urlencode "VoiceUrl=$URL/twilio/voice" --data-urlencode "VoiceMethod=POST" \
    || { echo "could not update the number's voice webhook" >&2; exit 6; }
  echo "voice webhook of $TWILIO_NUMBER_SID: $URL/twilio/voice"
else
  echo "set the number's voice webhook (A call comes in, HTTP POST) to: $URL/twilio/voice"
fi
echo "engine: ${K:-deployment setting, read at the start of every call}; transfer to: $DEZURNI"
if [[ "$DEZURNI" == client:* ]]; then
  echo "on-call page (keep it open, press Start): $URL/dezurni?d=$SEKRETAR_DEZURNI_KLJUC"
fi
echo "calls and logs: $OUT; stop: Ctrl+C"
wait "${PIDS[2]}"
