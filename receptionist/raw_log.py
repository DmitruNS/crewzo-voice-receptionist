"""Raw exchange with the speech-to-speech vendor, for diagnosing live runs.

Enabled by the environment variable DIAG_SIROVO=runs/<run>/raw_log.jsonl: the file must be inside the runs/ directory
of the test bench and must be named IME (otherwise ValueError is raised when the adapter is created, before the first
call to the vendor). One file per run serves both vendors; the reader is citaj (used by probes/gemini_rate.py, so the
probe and the hook must agree on the file name). A line is {"t": monotonic, "v": vendor, "smer": "in"|"out",
"m": message}. Audio bytes are never written, only the base64 length (seconds of audio are computed from it, see
probes/gemini_rate.py); the outgoing Gemini caller audio (realtimeInput.audio) is not written at all; OUTGOING system
instructions and history text are written as lengths. INCOMING vendor messages are written as received, as TEXT: the
caller speech transcript (inputTranscription, the OpenAI input transcript), the model speech transcript and function
call arguments (name, caller phone). That is the same data class as the dogadjaji event logs and the wav recordings
in runs/. Raw files are not committed (.gitignore: runs/**/sirovo*.jsonl). Without the variable the hook performs no
operation except reading the environment (it opens no files).
Why: without the raw exchange the OpenAI transcript delta splitting had to be reconstructed, and the Gemini cost
estimate rate is derived from the raw Gemini messages."""
import copy
import json
import os
import pathlib
import time

RUNS = (pathlib.Path(__file__).resolve().parent.parent / "runs").resolve()
IME = "raw_log.jsonl"  # raw file name inside the run directory: written by the hook, read by citaj


def putanja() -> pathlib.Path | None:
    """Raw file from DIAG_SIROVO; None means disabled. A path outside runs/ or a name other than IME raises
    ValueError."""
    v = os.environ.get("DIAG_SIROVO")
    if not v:
        return None
    p = pathlib.Path(v).resolve()
    if RUNS not in p.parents:
        raise ValueError(f"DIAG_SIROVO: the raw file is only allowed inside {RUNS}, not {p}")
    if p.name != IME:
        raise ValueError(f"DIAG_SIROVO: the raw file name must be {IME} (raw_log.citaj reads it), not {p.name}")
    return p


def citaj(katalog, vendor: str):
    """Raw lines of one vendor from a run (katalog/IME), in write order. A line without the v field is not the hook
    format and raises ValueError (one format only: older raw captures are converted to it)."""
    with open(pathlib.Path(katalog) / IME, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            r = json.loads(line)
            if "v" not in r:
                raise ValueError(f"{pathlib.Path(katalog) / IME}:{n}: line without the v field, not the raw hook format")
            if r["v"] == vendor:
                yield r


def _gemini(smer: str, m: dict) -> dict:
    if "setup" in m:
        return {"setup": "..."}
    if "clientContent" in m:
        return {"clientContent": {"turnComplete": m["clientContent"].get("turnComplete"),
                                  "n_turns": len(m["clientContent"].get("turns", []))}}
    m = copy.deepcopy(m)
    for p in ((m.get("serverContent") or {}).get("modelTurn") or {}).get("parts", []):
        if "inlineData" in p:
            p["inlineData"]["data"] = len(p["inlineData"].get("data", ""))
    return m


def _openai(smer: str, m: dict) -> dict:
    m = copy.deepcopy(m)
    if m.get("type") == "response.output_audio.delta":
        m["delta"] = len(m.get("delta", ""))
    for kljuc in ("session", "response"):
        s = m.get(kljuc)
        if not isinstance(s, dict):
            continue
        if isinstance(s.get("instructions"), str):
            s["instructions"] = len(s["instructions"])
        if isinstance(s.get("tools"), list):
            s["tools"] = [t.get("name") for t in s["tools"] if isinstance(t, dict)]
        if isinstance(s.get("input"), list):
            for it in s["input"]:
                for c in it.get("content") or []:
                    for polje in ("audio", "text"):
                        if isinstance(c.get(polje), str):
                            c[polje] = len(c[polje])
    return m


def zapisi(vendor: str, smer: str, m: dict):
    """Write one raw line; does nothing when disabled. Gemini caller audio (realtimeInput.audio) is not written."""
    p = putanja()
    if p is None or (vendor == "gemini" and "audio" in (m.get("realtimeInput") or {})):
        return
    m = _gemini(smer, m) if vendor == "gemini" else _openai(smer, m)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": round(time.monotonic(), 3), "v": vendor, "smer": smer, "m": m}, ensure_ascii=False)
                + "\n")
