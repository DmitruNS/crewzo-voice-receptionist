"""Gemini Live token rate per second of audio, derived from our raw capture (raw_log.jsonl plus the call event log).
It is the basis of the receptionist.gemini_live OCENA_* constants (cost estimate of a turn cut off at a record call).
The raw capture is written by the DIAG_SIROVO hook (receptionist/raw_log.py) into the run directory under runs/; the
file name and the reader belong to the hook (raw_log.IME, raw_log.citaj: lines of the gemini vendor).
Audio output: inlineData.data in the raw capture is the base64 length of PCM 24 kHz 16 bit (audio bytes are not
written, only the length); seconds = len*3/4/48000. A turn with more than one clientContent since the previous usage
report (the file then mixes audio of several sessions open at once: a fallback, verbatim speech, a cancelled turn) is
excluded from the output rate. Audio output tokens are responseTokensDetails AUDIO of the same turn (up to the
turnComplete carrying usageMetadata).
Audio input: promptTokensDetails AUDIO of the turn against s2s_ulaz zvuk_ms of the same turn (one session per turn,
history as text).
Usage: .venv/bin/python -m probes.gemini_rate <run directory with raw_log.jsonl and *_dogadjaji.jsonl> [...]"""
import glob
import json
import sys

from receptionist import raw_log


def hodovi(d):
    out, b64, cc = [], 0, 0
    for m in raw_log.citaj(d, "gemini"):
        if m["smer"] != "in":
            cc += "clientContent" in m["m"]
            continue
        m = m["m"]
        for p in ((m.get("serverContent") or {}).get("modelTurn") or {}).get("parts", []):
            if isinstance((p.get("inlineData") or {}).get("data"), int):
                b64 += p["inlineData"]["data"]
        if "usageMetadata" in m:
            u = m["usageMetadata"]
            po = {x["modality"]: x["tokenCount"] for x in u.get("promptTokensDetails") or []}
            od = {x["modality"]: x["tokenCount"] for x in u.get("responseTokensDetails") or []}
            out.append({"izlaz_s": b64 * 3 / 4 / 48000, "out_audio": od.get("AUDIO", 0),
                        "out_ostalo": u.get("responseTokenCount", 0) - od.get("AUDIO", 0),
                        "in_audio": po.get("AUDIO", 0), "in": u.get("promptTokenCount", 0),
                        "misli": u.get("thoughtsTokenCount", 0), "sesija": cc})
            b64, cc = 0, 0
    return out


def ulazi(d):
    ev = []
    for f in sorted(glob.glob(f"{d}/*_dogadjaji.jsonl")):
        ev += [json.loads(x) for x in open(f, encoding="utf-8") if x.strip()]
    return [e for e in ev if e.get("ev") == "s2s_ulaz"], [e for e in ev if e.get("ev") == "mozak_kraj" and
                                                          isinstance(e.get("usage"), dict) and e["usage"].get("in_detalji")]


svi_izl, svi_ul = [], []
for d in sys.argv[1:]:
    h = hodovi(d)
    ul, kr = ulazi(d)
    print(f"== {d}: turns with usageMetadata in the raw log {len(h)}, s2s_ulaz {len(ul)}, mozak_kraj with usage {len(kr)}")
    for i, x in enumerate(h):
        print(f"  turn {i}: audio output {x['izlaz_s']:.3f} s, AUDIO out {x['out_audio']} "
              f"({x['out_audio'] / x['izlaz_s'] if x['izlaz_s'] else 0:.2f} tok/s), out non-audio {x['out_ostalo']}, "
              f"in {x['in']}, in AUDIO {x['in_audio']}, misli {x['misli']}, clientContent since the previous usage {x['sesija']}"
              + (" - EXCLUDED: audio of several sessions" if x["sesija"] > 1 else ""))
        if x["izlaz_s"] and x["out_audio"] and x["sesija"] <= 1:
            svi_izl.append((x["izlaz_s"], x["out_audio"]))
    # input: mozak_kraj of the turn (in_detalji) against s2s_ulaz of the same seq
    zv = {e.get("seq"): e.get("zvuk_ms") for e in ul}
    for e in kr:
        a = sum(x.get("tokenCount", 0) for x in e["usage"]["in_detalji"] if x.get("modality") == "AUDIO")
        ms = zv.get(e.get("seq"))
        print(f"  seq {e.get('seq')}: s2s_ulaz zvuk_ms {ms}, in AUDIO {a}" + (f" ({a / (ms / 1000):.2f} tok/s)" if ms else ""))
        if ms:
            svi_ul.append((ms / 1000, a))
for ime, s in (("OUTPUT", svi_izl), ("INPUT", svi_ul)):
    if s:
        sec, tok = sum(x[0] for x in s), sum(x[1] for x in s)
        r = sorted(t / c for c, t in s)
        print(f"{ime}: n={len(s)} sum {tok} tok / {sec:.3f} s = {tok / sec:.3f} tok/s; per turn min {r[0]:.2f} "
              f"med {r[len(r) // 2]:.2f} max {r[-1]:.2f}")
