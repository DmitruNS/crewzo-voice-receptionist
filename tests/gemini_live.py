"""Gemini Live adapter against a local protocol server (websockets.serve), driven by the messages described in the
Google documentation (live-api, capabilities, tools, session-management, api-reference/live).
No vendor network. Run: .venv/bin/python -m tests.gemini_live (exit code 1 on failure)."""
import asyncio
import base64
import dataclasses
import json
import os
import subprocess
import sys

os.environ["SEKRETAR_BEZ_MREZE"] = "1"
os.environ["GEMINI_API_KEY"] = "test-kljuc"  # keys.get prefers the environment over the secrets file: the real key is never read

import numpy as np
import websockets

from receptionist import agent, tools, audio, engine, gemini_live, openai_realtime
from receptionist.config import KONFIGI
from tests.call_flow import LazniNasGlas, poziv_ceo

bad = 0
GOVOR, TISINA = b"\x10" * 160, b"\xff" * 160


def proveri(ime, ok, detalj=""):
    global bad
    bad += not ok
    print("OK " if ok else "FAIL", ime, detalj)


async def dok(uslov, rok=2.0):
    """Wait for a condition on the stub with a ceiling of rok seconds: closing is finished in the background and under
    load reaches the server later than a fixed sleep would; if the wait times out the check sees the state at the ceiling."""
    kraj = asyncio.get_running_loop().time() + rok
    while not uslov() and asyncio.get_running_loop().time() < kraj:
        await asyncio.sleep(0.01)


def pcm24(n_ms, amp=3000, f=440):
    t = np.arange(24 * n_ms) / 24000
    return (amp * np.sin(2 * np.pi * f * t)).astype("<i2").tobytes()


class Server:
    """Fake Live server: setup -> setupComplete; on activityEnd (or clientContent with turnComplete) it sends the messages
    scenarij(n, session) (n is the turn number of the session); on toolResponse it sends posle_funkcije. "ZATVORI" closes
    the socket, a number is a vendor pause in seconds."""

    def __init__(self, scenarij, posle_funkcije=None):
        self.scenarij, self.posle_funkcije = scenarij, posle_funkcije or []
        self.sesije, self.zaglavlja = [], []
        self.stani = asyncio.Event()

    async def __aenter__(self):
        self.srv = await websockets.serve(self.obradi, "127.0.0.1", 0)
        self.url = f"ws://127.0.0.1:{self.srv.sockets[0].getsockname()[1]}/ws/x"
        return self

    async def __aexit__(self, *a):
        self.srv.close()
        await self.srv.wait_closed()

    def sve(self, kljuc):
        return [m[kljuc] for s in self.sesije for m in s["primljeno"] if kljuc in m]

    async def obradi(self, ws):
        ses = {"primljeno": [], "zatvorena": False}
        self.sesije.append(ses)
        self.zaglavlja.append({k.lower(): v for k, v in ws.request.headers.raw_items()})
        try:
            async for raw in ws:
                m = json.loads(raw)
                ses["primljeno"].append(m)
                if "setup" in m:
                    await ws.send(json.dumps({"setupComplete": {}}))
                elif (m.get("realtimeInput") or {}).get("activityEnd") is not None or \
                        (m.get("clientContent") or {}).get("turnComplete"):
                    asyncio.create_task(self.posalji(ws, self.scenarij(len(self.sesije) - 1, ses)))
                elif "toolResponse" in m:
                    asyncio.create_task(self.posalji(ws, self.posle_funkcije))
        except websockets.ConnectionClosed:
            pass
        ses["zatvorena"] = True

    async def posalji(self, ws, poruke):
        for p in poruke:
            if isinstance(p, float):  # vendor pause, seconds
                await asyncio.sleep(p)
                continue
            if p == "STANI":
                await self.stani.wait()
                continue
            if p == "ZATVORI":
                await ws.close()
                return
            try:
                await ws.send(json.dumps(p))
            except websockets.ConnectionClosed:
                return
            await asyncio.sleep(0.005)


def zvuk(ms=60):
    return {"serverContent": {"modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000",
                                                                       "data": base64.b64encode(pcm24(ms)).decode()}}]}}}


def tr(t):
    return {"serverContent": {"outputTranscription": {"text": t}}}


KRAJ = {"serverContent": {"turnComplete": True}}
USAGE = {"usageMetadata": {"promptTokenCount": 700, "responseTokenCount": 90, "totalTokenCount": 790}}


def poziv_f(name, args, id_="f1"):
    return {"toolCall": {"functionCalls": [{"id": id_, "name": name, "args": args}]}}


def gem_poziv(url):
    p = poziv_ceo("K9P", None)
    p.k = dataclasses.replace(KONFIGI["K9P"])
    d = p.dvizhok = gemini_live.GeminiLive(p.k, lambda ime_, **kw: p.ev(ime_, **kw), lambda: p.cur, "PRAVILA TESTA",
                                           url=url)
    d.nas = LazniNasGlas()

    async def nas_glas(jezik):
        return d.nas
    d.nas_glas = nas_glas
    p._glas = lambda jezik: agent.Poziv._glas(p, jezik)
    return p, d


async def hod(p, d, user, seq=1, zvuk_pozivaoca=None, tekstovi=None):
    for fr, g in zvuk_pozivaoca or []:
        d.zvuk_pozivaoca(fr, g)
    o = agent.Odgovor(seq, user)
    d.oznaci(o.cid, tekstovi)
    p.cur = o
    try:
        await asyncio.wait_for(p._odgovor(o), 5)
        for z in list(d.konteksti.values()):
            if z.zadatak is not None:
                await asyncio.wait_for(z.zadatak, 5)
    except TimeoutError:
        o.zavisao = True  # the turn hung: the check below fails instead of crashing the suite
    for _ in range(20):
        await asyncio.sleep(0)
    return o


def zvuk_proba():
    # resampling: a 440 Hz tone at 24 kHz in 50 ms chunks -> mu-law 8 kHz of the same duration, no clicks at chunk seams
    iz = gemini_live.Iz24k()
    ton = pcm24(500)
    # chunks of 1000 samples (not a multiple of 3): the decimation phase crosses the seams
    out = b"".join(iz(ton[i:i + 2000]) for i in range(0, len(ton), 2000))
    x = audio.ulaw2lin(out).astype(np.float64)[40:]
    spektar = np.abs(np.fft.rfft(x * np.hanning(len(x))))
    vrh = np.argmax(spektar) * 8000 / len(x)
    skok = np.max(np.abs(np.diff(x)))
    proveri("zvuk: 24 kHz stream -> mu-law 8 kHz, duration and tone kept, no jumps at chunk seams",
            len(out) == 4000 and abs(vrh - 440) < 20 and skok < 3000 * 2 * np.pi * 440 / 8000 * 1.3,
            f"{len(out)} {vrh:.0f} Hz jump {skok:.0f}")
    # a 5 kHz tone is above the 4 kHz band: the filter suppresses it, without the filter it would fold into 3 kHz almost unattenuated
    vis = gemini_live.Iz24k()(pcm24(500, amp=8000, f=5000))
    rms = np.sqrt(np.mean(audio.ulaw2lin(vis).astype(np.float64)[40:] ** 2))
    proveri("zvuk: frequencies above 4 kHz are suppressed by the filter (no aliasing)", rms < 8000 / np.sqrt(2) * 0.1,
            f"rms {rms:.0f} of {8000 / np.sqrt(2):.0f}")
    ul = audio.lin2ulaw((3000 * np.sin(2 * np.pi * 440 * np.arange(800) / 8000)).astype(np.int16))
    p16 = np.frombuffer(gemini_live.u_pcm16k(ul), dtype="<i2").astype(np.float64)[100:]
    vrh16 = np.argmax(np.abs(np.fft.rfft(p16 * np.hanning(len(p16))))) * 16000 / len(p16)
    proveri("zvuk: mu-law 8 kHz -> PCM16 16 kHz twice as long, tone and level kept",
            len(gemini_live.u_pcm16k(ul)) == 3200 and abs(vrh16 - 440) < 20 and 2400 < np.max(np.abs(p16)) < 3600,
            f"{vrh16:.0f} Hz peak {np.max(np.abs(p16)):.0f}")


