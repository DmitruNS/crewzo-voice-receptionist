# Crewzo Voice Receptionist

A real-time voice agent that answers the phone for a small business. The demo profile is a dental clinic: the agent
greets the caller, understands Serbian, Russian or English, answers questions about services and prices, books, moves
or cancels an appointment in the clinic calendar, reads the phone number back digit by digit, and hands the call to a
person on duty when the caller asks for one.

It works on telephone audio as it arrives from the line: G.711 mu-law, 8 kHz, 20 ms frames.

## What makes it different from a support bot

- **Answers in the caller's language.** The language of the call follows the caller (Serbian Latin or Cyrillic,
  Russian, English). Speech recognition is switched to the new language mid-call without dropping the turn in
  progress.
- **Low latency on telephone speech.** End-of-speech is detected locally (Silero VAD at 8 kHz), the transcript is
  committed after 120 ms of silence, and the first words of the reply are sent to speech synthesis as soon as the
  model produces them. Measured on Serbian telephone-quality speech, from the true end of the caller's speech to the
  first sound of the answer: **p50 1091 ms, p90 1181 ms** (configuration `K9`, 11 turns, 0 false cut-offs).
- **Barge-in.** When the caller starts speaking over the agent, playback stops at once and pending replies the caller
  never heard are dropped. On the next turn the model is told which part of its interrupted reply the caller actually
  heard (measured by played audio frames, in whole words), so it does not assume the rest was said.
- **Actions are done by code, not by the model's word.** The model proposes an action as a tag
  (`[ZAKAZI|name|phone|day time|doctor|reason]` to book, `[POMERI|...]` to move, `[OTKAZI|...]` to cancel). The agent
  executes it only after the caller confirms the read-back, and it reads numbers, dates and names from code, digit by
  digit, in the caller's language. A spoken "yes" to a different question never executes a pending action. A transfer
  (`[PREBACI]`) or a scam hang-up (`[SPAM]`) the model gives without a word is voiced by code with a ready phrase in the
  caller's language ("connecting you to the doctor on duty"), so the action is never lost in silence.
- **Policy guard.** Every reply is checked before it is spoken, in all supported languages: no promises or
  guarantees, no "free", no discounts, no amounts that are not in the price list, no medical advice. A reply that
  fails the check is replaced by a safe pre-recorded phrase. The agent also does not answer while the caller is still
  dictating a phone number.
- **Recording consent.** The caller can ask not to be recorded at any point, in any of the supported languages;
  recording stops and the call goes on.
- **Pluggable voice engines.** The default is a cascade (ElevenLabs Scribe realtime speech-to-text, Claude Haiku 5.5,
  ElevenLabs `eleven_v4_turbo` voice). Speech-to-speech engines (OpenAI Realtime, Gemini Live) are available behind the
  same call loop, with the same tags, guard and read-back. The owner switches engines on a settings page; only engines
  whose API keys the server has verified can be selected.

## Architecture

```mermaid
flowchart LR
    caller((Caller)) -- "G.711 mu-law 8 kHz, 20 ms frames" --> line[Line bridge<br/>web_phone.py]
    line -- WebSocket --> agent[Call loop<br/>agent.py]
    agent --> vad[Silero VAD<br/>end of speech]
    agent --> stt[ElevenLabs Scribe<br/>realtime STT]
    agent --> llm[Claude Haiku 5.5<br/>llm.py]
    llm --> guard[Policy guard<br/>policy.py]
    guard --> tags[Tag executor<br/>calendar, read-back]
    guard --> tts[ElevenLabs voice<br/>tts_elevenlabs.py]
    tts -- mu-law frames --> line
    agent -. "engine.py" .-> s2s[Speech-to-speech engines<br/>openai_realtime.py, gemini_live.py]
```

| Module | Role |
|---|---|
| `receptionist/agent.py` | The call: audio in, turn detection, speculative reply pipeline, barge-in, tags, call log |
| `receptionist/engine.py` | Engine interface: cascade or speech-to-speech, same call loop for both |
| `receptionist/stt_scribe.py`, `tts_elevenlabs.py`, `llm.py` | Vendor clients for the cascade |
| `receptionist/openai_realtime.py`, `gemini_live.py`, `tools.py` | Speech-to-speech engines and their function tools |
| `receptionist/policy.py`, `numbers.py`, `first_phrase.py` | Reply guard, numbers in words for every language, first phrase rules |
| `receptionist/profile.py` | Business profile: clinic data, price list, doctors, calendar, rules for the model |
| `receptionist/phrase_cache.py` | Pre-synthesised fixed phrases (greeting, policy answers) for instant playback |
| `receptionist/recording.py`, `recording_consent.py` | Call recording and the caller's right to stop it |
| `receptionist/settings.py` | Owner settings: engine and model, key and balance checks, atomic writes |
| `receptionist/sazetak.py` | One-sentence summary for the person on duty at a transfer, by the call engine's own vendor; shown on the on-call page; its failure transfers with an empty one |
| `receptionist/web_phone.py` | Browser phone: a web page with a microphone that streams mu-law frames to the agent |
| `receptionist/twilio_bridge.py` | Phone number: Twilio Media Streams to the agent, barge-in, transfer to a person |
| `receptionist/call_bridge.py` | The agent side of a live call shared by both bridges: recording, call log, failures |
| `receptionist/link_login.py` | Sign-in by a secret link for the private pages (owner settings, on-call line) |
| `assets/duty.html`, `assets/vendor/twilio-voice-sdk-2.19.2/` | On-call browser page and the Twilio Voice JavaScript SDK it uses (Apache-2.0, `SOURCE.md`) |
| `receptionist/caller_bot.py`, `scenarios.py`, `analysis.py` | Synthetic caller that plays 27 scripted calls and measures the agent |
| `receptionist/cost.py` | Per-call vendor usage and cost accounting |
| `tools/make_street_noise.py` | Generates `assets/street_noise.wav`, the synthetic street noise under the synthetic caller |