async def sesija_i_hod():
    def sc(n, s):
        return [zvuk(), zvuk(), tr("Pregled "), tr("košta tri hiljade dinara."), zvuk(), USAGE, KRAJ]
    async with Server(sc) as s:
        p, d = gem_poziv(s.url)
        await d.pripremi("sr")
        await asyncio.sleep(0.05)
        setup = s.sesije[0]["primljeno"][0]["setup"] if s.sesije else {}
        proveri("gem: the key goes in the x-goog-api-key header, not in the URL", s.zaglavlja[0].get("x-goog-api-key") == "test-kljuc"
                and "key=" not in s.url, "")
        proveri("gem: setup: gemini-4-live, audio, our own detector (activity detection off), output transcription",
                setup.get("model") == "models/gemini-4-live" and setup["generationConfig"]["responseModalities"] == ["AUDIO"]
                and setup["realtimeInputConfig"]["automaticActivityDetection"]["disabled"] is True
                and setup.get("outputAudioTranscription") == {}, json.dumps(setup)[:200])
        decl = setup["tools"][0]["functionDeclarations"]
        proveri("gem: action functions: all six, NON_BLOCKING, the rules with the function preface",
                sorted(f["name"] for f in decl) == sorted(tools.ALATI) and all(f["behavior"] == "NON_BLOCKING" for f in decl)
                and setup["systemInstruction"]["parts"][0]["text"] == tools.UVOD_S2S + "PRAVILA TESTA", "")
        proveri("gem: preparation opened the spare session ahead of the turn", len(s.sesije) == 1, str(len(s.sesije)))
        p.history = [{"role": "user", "content": "(poziv je primljen)"},
                     {"role": "assistant", "content": "[OTKAZI|subota 10:00] Otkazano."}]
        zv = [(TISINA, False)] * 40 + [(GOVOR, True)] * 10 + [(TISINA, False)] * 5
        o = await hod(p, d, "Koliko košta pregled?", zvuk_pozivaoca=zv)
        prim = s.sesije[0]["primljeno"]
        cc = next((m["clientContent"] for m in prim if "clientContent" in m), {})
        ri = [m["realtimeInput"] for m in prim if "realtimeInput" in m]
        poslat = b"".join(base64.b64decode(r["audio"]["data"]) for r in ri if "audio" in r)
        proveri("gem: the turn runs in the spare session; history as our text (a tag as a system note), turn context, turnComplete false",
                cc.get("turnComplete") is False and cc["turns"][0] == {"role": "user", "parts": [{"text": "(poziv je primljen)"}]}
                and cc["turns"][1]["role"] == "model" and "(sistem: izvršena funkcija otkazi" in cc["turns"][1]["parts"][0]["text"]
                and cc["turns"][-1]["parts"][0]["text"].startswith(gemini_live.KONTEKST), json.dumps(cc, ensure_ascii=False)[:250])
        proveri("gem: caller utterance: activityStart, PCM16 16 kHz audio (silence trimmed to 500 ms), activityEnd",
                "activityStart" in ri[0] and "activityEnd" in ri[-1] and len(poslat) == (25 + 10 + 5) * 160 * 2 * 2
                and all(r["audio"]["mimeType"] == "audio/pcm;rate=16000" for r in ri if "audio" in r), f"{len(poslat)}")
        pusten = [kw for e, kw in p.dogadjaji if e == "s2s_pusten"]
        proveri("gem: model audio is held until the transcript is checked, then released whole as mu-law 8 kHz",
                pusten and pusten[0]["nacin"] == "model" and sum(len(a) for a in o.audio) == 3 * 480, f"{[len(a) for a in o.audio]}")
        proveri("gem: history holds the transcript that was spoken, plus the turn usage", p.history[-1]["content"] == "Pregled košta tri hiljade dinara."
                and [kw for e, kw in p.dogadjaji if e == "mozak_kraj"][0]["usage"]["in"] == 700, str(p.history[-1:]))
        await dok(lambda: s.sesije[0]["zatvorena"] and len(s.sesije) == 2)
        proveri("gem: the turn session is closed after the turn, the spare one for the next turn is already open",
                s.sesije[0]["zatvorena"] and len(s.sesije) == 2 and not s.sesije[1]["zatvorena"], str(len(s.sesije)))
        await hod(p, d, "Hvala.", seq=2)
        cc2 = next((m["clientContent"] for m in s.sesije[1]["primljeno"] if "clientContent" in m), {})
        proveri("gem: a turn without caller speech goes as text in the same clientContent, turnComplete true, no activityStart",
                cc2.get("turnComplete") is True and cc2["turns"][-2]["parts"][0]["text"] == "Hvala."
                and not any("realtimeInput" in m for m in s.sesije[1]["primljeno"]), json.dumps(cc2, ensure_ascii=False)[-200:])
        await d.zatvori()
        await dok(lambda: all(x["zatvorena"] for x in s.sesije))
        proveri("gem: the end of the call also closes the spare session", all(x["zatvorena"] for x in s.sesije), str(len(s.sesije)))


async def funkcije():
    zakazi = {"ime_prezime": "Ana Petrović", "telefon": "0641234567", "termin": "subota 10:00", "lekar": "dr Marković",
              "razlog": "pregled"}
    # A turn ends at the booking call: there is no function response, the tag is in the turn speech, the turn session is
    # closed, and the code speaks the readback. First turn of a call: no usage to estimate from, so a measurement failure event
    async with Server(lambda n, s: [poziv_f("zakazi", zakazi), KRAJ],
                      posle_funkcije=[zvuk(), tr("Da li potvrđujete?"), KRAJ]) as s:
        p, d = gem_poziv(s.url)
        await d.pripremi("sr")
        o = await hod(p, d, "Ana Petrović, 0641234567, subota u deset.")
        await dok(lambda: s.sesije and s.sesije[0]["zatvorena"])
        kraj_z = [kw for e, kw in p.dogadjaji if e == "s2s_kraj_na_zapisu"]
        # (the readback is then spoken by the engine verbatim speech: its "no usage" is not the subject here, the fake server stays silent)
        nema = [kw for e, kw in p.dogadjaji if e == "s2s_potrosnja_nema" and kw.get("vrsta") == "hod"]
        mk = [kw for e, kw in p.dogadjaji if e == "mozak_kraj"]
        proveri("gem: a booking call without speech ends the turn at the call: no function response, tag in the speech, session closed",
                s.sve("toolResponse") == [] and o.text.strip() == "[ZAKAZI|Ana Petrović|0641234567|subota 10:00|dr Marković|"
                "pregled]" and "Da li potvrđujete?" not in o.text and s.sesije[0]["zatvorena"]
                and [x.get("funkcija") for x in kraj_z] == ["zakazi"], f"{s.sve('toolResponse')} {o.text!r} {kraj_z}")
        proveri("gem: a cut-off first turn of a call has no earlier turn with usage to estimate from: s2s_potrosnja_nema vrsta hod, "
                "the turn has no usage (a measurement failure, not zero and not an invention)",
                [(x.get("vrsta"), x.get("seq")) for x in nema] == [("hod", 1)] and mk and not mk[0].get("usage"),
                f"{nema} {mk}")
        await d.zatvori()
    # Raw data of a live K9PG call: the speech "Hvala, zapisujem. Vaš broj je nula", a toolCall zakazi in the middle of the
    # turn, then the model itself speaks the readback ("šest četiri, dva dva dva, ...") and only then turnComplete with usage.
    # The turn ends at the toolCall: speech after it is not awaited and does not enter the turn; the turn usage is an
    # estimate from the previous turn with usage (in plus the caller audio at the measured rate, out is the audio given
    # out and the call text at the measured rate)
    zk2 = {"razlog": "nije navedeno", "ime_prezime": "Jelena Stojanović", "telefon": "0642223344",
           "lekar": "dr Jelena Marković", "termin": "četvrtak 10:30"}
    hodovi_ = iter([
        [tr("Kako se zovete?"), zvuk(400), {"usageMetadata": {"promptTokenCount": 3171, "responseTokenCount": 209,
                                                              "thoughtsTokenCount": 224, "totalTokenCount": 3604,
                                                              "promptTokensDetails": [{"modality": "TEXT", "tokenCount": 3093},
                                                                                      {"modality": "AUDIO", "tokenCount": 78}],
                                                              "responseTokensDetails": [{"modality": "AUDIO", "tokenCount": 209}]}},
         KRAJ],
        [zvuk(500), tr("Hvala, zapisujem."), zvuk(500), tr(" Vaš broj je nula"), zvuk(500), poziv_f("zakazi", zk2),
         zvuk(500), tr(" šest četiri,"), zvuk(500), tr(" dva dva dva,"), 0.3, USAGE, KRAJ],
        [zvuk(200), poziv_f("zakazi", zk2), zvuk(500), USAGE, KRAJ]])

    def scen(n, ses):  # verbatim speech session (setup without functions): the fake vendor stays silent
        return next(hodovi_, []) if "tools" in ses["primljeno"][0]["setup"] else []
    async with Server(scen) as s:
        p, d = gem_poziv(s.url)
        await d.pripremi("sr")
        await hod(p, d, "Dobar dan, treba mi termin.", seq=2, zvuk_pozivaoca=[(b"\x10" * 160, True)] * 100)
        zapas2 = d.prednjacenje_ms  # the call reserve after ordinary turn 2 is its measurement (text ahead of audio: not zero)
        o = await hod(p, d, "Jelena Stojanović, 064 222 33 44.", seq=3, zvuk_pozivaoca=[(b"\x10" * 160, True)] * 150)
        mk = {kw.get("seq"): kw.get("usage") for e, kw in p.dogadjaji if e == "mozak_kraj"}
        u = mk.get(3) or {}
        ul = [kw for e, kw in p.dogadjaji if e == "s2s_ulaz" and kw.get("seq") == 3]
        zv_ms = ul[0]["zvuk_ms"] if ul else -1
        a_in = round(zv_ms / 1000 * gemini_live.OCENA_ULAZ_TOK_S)
        a_out = round(1500 / 1000 * gemini_live.OCENA_IZLAZ_TOK_S)
        t_out = round(len(json.dumps(zk2, ensure_ascii=False)) * gemini_live.OCENA_POZIV_TOK_ZNAK)
        audio_in = [x["tokenCount"] for x in u.get("in_detalji") or [] if x.get("modality") == "AUDIO"]
        proveri("gem raw K9PG data: the turn ends at the toolCall, model speech after the call is not awaited and not in the turn",
                o.text.startswith("Hvala, zapisujem. Vaš broj je nula") and "[ZAKAZI|Jelena Stojanović|0642223344|" in o.text
                and "šest četiri" not in o.text and s.sve("toolResponse") == []
                and [kw.get("seq") for e, kw in p.dogadjaji if e == "s2s_kraj_na_zapisu"] == [3], repr(o.text))
        pred = {e: [kw.get("seq") for x, kw in p.dogadjaji if x == e]
                for e in ("s2s_prednjacenje", "s2s_tekst_kasni", "s2s_zapas_premasen")}
        proveri("gem: a turn cut off at the booking call does not measure the text lead (end of audio is a cut), an ordinary turn does",
                pred["s2s_prednjacenje"] == [2] and all(3 not in v for v in pred.values()), f"{pred}")
        # The audio tail of a cut-off turn is an interruption, not a lead: it does not grow the call reserve,
        # otherwise a false tail would inflate the word repeat after the next guard rejection, with no event showing it
        ms2 = [kw.get("ms") for e, kw in p.dogadjaji if e == "s2s_prednjacenje"]
        proveri("gem: a cut-off turn leaves the call reserve unchanged: prednjacenje_ms after it equals the measurement of turn 2 (> 0)",
                ms2 == [zapas2] and zapas2 > 0 and d.prednjacenje_ms == zapas2, f"{ms2} {zapas2} {d.prednjacenje_ms}")
        proveri("gem: usage of a cut-off turn is an estimate (ocena) from the previous turn with usage: in = 3171 plus caller audio at the "
                "measured rate, out = 1.5 s of audio given out plus the call text at the measured rate, thinking of the previous turn",
                u.get("ocena") is True and zv_ms > 0 and u.get("in") == 3171 + a_in and audio_in == [78 + a_in]
                and u.get("out") == a_out + t_out == 38 + t_out and u.get("misli") == 224 and u.get("model") == gemini_live.MODEL
                and not [kw for e, kw in p.dogadjaji if e == "s2s_potrosnja_nema" and kw.get("vrsta") == "hod"],
                f"{u} zv_ms={zv_ms}")
        # a second consecutive cut-off turn: the basis is the real usage of turn 2, not the estimate of turn 3 (estimates do not accumulate)
        await hod(p, d, "Ne, četvrtak u 10:30.", seq=4, zvuk_pozivaoca=[(b"\x10" * 160, True)] * 50)
        u4 = {kw.get("seq"): kw.get("usage") for e, kw in p.dogadjaji if e == "mozak_kraj"}.get(4) or {}
        zv4 = [kw["zvuk_ms"] for e, kw in p.dogadjaji if e == "s2s_ulaz" and kw.get("seq") == 4]
        proveri("gem: a second consecutive cut-off turn is estimated from the last REAL usage (3171), not from an estimate",
                u4.get("ocena") is True and zv4 and u4.get("in") == 3171 + round(zv4[0] / 1000 * gemini_live.OCENA_ULAZ_TOK_S)
                and u4.get("out") == round(0.2 * gemini_live.OCENA_IZLAZ_TOK_S) + t_out, f"{u4} {zv4}")
        await d.zatvori()
    # A turn with two generations: BEZ_SNIMANJA without speech, turnComplete with actual usage, a function response, and a
    # booking call in the second phase. The actual usage of the first phase stays; the estimate covers only the second
    # phase and is based on the actual usage of this turn: input = actual input (same context), output = audio and calls
    # after the actual usage
    zk3 = {"ime_prezime": "Ana Petrović", "telefon": "0641234567", "termin": "subota 10:00", "lekar": "dr Marković",
           "razlog": "pregled"}
    # The actual usage also holds the tool prompt, the cache and their modalities: the sum keeps every field
    U5 = {"usageMetadata": {"promptTokenCount": 5000, "responseTokenCount": 10, "thoughtsTokenCount": 40,
                            "cachedContentTokenCount": 700, "toolUsePromptTokenCount": 120, "totalTokenCount": 5200,
                            "promptTokensDetails": [{"modality": "TEXT", "tokenCount": 4950}, {"modality": "AUDIO",
                                                                                               "tokenCount": 50}],
                            "toolUsePromptTokensDetails": [{"modality": "TEXT", "tokenCount": 120}]}}
    hodovi5 = iter([[zvuk(400), tr("Kako se zovete?"), {"usageMetadata": {"promptTokenCount": 3000, "responseTokenCount": 100,
                                                                          "totalTokenCount": 3100}}, KRAJ],
                    [zvuk(200), poziv_f("bez_snimanja", {}), U5, KRAJ]])

    def scen5(n, ses):
        return next(hodovi5, []) if "tools" in ses["primljeno"][0]["setup"] else []
    async with Server(scen5, posle_funkcije=[zvuk(300), tr("Razumem."), poziv_f("zakazi", zk3, "f2"), zvuk(300), USAGE,
                                             KRAJ]) as s:
        p, d = gem_poziv(s.url)
        await d.pripremi("sr")
        await hod(p, d, "Dobar dan.", seq=1, zvuk_pozivaoca=[(b"\x10" * 160, True)] * 50)
        o = await hod(p, d, "Ne snimajte, zakažite subotu.", seq=2, zvuk_pozivaoca=[(b"\x10" * 160, True)] * 50)
        u = {kw.get("seq"): kw.get("usage") for e, kw in p.dogadjaji if e == "mozak_kraj"}.get(2) or {}
        t3 = round(len(json.dumps(zk3, ensure_ascii=False)) * gemini_live.OCENA_POZIV_TOK_ZNAK)
        a3 = round(0.3 * gemini_live.OCENA_IZLAZ_TOK_S)
        det = sorted((x["modality"], x["tokenCount"]) for x in u.get("in_detalji") or [])
        proveri("gem: the actual usage before the booking call is not overwritten: actual first phase plus estimated second phase "
                "based on the actual usage (input 5000, 0.3 s of audio \"Razumem.\" and a zakazi call after it), not on the previous turn",
                "[ZAKAZI|Ana Petrović" in o.text and u.get("ocena") is True
                and (u.get("ocena_osnova") or {}).get("fakt_deo", {}).get("in") == 5000
                and u.get("in") == 5000 + 5000 and det == [("AUDIO", 100), ("TEXT", 9900)]
                and u.get("out") == 10 + a3 + t3 and u.get("misli") == 40 + 40, json.dumps(u, ensure_ascii=False))
        # the tool prompt, the cache and the tool prompt modalities: actual plus estimate (the estimate takes them from its basis)
        proveri("gem: actual plus estimate over all fields: alat_ulaz 120+120, in_cached 700+700, alat_detalji "
                "TEXT 240, ukupno = actual totalTokenCount (5200, more than the fields, as seen live) plus the estimate",
                u.get("alat_ulaz") == 240 and u.get("in_cached") == 1400
                and u.get("alat_detalji") == [{"modality": "TEXT", "tokenCount": 240}]
                and u.get("ukupno") == 5200 + (5000 + a3 + t3 + 40 + 120), json.dumps(u, ensure_ascii=False))
        # the next cut-off turn of the call is estimated from the actual usage of turn 2 (the last real usage), not from turn 1
        posl = d.posl_usage or {}
        proveri("gem: the last real usage of the call after a turn with actual usage and an estimate is the actual usage (5000), not the estimate",
                posl.get("in") == 5000 and not posl.get("ocena"), json.dumps(posl, ensure_ascii=False))
        await d.zatvori()
    # A turn of two generations without a booking call: BEZ_SNIMANJA without speech, turnComplete with usageMetadata, a
    # function response, a second generation with speech and its own usageMetadata. Gemini Live reports usage per
    # generation, not cumulatively: the usageMetadata is taken verbatim from raw data of one turn of a live cascade run
    # (two lines). The turn usage is the sum; the basis of the next estimate is the last generation, not the sum
    G1 = {"usageMetadata": {"promptTokenCount": 3543, "responseTokenCount": 71, "totalTokenCount": 3646,
                            "promptTokensDetails": [{"modality": "TEXT", "tokenCount": 3248}, {"modality": "AUDIO", "tokenCount": 42}],
                            "thoughtsTokenCount": 32}}
    G2 = {"usageMetadata": {"promptTokenCount": 3694, "responseTokenCount": 54, "totalTokenCount": 3992,
                            "promptTokensDetails": [{"modality": "TEXT", "tokenCount": 3361}, {"modality": "AUDIO", "tokenCount": 42}],
                            "responseTokensDetails": [{"modality": "AUDIO", "tokenCount": 54}], "thoughtsTokenCount": 244}}
    hodovi8 = iter([[zvuk(200), poziv_f("bez_snimanja", {}), G1, KRAJ]])

    def scen8(n, ses):
        return next(hodovi8, []) if "tools" in ses["primljeno"][0]["setup"] else []
    async with Server(scen8, posle_funkcije=[zvuk(300), tr("Razumem, ne snimamo."), G2, KRAJ]) as s:
        p, d = gem_poziv(s.url)
        await d.pripremi("sr")
        o = await hod(p, d, "Ne snimajte razgovor.", seq=8, zvuk_pozivaoca=[(b"\x10" * 160, True)] * 50)
        u = {kw.get("seq"): kw.get("usage") for e, kw in p.dogadjaji if e == "mozak_kraj"}.get(8) or {}
        nast = [kw.get("seq") for e, kw in p.dogadjaji if e == "s2s_nastavak"]
        proveri("gem: two generations in a turn without a booking call: the turn usage is the sum of both usageMetadata: "
                "in 3543+3694, out 71+54, misli 32+244, ukupno 3646+3992, modalities summed, not an estimate",
                nast == [8] and "Razumem, ne snimamo." in o.text and not u.get("ocena")
                and u.get("in") == 7237 and u.get("out") == 125 and u.get("misli") == 276 and u.get("ukupno") == 7638
                and sorted((x["modality"], x["tokenCount"]) for x in u.get("in_detalji") or []) == [("AUDIO", 84), ("TEXT", 6609)]
                and u.get("out_detalji") == [{"modality": "AUDIO", "tokenCount": 54}] and u.get("model") == gemini_live.MODEL,
                json.dumps(u, ensure_ascii=False))
        posl = d.posl_usage or {}
        proveri("gem: the basis of the next estimate after a two-generation turn is the last generation (in 3694), not the sum",
                posl.get("in") == 3694 and posl.get("misli") == 244 and posl.get("ukupno") == 3992,
                json.dumps(posl, ensure_ascii=False))
        await d.zatvori()
    # usageMetadata in the middle of a turn, twice before the booking call (the Live protocol does not promise usage only
    # with turnComplete): the actual usage is the sum of both, the mark is at the last one, the estimate of the second part is
    # based on the last generation, not on the sum
    Ua = {"usageMetadata": {"promptTokenCount": 4000, "responseTokenCount": 20, "totalTokenCount": 4020}}
    Ub = {"usageMetadata": {"promptTokenCount": 4100, "responseTokenCount": 30, "totalTokenCount": 4130}}
    hodovi9 = iter([[zvuk(200), Ua, zvuk(200), Ub, tr("Upisujem."), zvuk(300), poziv_f("zakazi", zk3), KRAJ]])

    def scen9(n, ses):
        return next(hodovi9, []) if "tools" in ses["primljeno"][0]["setup"] else []
    async with Server(scen9) as s:
        p, d = gem_poziv(s.url)
        await d.pripremi("sr")
        await hod(p, d, "Zakažite subotu.", seq=9, zvuk_pozivaoca=[(b"\x10" * 160, True)] * 50)
        u = {kw.get("seq"): kw.get("usage") for e, kw in p.dogadjaji if e == "mozak_kraj"}.get(9) or {}
        os_ = u.get("ocena_osnova") or {}
        fd = os_.get("fakt_deo") or {}
        proveri("gem: two usageMetadata before the booking call: actual = sum (in 8100, out 50, ukupno 8150), the estimate is based on "
                "the last generation (in 4100), output = 0.3 s of audio and the call after the last mark",
                u.get("ocena") is True and fd.get("in") == 8100 and fd.get("out") == 50 and fd.get("ukupno") == 8150
                and os_.get("in_posl") == 4100 and u.get("in") == 8100 + 4100
                and u.get("out") == 50 + round(0.3 * gemini_live.OCENA_IZLAZ_TOK_S) + t3
                and (d.posl_usage or {}).get("in") == 4100, json.dumps(u, ensure_ascii=False))
        await d.zatvori()
    # sum helper: an empty start gives a copy, fields and modalities are added, other fields come from the second operand
    a_ = {"in": 1, "out": 2, "in_cached": 3, "ukupno": 10, "misli": 4, "alat_ulaz": 5,
          "in_detalji": [{"modality": "TEXT", "tokenCount": 1}], "out_detalji": None, "alat_detalji": None}
    b_ = {"in": 10, "out": 20, "in_cached": 30, "ukupno": 100, "misli": 40, "alat_ulaz": 50, "ocena": True,
          "in_detalji": [{"modality": "TEXT", "tokenCount": 6}, {"modality": "AUDIO", "tokenCount": 4}],
          "out_detalji": None, "alat_detalji": [{"modality": "TEXT", "tokenCount": 50}]}
    z_ = gemini_live.saberi(a_, b_)
    proveri("gem: saberi adds fields and modalities, empty modalities stay None, other fields come from the second operand, None + b is a copy of b",
            {k: z_[k] for k in gemini_live.POLJA_ZBIRA} == {"in": 11, "out": 22, "in_cached": 33, "ukupno": 110, "misli": 44,
                                                          "alat_ulaz": 55}
            and z_["in_detalji"] == [{"modality": "TEXT", "tokenCount": 7}, {"modality": "AUDIO", "tokenCount": 4}]
            and z_["out_detalji"] is None and z_["alat_detalji"] == [{"modality": "TEXT", "tokenCount": 50}]
            and z_["ocena"] is True and gemini_live.saberi(None, b_) == b_ and gemini_live.saberi(None, b_) is not b_, z_)
    # the estimate rate is a constant measured by probes/gemini_rate.py: a constant without a measurement is a failure
    kurs = open(os.path.join(os.path.dirname(__file__), "..", "tests", "data",
                             "gemini_rate.out"), encoding="utf-8").read()
    proveri("gem: estimate rate = measurement on raw data (tests/data/gemini_rate.out): output 25.000 tok/s, input median 23.97, "
            "call 71/147 tok/char",
            gemini_live.OCENA_IZLAZ_TOK_S == 25.0 and "= 25.000 tok/s" in kurs.split("OUTPUT:")[1].split("\n")[0]
            and gemini_live.OCENA_ULAZ_TOK_S == 23.97 and "med 23.97" in kurs.split("INPUT:")[1]
            and gemini_live.OCENA_POZIV_TOK_ZNAK == round(71 / 147, 3) and "out non-audio 71" in kurs,
            f"{gemini_live.OCENA_IZLAZ_TOK_S} {gemini_live.OCENA_ULAZ_TOK_S} {gemini_live.OCENA_POZIV_TOK_ZNAK}")

    async with Server(lambda n, s: [poziv_f("prebaci", {}), KRAJ]) as s:
        p, d = gem_poziv(s.url)
        await d.pripremi("sr")
        akcije = []

        async def akcija(tag, o):
            akcije.append(tag)
        p._akcija = akcija
        o = await hod(p, d, "Hitno mi je.")
        proveri("gem: a closing tag without speech: no function response, the turn ends with the handoff action",
                s.sve("toolResponse") == [] and o.text.strip() == "[PREBACI]" and akcije == ["[PREBACI]"],
                f"{s.sve('toolResponse')} {o.text!r} {akcije}")
        await d.zatvori()

    async with Server(lambda n, s: [poziv_f("prebaci", {}), zvuk(), tr("Odmah vas povezujem sa dežurnim lekarom."), KRAJ]) as s:
        p, d = gem_poziv(s.url)
        await d.pripremi("sr")
        akcije = []

        async def akcija3(tag, o):
            akcije.append(tag)
        p._akcija = akcija3
        o = await hod(p, d, "Hitno mi je.")
        proveri("gem: speech plus a closing tag: the tag is at the end of the speech and executed, no function response",
                o.text.startswith("Odmah vas povezujem") and o.text.endswith("[PREBACI]") and akcije == ["[PREBACI]"]
                and s.sve("toolResponse") == [], f"{o.text!r} {akcije}")
        await d.zatvori()