## Quick start

Requirements: Python 3.12, `ffmpeg` in `PATH`.

```bash
python3.12 -m venv .venv
.venv/bin/pip install --index-url https://download.pytorch.org/whl/cpu torch==2.16.0
.venv/bin/pip install -r requirements.txt
```

API keys are read from environment variables, or from a key file `~/.config/crewzo-receptionist/keys` with lines
`NAME=value` (the file must be `chmod 600`, otherwise it is refused). Key values are never printed or logged.

| Variable | Used for |
|---|---|
| `ELEVENLABS_API_KEY` | Speech recognition and the agent's voice (all engines) |
| `ANTHROPIC_API_KEY` | The cascade's language model and, on the cascade, the short summary handed to the person on duty (OpenAI and Gemini engines write it with their own key, `receptionist/sazetak.py`) |
| `OPENAI_API_KEY` | Optional: OpenAI Realtime engines |
| `GEMINI_API_KEY` | Optional: Gemini Live engine |
| `GROQ_API_KEY` | Optional: fast first-phrase model (configuration `K10P`) |
| `TWILIO_AUTH_TOKEN` | Phone number only: checks that webhooks come from Twilio (the bridge makes no API calls) |
| `TWILIO_ACCOUNT_SID`, `TWILIO_NUMBER_SID` | Optional: `run_twilio.sh` points the number's webhook at the tunnel |
| `TWILIO_API_KEY_SID`, `TWILIO_API_KEY_SECRET`, `TWILIO_TWIML_APP_SID` | On-call browser page only (with `TWILIO_ACCOUNT_SID`): signs its 10-minute access tokens |

Check which engines your keys allow (the balance of Anthropic, OpenAI and Gemini is checked with one minimal request, a fraction of a cent; a model list alone answers yes on an empty account):

```bash
.venv/bin/python -m receptionist.settings
```

Talk to the agent from a browser on the same machine:

```bash
./run_web_phone.sh
```

The script starts the agent and the browser phone on `127.0.0.1` and prints two links: the call page (allow the
microphone) and the owner settings page.

Answer a real phone number through Twilio (needs `cloudflared` and a Twilio number):

```bash
./run_twilio.sh +12025550143     # the number a [PREBACI] transfer dials: the person on duty
```

Twilio streams the call as mu-law 8 kHz, the agent's own format, so nothing is transcoded. The webhook answers
`<Connect><Stream>`; the stream carries a per-call token, a barge-in sends `clear` so the caller does not hear the rest
of the interrupted reply, and a transfer closes the stream after the "connecting you" phrase has played, which makes
Twilio dial the person on duty.

The person on duty can also take transfers in a browser instead of a phone (Twilio Client, no second number):

```bash
./run_twilio.sh client:dezurni   # a transfer rings the on-call page signed in as the identity "dezurni"
```

The script prints an on-call link (its own secret, separate from everything else); open it, press "Start receiving
calls" and keep the tab open. A transfer is answered with `<Dial><Client>` to the identity `dezurni`; the agent's
one-sentence summary of the call rides along as the custom parameter `sazetak` (at most 400 characters, cut at a word).
The page rings and shows the caller's number and the summary, and keeps the summary on screen during the call. A
transfer to a phone number has no screen: there the summary stays in the call log (event `prebacivanje`). One-time
setup in the Twilio console: an API key (Standard, gives `TWILIO_API_KEY_SID` and `TWILIO_API_KEY_SECRET`) and a
TwiML App (`TWILIO_TWIML_APP_SID`; Twilio requires one in every Voice SDK token, its voice URL is not used because the
page makes no outgoing calls). The page gets a token valid for 10 minutes from
`/dezurni/token` and renews it before it expires.

## Tests

The suite runs offline: vendors are replaced by fakes, no keys and no network calls are needed.

```bash
for m in call_flow policy_checks first_phrase web_phone twilio_bridge settings vendor_failure_at_start keys \
         corpus gemini_live openai_realtime cost; do .venv/bin/python -m "tests.$m" || break; done
```

Each module exits with code 0 only when every check passed. Most modules print one `OK` line per check and end with
`failures: 0`; `corpus` ends with a summary (`control: 9/9`, the phrase and run counts, and `total 0`: no booking
changed on a bare "yes" to the model's own question); `cost` ends with `RESULT: ALL CORRECT` (its `MEASUREMENT FAIL`
lines are the expected output of its negative cases). The same loop runs in CI on every push and pull request.

## Status

- Working today: the full call loop, all three engines, the browser phone, the synthetic caller and the offline suite.
- Twilio Media Streams bridge and the on-call browser page: covered by the offline suite against a fake Twilio (the
  page's access token matches twilio-python byte for byte) and checked on a live Twilio call: a Voice SDK caller
  reached the agent through `<Connect><Stream>` (OpenAI Realtime engine), asked for the doctor on duty, the agent
  transferred, the on-call page rang with the agent's summary on screen, was answered and carried the caller's voice
  to the doctor.
- Not yet checked live: a call from a real phone number (the account has no number), a transfer to a phone number
  (`./run_twilio.sh +1...`), the cascade and Gemini Live engines on a live Twilio call, and the code phrase for a
  transfer tag given without speech (it happened on a live call before the fix; the fix is covered by the offline
  suite, and on the live call after it the model spoke the transfer itself).

All names and phone numbers in scenarios, tests and test data are fictional.

## License

MIT, see [LICENSE](LICENSE).