async def otkaz_i_greske():
    async with Server(lambda n, s: [zvuk(), tr("Pregled "), "STANI", tr("košta."), KRAJ]) as s:
        p, d = gem_poziv(s.url)
        await d.pripremi("sr")
        o = agent.Odgovor(1, "Koliko košta?")
        d.oznaci(o.cid)
        p.cur = o
        zad = asyncio.create_task(p._odgovor(o))
        for _ in range(200):
            if any(e == "llm_prvi" for e, _ in p.dogadjaji):
                break
            await asyncio.sleep(0.01)
        zad.cancel()
        try:
            await zad
        except asyncio.CancelledError:
            pass
        await dok(lambda: s.sesije[0]["zatvorena"])
        proveri("gem: a cancelled turn closes its session (the protocol has no cancel), no model audio",
                s.sesije[0]["zatvorena"] and not o.audio, f"{s.sesije[0]['zatvorena']} {len(o.audio)}")
        s.stani.set()
        await d.zatvori()

    async with Server(lambda n, s: [zvuk(), "ZATVORI"] if n == 0 else [zvuk(), tr("Izvolite."), KRAJ]) as s:
        p, d = gem_poziv(s.url)
        await d.pripremi("sr")
        try:
            await hod(p, d, "Halo?")
        except TimeoutError:
            pass
        prvi = list(p.zamene)
        o2 = await hod(p, d, "Halo, čujete li me?", seq=2)
        proveri("gem: a session dropped mid-turn gives greska_hod, the next turn runs in a spare session",
                prvi == ["greska_hod"] and p.history[-1]["content"] == "Izvolite." and len(o2.audio) == 1, f"{prvi} {p.history[-1:]}")
        await d.zatvori()

    # the spare session died (120 s of inactivity, 1008): the turn opens a new one instead of failing
    async with Server(lambda n, s: [zvuk(), tr("Izvolite."), KRAJ]) as s:
        p, d = gem_poziv(s.url)
        await d.pripremi("sr")
        rez = await d.rezerva
        await rez.ws.close()
        await asyncio.sleep(0.05)
        o = await hod(p, d, "Halo?")
        proveri("gem: a dead spare session: the turn runs in a new one", p.history[-1]["content"] == "Izvolite." and len(s.sesije) >= 2,
                f"{p.history[-1:]} {len(s.sesije)}")
        await d.zatvori()


async def tisina():
    stari = gemini_live.TISINA_S
    gemini_live.TISINA_S = 0.2
    try:
        async with Server(lambda n, s: [zvuk(), "STANI"]) as s:
            p, d = gem_poziv(s.url)
            await d.pripremi("sr")
            o = await hod(p, d, "Halo?")
            await dok(lambda: s.sesije[0]["zatvorena"])
            proveri("gem: vendor silence beyond the deadline: phrase greska_hod (first failure in a row), turn session closed, no model audio",
                    p.zamene == ["greska_hod"] and s.sesije[0]["zatvorena"] and not o.audio
                    and any("tišina" in kw.get("err", "") for e, kw in p.dogadjaji if e == "greska"), f"{p.zamene}")
            s.stani.set()
            await d.zatvori()
    finally:
        gemini_live.TISINA_S = stari


async def g2():
    """Before the sign that audio was received (ACTIVITY_END, inputTranscription, a reply) the silence deadline grows with
    the length of the caller audio; audio that went out in a cancelled turn is not sent again by the next turn."""
    stari = gemini_live.TISINA_S, gemini_live.PRIJEM_S_PO_S
    gemini_live.TISINA_S, gemini_live.PRIJEM_S_PO_S = 0.2, 0.05  # 8 s of audio -> a 0.6 s receive deadline
    zv = [(GOVOR, True)] * 400
    try:
        kraj_akt = {"voiceActivity": {"type": "ACTIVITY_END", "audioOffset": "8s"}}  # shape taken from raw data of a live call
        async with Server(lambda n, s: [0.4, kraj_akt, zvuk(), tr("Izvolite."), KRAJ]) as s:
            p, d = gem_poziv(s.url)
            await d.pripremi("sr")
            o = await hod(p, d, "Halo, treba mi termin.", zvuk_pozivaoca=zv)
            proveri("gem: ACTIVITY_END later than the silence deadline but within the receive deadline of a long audio is not an error, the turn is spoken",
                    not p.zamene and o.audio and not any(e == "greska" for e, _ in p.dogadjaji), f"{p.zamene}")
            await d.zatvori()
        async with Server(lambda n, s: [1.0, kraj_akt, zvuk(), tr("Izvolite."), KRAJ]) as s:
            p, d = gem_poziv(s.url)
            await d.pripremi("sr")
            o = await hod(p, d, "Halo, treba mi termin.", zvuk_pozivaoca=zv)
            proveri("gem: no receive sign beyond the receive deadline gives the tišina error, no model audio",
                    p.zamene == ["greska_hod"] and not o.audio
                    and any("tišina vendora 0.6" in kw.get("err", "") for e, kw in p.dogadjaji if e == "greska"),
                    f"{p.zamene} {[kw for e, kw in p.dogadjaji if e == 'greska']}")
            await d.zatvori()
        async with Server(lambda n, s: [0.1, kraj_akt, 0.4, zvuk(), tr("Izvolite."), KRAJ]) as s:
            p, d = gem_poziv(s.url)
            await d.pripremi("sr")
            o = await hod(p, d, "Halo, treba mi termin.", zvuk_pozivaoca=zv)
            proveri("gem: after the receive sign the deadline is TISINA_S per message again: a longer pause is an error",
                    p.zamene == ["greska_hod"] and any("tišina vendora 0.2" in kw.get("err", "") for e, kw in p.dogadjaji
                                                   if e == "greska"), f"{p.zamene}")
            await d.zatvori()
        # a function call (toolCall) is a sign that audio was received: after it the deadline is TISINA_S per message
        # the vendor sent a call and went silent: the deadline after it is TISINA_S (0.2 s), not the receive deadline of a long audio (0.6 s)
        # (a function without booking: the booking call ends the turn by itself)
        async with Server(lambda n, s: [0.1, poziv_f("bez_snimanja", {})]) as s:
            p, d = gem_poziv(s.url)
            await d.pripremi("sr")
            o = await hod(p, d, "Ana Petrović, 0641234567, subota u deset.", zvuk_pozivaoca=zv)
            proveri("gem: toolCall is a sign of received audio, after it the deadline is TISINA_S, not the receive deadline",
                    p.zamene == ["greska_hod"]
                    and any("tišina vendora 0.2" in kw.get("err", "") for e, kw in p.dogadjaji if e == "greska"),
                    f"{p.zamene} {[kw for e, kw in p.dogadjaji if e == 'greska']}")
            await d.zatvori()
    finally:
        gemini_live.TISINA_S, gemini_live.PRIJEM_S_PO_S = stari

    # a turn cancelled while the caller audio is still being sent (_posalji_zvuk waits): the audio is not lost,
    # the next turn sends it whole, without the earlier part as text
    async with Server(lambda n, s: [zvuk(), tr("Izvolite."), USAGE, KRAJ]) as s:
        p, d = gem_poziv(s.url)
        await d.pripremi("sr")
        usao, stoj = asyncio.Event(), asyncio.Event()
        pravi = d._posalji_zvuk

        async def spori(ses, pcm16):
            d._posalji_zvuk = pravi  # only the first send waits
            usao.set()
            await stoj.wait()
            await pravi(ses, pcm16)
        d._posalji_zvuk = spori
        for fr, g in [(TISINA, False)] * 5 + [(GOVOR, True)] * 10:
            d.zvuk_pozivaoca(fr, g)
        o = agent.Odgovor(1, "Halo,")
        d.oznaci(o.cid, ["Halo,"])
        p.cur = o
        zad = asyncio.create_task(p._odgovor(o))
        await asyncio.wait_for(usao.wait(), 2)
        zad.cancel()
        try:
            await zad
        except asyncio.CancelledError:
            pass
        p.cur = None
        await hod(p, d, "Halo, treba mi termin.", seq=2, zvuk_pozivaoca=[(GOVOR, True)] * 3,
                  tekstovi=["Halo,", "treba mi termin."])
        ses = [x for x in s.sesije if any("audio" in (m.get("realtimeInput") or {}) for m in x["primljeno"])]
        prim = ses[-1]["primljeno"] if ses else []
        cc = next((m["clientContent"] for m in prim if "clientContent" in m), {})
        poslat = b"".join(base64.b64decode(m["realtimeInput"]["audio"]["data"]) for m in prim
                          if "audio" in (m.get("realtimeInput") or {}))
        proveri("gem: a turn cancelled before the audio is fully sent: the next one sends the caller audio whole, not the earlier part as text",
                len(ses) == 1 and len(poslat) == 18 * 160 * 2 * 2
                and {"role": "user", "parts": [{"text": "Halo,"}]} not in cc.get("turns", []),
                f"{len(ses)} {len(poslat)} {json.dumps(cc.get('turns', [])[-2:], ensure_ascii=False)[:200]}")
        await d.zatvori()

    # a turn cancelled after its audio was sent: the next turn sends only the new audio, the earlier part goes as text from our own Scribe
    async with Server(lambda n, s: ["STANI"] if n == 0 else [zvuk(), tr("Izvolite."), USAGE, KRAJ]) as s:
        p, d = gem_poziv(s.url)
        await d.pripremi("sr")
        for fr, g in [(TISINA, False)] * 5 + [(GOVOR, True)] * 10:
            d.zvuk_pozivaoca(fr, g)
        o = agent.Odgovor(1, "Halo,")
        d.oznaci(o.cid, ["Halo,"])
        p.cur = o
        zad = asyncio.create_task(p._odgovor(o))
        await dok(lambda: s.sesije and any((m.get("realtimeInput") or {}).get("activityEnd") is not None
                                           for m in s.sesije[0]["primljeno"]))
        zad.cancel()
        try:
            await zad
        except asyncio.CancelledError:
            pass
        p.cur = None
        await dok(lambda: len(s.sesije) >= 2)
        await hod(p, d, "Halo, treba mi termin.", seq=2, zvuk_pozivaoca=[(GOVOR, True)] * 3,
                  tekstovi=["Halo,", "treba mi termin."])
        prim = s.sesije[1]["primljeno"] if len(s.sesije) > 1 else []
        cc = next((m["clientContent"] for m in prim if "clientContent" in m), {})
        poslat = b"".join(base64.b64decode(m["realtimeInput"]["audio"]["data"]) for m in prim
                          if "audio" in (m.get("realtimeInput") or {}))
        proveri("gem: a turn after a cancelled one: the earlier part as text before the context, only the new part as audio",
                len(poslat) == 3 * 160 * 2 * 2 and cc.get("turns", [])[-2:-1] == [{"role": "user", "parts": [{"text": "Halo,"}]}]
                and cc["turns"][-1]["parts"][0]["text"].startswith(gemini_live.KONTEKST),
                f"{len(poslat)} {json.dumps(cc.get('turns', [])[-2:], ensure_ascii=False)[:200]}")
        s.stani.set()
        await d.zatvori()


async def sobiraj(tok):
    """The whole izgovori stream: (audio chunks, transcript chunks, kinds in order)."""
    zv, tk, vidovi, t_zvuk = [], "", [], None
    async for kind, x, _ in tok:
        vidovi.append(kind)
        if kind == "audio":
            zv.append(x)
            t_zvuk = t_zvuk or asyncio.get_running_loop().time()
        elif kind == "text":
            tk += x
    return zv, tk, vidovi, asyncio.get_running_loop().time() - (t_zvuk or 0)


async def izgovori_():
    async with Server(lambda n, s: [zvuk(), tr("Subota "), 0.4, tr("u deset."), USAGE, KRAJ]) as s:
        p, d = gem_poziv(s.url)
        zv, tk, vidovi, posle_zvuka = await sobiraj(d.izgovori("Subota u deset.", "sr", seq=4))
        await dok(lambda: s.sesije and s.sesije[0]["zatvorena"])  # the socket close reaches the server
        setup = s.sesije[0]["primljeno"][0]["setup"]
        cc = s.sve("clientContent")
        proveri("gem: verbatim speech of a code text: a separate session without functions, the text as the user turn, audio and transcript",
                "tools" not in setup and setup["systemInstruction"]["parts"][0]["text"] == openai_realtime.IZGOVORI
                and cc == [{"turns": [{"role": "user", "parts": [{"text": "Subota u deset."}]}], "turnComplete": True}]
                and tk == "Subota u deset." and sum(len(x) for x in zv) == 480 and s.sesije[0]["zatvorena"], f"{tk!r}")
        # audio and transcript come out as they arrive, not as a list after turnComplete
        proveri("gem: verbatim speech streams as it arrives: audio, then transcript chunks",
                vidovi == ["audio", "text", "text"] and posle_zvuka >= 0.3, f"{vidovi} {posle_zvuka:.2f}")
        pot = [kw for e, kw in p.dogadjaji if e == "s2s_potrosnja"]
        proveri("gem: usage of verbatim speech goes to the call log as an event with the turn number", len(pot) == 1
                and pot[0]["vrsta"] == "izgovori" and pot[0]["usage"]["in"] == 700 and pot[0].get("seq") == 4, str(pot))
        proveri("gem: speech up to turnComplete with usage produces no \"no usage\" event",
                not [e for e, _ in p.dogadjaji if e == "s2s_potrosnja_nema"], str(p.dogadjaji[-3:]))
    # the stream closed before turnComplete (deadline, mismatch, cancelled turn): Gemini sends usageMetadata only with it,
    # so the usage is unknown and the event s2s_potrosnja_nema is written (the counter treats it as a measurement failure, not zero)
    async with Server(lambda n, s: [zvuk(), tr("Subota "), 2.0, tr("u deset."), USAGE, KRAJ]) as s:
        p, d = gem_poziv(s.url)
        tok = d.izgovori("Subota u deset.", "sr", seq=7)
        async for kind, x, _ in tok:
            if kind == "text":
                break
        await tok.aclose()
        nema = [kw for e, kw in p.dogadjaji if e == "s2s_potrosnja_nema"]
        proveri("gem: verbatim speech closed before turnComplete gives s2s_potrosnja_nema with the turn number and no s2s_potrosnja",
                [(x.get("vrsta"), x.get("seq")) for x in nema] == [("izgovori", 7)]
                and not [e for e, _ in p.dogadjaji if e == "s2s_potrosnja"], str(p.dogadjaji[-3:]))


async def ponovi_sverku():
    """A repeat of an interrupted readback by code through the whole GeminiLive (Poziv._odgovor ->
    S2S.govor_koda -> Zadrzan._zavrsi -> _izgovori): the model is not asked, the readback is spoken as verbatim speech of a
    separate session without functions, and the tag waits for a "yes" to the repeat."""

    tel = "0642223344"
    zapis = f"[ZAKAZI|Jelena Stojanović|{tel}|četvrtak 10:30|dr Marković|pregled]"

    def postavi(p):
        """A call after a code readback interrupted by an agreement: the tag waits, the readback was not finished."""
        p.jezik, p.jezik_utvrdjen, p.tel = "sr", True, tel
        p.ceka_potvrdu = zapis
        p.sverka_koda = agent.sverka_oznake(zapis, p.jezik, p.kal, p.tel)
        p.sverka_hod = agent.Odgovor(4, "")
        p.sverka_hod.odsviran = False
        p.history = [{"role": "user", "content": "Jelena Stojanović, 064 222 33 44"},
                     {"role": "assistant", "content": p.sverka_koda}]
        return p.sverka_koda

    def ev(p, ime):
        return [kw for e, kw in p.dogadjaji if e == ime]
    tekst = {}
    async with Server(lambda n, s: [zvuk(), tr(tekst.get("s", "")), USAGE, KRAJ]) as s:
        p, d = gem_poziv(s.url)
        sverka = tekst["s"] = postavi(p)
        o = await hod(p, d, "Da.", seq=5)
        dos = ev(p, "s2s_doslovno")
        cc = s.sve("clientContent")
        proveri("gem: a readback interrupted by an agreement is repeated by code: the model is not asked, the readback is verbatim speech, the tag waits",
                not ev(p, "s2s_ulaz") and cc == [{"turns": [{"role": "user", "parts": [{"text": sverka}]}], "turnComplete": True}]
                and dos and dos[0]["ok"] and o.audio and p.ceka_potvrdu == zapis
                and [k.get("pokusaj") for k in ev(p, "sverka_ponovljena")] == [1],
                f"{cc} {dos} {p.ceka_potvrdu} {ev(p, 'sverka_ponovljena')}")
        await d.zatvori()


async def ishod_posle_potvrde():
    """The caller said "yes" to a readback that code had spoken, and Gemini answered with a new zakazi call without speech
    (the turn ends at the booking call). The result is spoken by code (ISHOD), the turn is spoken and recorded, and the
    tag is executed by the calendar. Otherwise a turn without audio would be cancelled and the booking silently lost."""

    tel = "0642223344"
    zapis = f"[ZAKAZI|Jelena Stojanović|{tel}|četvrtak 10:30|dr Marković|pregled]"

    def ev(p, ime):
        return [kw for e, kw in p.dogadjaji if e == ime]
    ishod = {}

    def sc(n, ses):
        model = any("tools" in (m.get("setup") or {}) for m in ses["primljeno"])
        if model:  # model turn: a booking call again, no speech
            return [poziv_f("zakazi", {"ime_prezime": "Jelena Stojanović", "telefon": tel, "termin": "četvrtak 10:30",
                                       "lekar": "dr Marković", "razlog": "pregled"}), KRAJ]
        return [zvuk(), tr(ishod.get("t", "")), USAGE, KRAJ]  # code speech: a separate session without functions
    async with Server(sc) as s:
        p, d = gem_poziv(s.url)
        p.jezik, p.jezik_utvrdjen, p.tel = "sr", True, tel
        p.ceka_potvrdu = zapis
        p.sverka_koda = agent.sverka_oznake(zapis, p.jezik, p.kal, p.tel)
        p.sverka_hod = agent.Odgovor(4, "")
        p.sverka_hod.odsviran = True
        p.history = [{"role": "user", "content": "Jelena Stojanović, 064 222 33 44"},
                     {"role": "assistant", "content": p.sverka_koda}]
        ishod["t"] = "Upisano: Jelena Stojanović, četvrtak, 10:30, doktorka Marković."  # ISHOD literally: the expectation does not come from the code under test
        o = await hod(p, d, "Da, sve je tačno.", seq=5)
        akc = ev(p, "akcija")
        proveri("gem: a \"yes\" to the readback, the model answered with a booking call without speech: code speaks the result, the turn is spoken, "
                "the booking is executed",
                not getattr(o, "zavisao", False) and ev(p, "s2s_kraj_na_zapisu")
                and [x.get("tekst") for x in ev(p, "ishod_koda")] == [ishod["t"]] and ishod["t"]
                and o.audio
                and [(x.get("tag"), x.get("rezultat", "")[:9]) for x in akc] == [(zapis, "zakazano:")]
                and p.ceka_potvrdu is None and any(z.okno == "četvrtak 10:30" for z in p.kal.moje),
                f"{ev(p, 'izvrsi_kod')} {ev(p, 'ishod_koda')} {akc} {bool(o.audio)} {p.ceka_potvrdu}")
        await d.zatvori()


async def zatvaranje():
    """Reliable closing: cancelling during setup closes the connection; cancelling during a close does not leave the session
    open; a call close cancelled on the first session still closes the others."""
    pravi_connect = gemini_live.websockets.connect
    stop_setup, u_setup, stop_close, u_close = asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def connect(*a, **kw):
        ws = await pravi_connect(*a, **kw)
        pravi_send, pravi_close = ws.send, ws.close

        async def send(poruka):
            if '"setup"' in poruka and not stop_setup.is_set():
                u_setup.set()
                await stop_setup.wait()
            await pravi_send(poruka)

        async def close(*x, **y):
            if not stop_close.is_set():
                u_close.set()
                await stop_close.wait()
            await pravi_close(*x, **y)
        ws.send, ws.close = send, close
        return ws

    def setup():
        return {"model": gemini_live.MODEL}

    # 1. the spare session is cancelled during setup (the call closes): the connection is closed, not left without an owner
    async with Server(lambda n, ses: []) as s:
        stop_close.set()
        gemini_live.websockets.connect = connect
        try:
            t = asyncio.create_task(gemini_live.Sesija(s.url, setup()).otvori())
            await asyncio.wait_for(u_setup.wait(), 2)
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
            await dok(lambda: len(s.sesije) == 1 and s.sesije[0]["zatvorena"])
        finally:
            gemini_live.websockets.connect = pravi_connect
        proveri("gem close: cancelling during setup closes the connection",
                len(s.sesije) == 1 and s.sesije[0]["zatvorena"], f"{s.sesije}")
    # 2. cancelling during a session close: the session is cancelled at once, the close is finished, the reader is cancelled
    stop_setup.set()
    stop_close.clear()
    u_close.clear()
    async with Server(lambda n, ses: []) as s:
        gemini_live.websockets.connect = connect
        try:
            ses = await gemini_live.Sesija(s.url, setup()).otvori()
            citac = ses._citac
            z = asyncio.create_task(ses.zatvori())
            await asyncio.wait_for(u_close.wait(), 2)
            z.cancel()
            try:
                await z
            except asyncio.CancelledError:
                pass
            snjato = ses.ws is None and not ses.ziva()
            stop_close.set()
            await dok(lambda: s.sesije[0]["zatvorena"] and citac.done())
        finally:
            gemini_live.websockets.connect = pravi_connect
        proveri("gem close: cancelling during a close: the session is cancelled at once, the close is finished, the reader is cancelled",
                snjato and s.sesije[0]["zatvorena"] and citac.done(), f"{snjato} {s.sesije} {citac.done()}")
    # 3. the call close is cancelled while the first session is closing: all sessions are closed
    stop_close.clear()
    u_close.clear()
    async with Server(lambda n, ses: []) as s:
        p, d = gem_poziv(s.url)
        gemini_live.websockets.connect = connect
        try:
            for _ in range(2):
                d.sesije.add(await gemini_live.Sesija(s.url, setup()).otvori())
            z = asyncio.create_task(d._zatvori())
            await asyncio.wait_for(u_close.wait(), 2)
            z.cancel()
            try:
                await z
            except asyncio.CancelledError:
                pass
            stop_close.set()
            await dok(lambda: len(s.sesije) == 2 and all(x["zatvorena"] for x in s.sesije))
        finally:
            gemini_live.websockets.connect = pravi_connect
        proveri("gem close: a call close cancelled on the first session still closes all",
                len(s.sesije) == 2 and all(x["zatvorena"] for x in s.sesije) and not d.sesije,
                f"{[x['zatvorena'] for x in s.sesije]} {len(d.sesije)}")


async def s2s_session_checks():
    """A: a turn cancelled while waiting for the spare session does not silence the call; a turn cancelled right after
    taking a session does not leave it open; opening the verbatim speech session is bounded by its own deadline."""
    sesije, spora = [], {}

    async def obradi(ws):
        ses = {"zatvorena": False}
        n = len(sesije)
        sesije.append(ses)
        try:
            async for raw in ws:
                m = json.loads(raw)
                if "setup" in m:
                    await asyncio.sleep(spora.get(n, 0))
                    await ws.send(json.dumps({"setupComplete": {}}))
                elif (m.get("realtimeInput") or {}).get("activityEnd") is not None or \
                        (m.get("clientContent") or {}).get("turnComplete"):
                    for x in [zvuk(), tr("Dobar dan."), USAGE, KRAJ]:
                        await ws.send(json.dumps(x))
                        await asyncio.sleep(0.005)
        except websockets.ConnectionClosed:
            pass
        ses["zatvorena"] = True
    srv = await websockets.serve(obradi, "127.0.0.1", 0)
    url = f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}/ws/x"
    try:
        # A1. turn 2 is cancelled (barge-in) while waiting for the spare session (setup of session 2 takes 0.5 s): turns 3 and 4 are spoken
        spora.clear()
        spora[1] = 0.5
        p, d = gem_poziv(url)
        await d.pripremi("sr")
        p.history = [{"role": "user", "content": "(poziv je primljen)"}]
        await hod(p, d, "Halo?", 1)
        o2 = agent.Odgovor(2, "Koliko?")
        d.oznaci(o2.cid)
        p.cur = o2
        t2 = asyncio.create_task(p._odgovor(o2))
        await asyncio.sleep(0.15)
        t2.cancel()
        try:
            await t2
        except BaseException:
            pass
        rezerva_ziva = d.rezerva is not None and not d.rezerva.cancelled()
        try:
            o3 = await hod(p, d, "Da li ste tu?", 3)
            o4 = await hod(p, d, "Halo?", 4)
            a3, a4, gr = len(o3.audio), len(o4.audio), None
            gr = "zavisao" if getattr(o3, "zavisao", False) or getattr(o4, "zavisao", False) else None
        except asyncio.CancelledError:
            a3, a4, gr = 0, 0, "CancelledError"
        proveri("gem: a turn cancelled while waiting for the spare session: the spare is kept, the next turns are spoken",
                rezerva_ziva and a3 and a4 and gr is None, f"{rezerva_ziva} {a3} {a4} {gr}")
        await d.zatvori()
        # A3. the call closes while a turn waits for the spare session: the turn ends with a refusal, no new session is opened
        spora.clear()
        sesije.clear()
        p, d = gem_poziv(url)
        await d.pripremi("sr")
        p.history = [{"role": "user", "content": "(poziv je primljen)"}]
        spora[1] = 0.5
        await hod(p, d, "Halo?", 1)
        o2 = agent.Odgovor(2, "Koliko?")
        d.oznaci(o2.cid)
        p.cur = o2
        t2 = asyncio.create_task(p._odgovor(o2))
        await asyncio.sleep(0.15)
        await d.zatvori()
        try:
            await asyncio.wait_for(t2, 3)
            kraj = "zavrsen"
        except BaseException as e:
            kraj = type(e).__name__
        await asyncio.sleep(0.6)  # a window in which a wrongly opened new session would reach the stub
        await dok(lambda: all(x["zatvorena"] for x in sesije))
        proveri("gem: the call closed while a turn waits for the spare session: the turn is over, no new session, all closed",
                kraj == "zavrsen" and len(sesije) == 2 and all(x["zatvorena"] for x in sesije) and not d.sesije,
                f"{kraj} {sesije} {len(d.sesije)}")
        # A2. a turn is cancelled right after taking a session (the s2s_sesija event yields the loop): the turn session is closed, not left hanging
        spora.clear()
        sesije.clear()
        p, d = gem_poziv(url)
        await d.pripremi("sr")
        p.history = [{"role": "user", "content": "(poziv je primljen)"}]
        kocnica, u_kocnici, pravi_ev = asyncio.Event(), asyncio.Event(), d.ev

        async def ev(ime_, **kw):
            if ime_ == "s2s_sesija" and not kocnica.is_set():
                u_kocnici.set()
                await kocnica.wait()
            await pravi_ev(ime_, **kw)
        d.ev = ev
        o = agent.Odgovor(1, "Halo?")
        d.oznaci(o.cid)
        p.cur = o
        t = asyncio.create_task(p._odgovor(o))
        await asyncio.wait_for(u_kocnici.wait(), 2)
        t.cancel()
        try:
            await t
        except BaseException:
            pass
        kocnica.set()
        await dok(lambda: sesije and sesije[0]["zatvorena"])
        proveri("gem: a turn cancelled right after taking a session: the turn session is closed and cancelled",
                sesije[0]["zatvorena"] and not d.sesije, f"{sesije} {len(d.sesije)}")
        await d.zatvori()
        # verbatim speech: opening the session is bounded by the first-sound deadline (engine.IZGOVORI_PRVI_S, the deadline is held by
        # ZadrzanKoda.slusaj), and at the deadline the connection is closed
        spora.clear()
        sesije.clear()
        spora[0] = 1.0
        stari = engine.IZGOVORI_PRVI_S
        engine.IZGOVORI_PRVI_S = 0.3
        p, d = gem_poziv(url)
        t0 = asyncio.get_running_loop().time()
        try:
            zk = engine.ZadrzanKoda(d, "izg", asyncio.Queue(), "sr", "Subota u deset.")
            gr = await zk.slusaj(d.izgovori("Subota u deset.", "sr"))
        finally:
            engine.IZGOVORI_PRVI_S = stari
        trajalo = asyncio.get_running_loop().time() - t0
        await dok(lambda: sesije and sesije[0]["zatvorena"])  # the stub finishes its setup (1 s) and sees the close
        proveri("gem: opening the verbatim speech session is bounded by the first-sound deadline, at the deadline the connection is closed",
                gr == "rok" and trajalo < 0.7 and sesije and sesije[0]["zatvorena"],
                f"{gr} {trajalo:.2f} {sesije}")
        proveri("gem: a deadline before the verbatim speech request is sent writes no \"no usage\" event (the request never went out)",
                not [e for e, _ in p.dogadjaji if e == "s2s_potrosnja_nema"], str(p.dogadjaji[-3:]))
        await d.zatvori()
    finally:
        srv.close()
        await srv.wait_closed()


async def main():
    zvuk_proba()
    await sesija_i_hod()
    await funkcije()
    await otkaz_i_greske()
    await tisina()
    await g2()
    await izgovori_()
    await ponovi_sverku()
    await ishod_posle_potvrde()
    await zatvaranje()
    await s2s_session_checks()
    await sirovo_()


async def sirovo_():
    """The DIAG_SIROVO raw data hook for Gemini: the same format as the estimate rate (probes/gemini_rate.py): the base64
    length of the model audio, clientContent as a number of turns, no caller audio is written; outside runs/ the adapter
    refuses at creation."""
    import shutil
    import tempfile
    from receptionist import raw_log
    os.makedirs(raw_log.RUNS, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sirovo_test_", dir=raw_log.RUNS) as dd:
        f = f"{dd}/{raw_log.IME}"
        os.environ["DIAG_SIROVO"] = f
        try:
            async with Server(lambda n, s: [zvuk(), tr("Izvolite."), USAGE, KRAJ]) as s:
                p, d = gem_poziv(s.url)
                await d.pripremi("sr")
                await hod(p, d, "Dobar dan.", zvuk_pozivaoca=[(b"\x10" * 160, True)] * 10)
                await d.zatvori()
            redovi = [json.loads(x) for x in open(f, encoding="utf-8")]
        finally:
            del os.environ["DIAG_SIROVO"]
        ulaz = [r["m"] for r in redovi if r["smer"] == "in"]
        izlaz = [r["m"] for r in redovi if r["smer"] == "out"]
        dl = [p_["inlineData"]["data"] for m in ulaz
              for p_ in ((m.get("serverContent") or {}).get("modelTurn") or {}).get("parts", [])]
        proveri("gem raw data: DIAG_SIROVO inside runs/: model audio as base64 length, transcript and usage as received, "
                "setup and clientContent without text, no caller audio",
                {r["v"] for r in redovi} == {"gemini"} and dl == [len(zvuk()["serverContent"]["modelTurn"]["parts"][0]
                                                                      ["inlineData"]["data"])]
                and any((m.get("serverContent") or {}).get("outputTranscription") == {"text": "Izvolite."} for m in ulaz)
                and any(m.get("usageMetadata") == USAGE["usageMetadata"] for m in ulaz)
                and {"setup": "..."} in izlaz and any(isinstance((m.get("clientContent") or {}).get("n_turns"), int)
                                                      for m in izlaz)
                and not any("audio" in (m.get("realtimeInput") or {}) for m in izlaz)
                and any("activityEnd" in (m.get("realtimeInput") or {}) for m in izlaz), f"{len(redovi)} {dl}")
    # without DIAG_SIROVO the hook opens no file (a turn with speech, usage and caller audio)
    os.environ.pop("DIAG_SIROVO", None)
    otvoreno, pravi_open = [], open

    def lazni_open(*a, **kw):
        otvoreno.append(a[0] if a else kw.get("file"))
        return pravi_open(*a, **kw)
    raw_log.open = lazni_open
    try:
        async with Server(lambda n, s: [zvuk(), tr("Izvolite."), USAGE, KRAJ]) as s:
            p, d = gem_poziv(s.url)
            await d.pripremi("sr")
            o = await hod(p, d, "Dobar dan.", zvuk_pozivaoca=[(b"\x10" * 160, True)] * 10)
            await d.zatvori()
    finally:
        del raw_log.open
    proveri("gem raw data: without DIAG_SIROVO the hook opens no files", otvoreno == [] and "Izvolite." in o.text,
            f"{otvoreno} {o.text!r}")
    os.environ["DIAG_SIROVO"] = os.path.join(tempfile.gettempdir(), "sirovo_van_runs", raw_log.IME)  # the name is right: the refusal is only about the place
    try:
        try:
            gem_poziv("ws://127.0.0.1:9/x")
            van = "no refusal"
        except ValueError as e:
            van = str(e)
    finally:
        del os.environ["DIAG_SIROVO"]
    proveri("gem raw data: DIAG_SIROVO outside runs/: ValueError when the adapter is created, no file made",
            van.startswith("DIAG_SIROVO: the raw file is only allowed inside") and not os.path.exists(os.path.join(tempfile.gettempdir(), "sirovo_van_runs")), van)
    # the raw file name is one, fixed by the hook (raw_log.IME), otherwise the rate probe would not find it
    with tempfile.TemporaryDirectory(prefix="sirovo_ime_", dir=raw_log.RUNS) as dd:
        os.environ["DIAG_SIROVO"] = f"{dd}/sirovo_gemini.jsonl"
        try:
            try:
                gem_poziv("ws://127.0.0.1:9/x")
                ime = "no refusal"
            except ValueError as e:
                ime = str(e)
        finally:
            del os.environ["DIAG_SIROVO"]
        proveri("gem raw data: DIAG_SIROVO inside runs/ with another file name: ValueError, no file made",
                ime.startswith("DIAG_SIROVO: the raw file name must be raw_log.jsonl") and os.listdir(dd) == [], ime)
        # the hook reader: lines of one vendor in order; a line without v (the format before the hook) is a refusal, not skipped
        with open(f"{dd}/{raw_log.IME}", "w", encoding="utf-8") as f_:
            for r in ({"t": 1, "v": "gemini", "smer": "in", "m": {"a": 1}}, {"t": 2, "v": "openai", "smer": "in", "m": {}},
                      {"t": 3, "v": "gemini", "smer": "out", "m": {"b": 2}}):
                f_.write(json.dumps(r) + "\n")
        citano = [r["t"] for r in raw_log.citaj(dd, "gemini")]
        with open(f"{dd}/{raw_log.IME}", "a", encoding="utf-8") as f_:
            f_.write(json.dumps({"t": 4, "smer": "in", "m": {}}) + "\n")
        try:
            list(raw_log.citaj(dd, "gemini"))
            bez_v = "no refusal"
        except ValueError as e:
            bez_v = str(e)
        proveri("gem raw data: raw_log.citaj returns the lines of a vendor in order, a line without v raises ValueError with the line number",
                citano == [1, 3] and bez_v.endswith(":4: line without the v field, not the raw hook format"), f"{citano} {bez_v}")
    # the rate probe reads raw data through the hook reader: on the recorded samples (hook format) its output is tests/data/gemini_rate.out
    koren, k = os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests/data"
    r_ = subprocess.run([sys.executable, "-m", "probes.gemini_rate", f"{k}/gemini_rate/cascade_g3", f"{k}/gemini_rate/s2s_k9pg"],
                        cwd=koren, capture_output=True, text=True, timeout=120)
    proveri("gem: probes.gemini_rate on tests/data/gemini_rate/*/raw_log.jsonl gives tests/data/gemini_rate.out (the rate numbers)",
            r_.returncode == 0 and r_.stdout == open(f"{koren}/{k}/gemini_rate.out", encoding="utf-8").read(),
            f"rc={r_.returncode} {r_.stderr[-300:]}")
    # the probe reader is the same raw_log.citaj, not its own open(): a line of another vendor in a shared run file does not
    # affect the rate, and a line without v is a probe refusal, not a silently counted turn
    g3 = f"{koren}/{k}/gemini_rate/cascade_g3"
    with tempfile.TemporaryDirectory(prefix="sirovo_proba_", dir=raw_log.RUNS) as dd:
        for ime_ in os.listdir(g3):
            shutil.copy(f"{g3}/{ime_}", dd)
        redovi = open(f"{dd}/{raw_log.IME}", encoding="utf-8").readlines()
        tudji = {"t": 0, "v": "openai", "smer": "in", "m": {"serverContent": {"modelTurn": {"parts": [
            {"inlineData": {"data": 64000}}]}}, "usageMetadata": {"promptTokenCount": 1, "responseTokenCount": 1}}}
        with open(f"{dd}/{raw_log.IME}", "w", encoding="utf-8") as f_:
            f_.writelines(redovi[:1] + [json.dumps(tudji) + "\n"] + redovi[1:])

        def proba(*katalozi):
            return subprocess.run([sys.executable, "-m", "probes.gemini_rate", *katalozi], cwd=koren, capture_output=True,
                                  text=True, timeout=120)
        r_g3, r_dd = proba(g3), proba(dd)
        with open(f"{dd}/{raw_log.IME}", "a", encoding="utf-8") as f_:
            f_.write(json.dumps({k_: v_ for k_, v_ in tudji.items() if k_ != "v"}) + "\n")
        r_bez = proba(dd)
    proveri("gem: probes.gemini_rate reads raw data through raw_log.citaj: an openai line does not affect the rate, a line "
            "without v makes the probe refuse with the line number",
            r_g3.returncode == 0 and r_dd.returncode == 0 and r_dd.stdout.replace(dd, g3) == r_g3.stdout
            and r_bez.returncode != 0 and f":{len(redovi) + 2}: line without the v field" in r_bez.stderr,
            f"rc={r_g3.returncode}/{r_dd.returncode}/{r_bez.returncode} {r_dd.stderr[-200:]} {r_bez.stderr[-200:]}")


if __name__ == "__main__":
    asyncio.run(main())
    print("failures:", bad)
    sys.exit(1 if bad else 0)
