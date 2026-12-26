"""Gemini Live speech-to-speech in the strict mode of engine.S2S.

The protocol follows the Google documentation (aistudio.google.com/docs/live-api, /live-api/capabilities,
/live-api/tools, /live-api/session-management, /live-api/get-started-websocket, /api-reference/live); the model and
the address were verified with a live free request: models.list v1beta lists `models/gemini-4-live` with
bidiGenerateContent, and the WSS address below with the `x-goog-api-key` header answers `setupComplete` (connect
144 ms, setup 256 ms, tests/data/gemini_models.txt).

Why one session per turn: the history of a Gemini session only grows (clientContent is "unconditionally appended to the
conversation history"), a turn can be neither deleted nor replaced, while our history is what was actually heard (the
guard cuts the model speech, a refusal is replaced by a ready phrase). A single session per call would remember what was
cut out. So every turn is a new session: setup (rules, functions, `automaticActivityDetection.disabled`: our own
detector decides the end of the turn) -> clientContent with the history as our text and the turn context (turnComplete
false) -> activityStart, the caller audio as PCM16 16 kHz, activityEnd (with no speech: the utterance as text and
turnComplete true). Connecting and setup cost about 0.4 s, so the next session is opened in advance (a spare one) and
the caller does not wait for it.

Audio: input is "raw 16-bit PCM audio, 16kHz, little-endian", output is "raw 16-bit PCM audio, 24kHz, little-endian";
conversion from/to mu-law 8 kHz is done by our filter (scipy). Actions are the functions of tools.py with
`behavior: NON_BLOCKING` (the model finishes the turn without waiting for the function response). A record call
(zakazi, pomeri, otkazi) ends the turn: there is no function response, the model speech after the call is not awaited,
the code speaks the read-back, and the cost of the turn is an estimate (_ocena). BEZ_SNIMANJA without speech gets a
function response "waiting for confirmation" and model speech after it (scheduling WHEN_IDLE); PREBACI/SPAM have no
function response, the turn ends with the action.
The protocol has no explicit cancel of a response: a cancelled turn closes its session.
"""
import asyncio
import base64
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import numpy as np
import websockets
from scipy import signal

from . import tools, audio, keys, raw_log
from .engine import S2S, Zadrzan
from .openai_realtime import IZGOVORI, NASTAVI, TISINA_S, RTGreska, u_pozadini

# extra deadline for accepting the utterance audio, per 1 s of audio (measured: 8 s of audio -> ACTIVITY_END after 2.26
# s)
PRIJEM_S_PO_S = 0.5

URL = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
MODEL = "models/gemini-4-live"
GLAS = "Kore"  # example voice from the documentation (prebuiltVoiceConfig.voiceName)
SETUP_ROK_S = 10.0
KOMAD_MS = 100  # caller audio goes to the vendor in 100 ms chunks
KONTEKST = "SISTEM (kontekst ovog koraka, ne izgovara se): "
# Rates for estimating the cost of a turn cut off at a record call: usageMetadata arrives only with turnComplete, while
# the turn ends earlier. Measured on our raw capture (probes/gemini_rate.py, output in tests/data/gemini_rate.out, live
# G3 and K9PG runs): audio output 25.00 tokens/s (3 turns with a single session in the raw file, all 25.00; turns that
# mix audio of several sessions are excluded), audio input 23.97 tokens/s (median of 6 turns, range 21.21-24.22), text
# output (a function call) 0.483 tokens per character of the JSON arguments (71 for 147, one turn)
OCENA_IZLAZ_TOK_S = 25.0
OCENA_ULAZ_TOK_S = 23.97
OCENA_POZIV_TOK_ZNAK = 0.483

# low-pass filter for 8 <-> 16 and 24 -> 8 kHz: 3.4 kHz cutoff (telephone band), 96 taps
_FIR16 = signal.firwin(97, 3400, fs=16000)
_FIR24 = signal.firwin(97, 3400, fs=24000)


def u_pcm16k(ulaw: bytes) -> bytes:
    """mu-law 8 kHz -> PCM16 16 kHz little-endian (the whole caller utterance at once, so there are no chunk seams)."""
    x = audio.ulaw2lin(ulaw).astype(np.float64)
    y = np.zeros(len(x) * 2)
    y[::2] = x * 2  # zero insertion plus the filter; the gain of 2 restores the level
    y = signal.lfilter(_FIR16, 1.0, y)
    return np.clip(y, -32768, 32767).astype("<i2").tobytes()


class Iz24k:
    """Streamed PCM16 24 kHz -> mu-law 8 kHz: a stateful filter and every third sample, with no phase break between
    chunks."""

    def __init__(self):
        self.zi = np.zeros(len(_FIR24) - 1)
        self.faza = 0  # how many samples to skip at the start of the next chunk

    def __call__(self, pcm24: bytes) -> bytes:
        x = np.frombuffer(pcm24, dtype="<i2").astype(np.float64)
        if not len(x):
            return b""
        y, self.zi = signal.lfilter(_FIR24, 1.0, x, zi=self.zi)
        z = y[self.faza::3]
        self.faza = (self.faza - len(x)) % 3
        return audio.lin2ulaw(np.clip(z, -32768, 32767))


def funkcije() -> list[dict]:
    """The action functions of tools.py in the Gemini form: functionDeclarations, behavior NON_BLOCKING."""
    return [{"functionDeclarations": [{**f, "behavior": "NON_BLOCKING"} for f in tools.opisi_funkcija()]}]


def istorija(poruke: list[dict], kontekst: str, zvuk: bytes, ranije: str = "") -> tuple[list[dict], bool]:
    """clientContent.turns: the history as our text (tags of past turns become a system note), the turn context as a
    user text marked "SISTEM"; the caller utterance goes separately as its audio (realtimeInput), or as text when there
    is no speech. -> (turns, turnComplete)."""
    turns = []
    for i, m in enumerate(poruke):
        if i == len(poruke) - 1 and m["role"] == "user" and zvuk:
            break
        if m["role"] == "assistant":
            turns.append({"role": "model", "parts": [{"text": tools.bez_oznaka(m["content"])}]})
        else:
            turns.append({"role": "user", "parts": [{"text": m["content"]}]})
    # earlier parts of the utterance whose audio went into a cancelled turn: as text before the audio
    if zvuk and ranije:
        turns.append({"role": "user", "parts": [{"text": ranije}]})
    turns.append({"role": "user", "parts": [{"text": KONTEKST + kontekst}]})
    return turns, not zvuk


class Sesija:
    """One Live session (one turn): setup -> setupComplete, and the reader puts messages into the queue."""

    def __init__(self, url: str, setup: dict):
        self.url, self.setup = url, setup
        self.q: asyncio.Queue = asyncio.Queue()
        self.ws = None
        self._citac = None

    async def otvori(self) -> "Sesija":
        # the whole opening is inside try: a setup refusal, a timeout or a cancellation (the spare session is cancelled
        # when the call closes) after connect closes the connection; otherwise it would stay open with no owner until
        # the vendor times it out for inactivity
        try:
            self.ws = await websockets.connect(self.url,
                                              additional_headers={"x-goog-api-key": keys.get("GEMINI_API_KEY")},
                                              max_size=2**24, ping_interval=10)
            raw_log.zapisi("gemini", "out", {"setup": self.setup})
            await self.ws.send(json.dumps({"setup": self.setup}))
            m = json.loads(await asyncio.wait_for(self.ws.recv(), SETUP_ROK_S))
            raw_log.zapisi("gemini", "in", m)
            if "setupComplete" not in m:
                raise RTGreska(f"gemini setup: {json.dumps(m)[:200]}")
            self._citac = asyncio.create_task(self._citaj(self.ws))
        except BaseException:
            await self.zatvori()
            raise
        return self

    def ziva(self) -> bool:
        return self.ws is not None and self.ws.close_code is None and self._citac is not None and not self._citac.done()

    async def _citaj(self, ws):
        try:
            async for raw in ws:
                m = json.loads(raw)
                raw_log.zapisi("gemini", "in", m)
                self.q.put_nowait(m)
        except websockets.ConnectionClosed:
            pass
        finally:
            self.q.put_nowait({"_zatvorena": ws.close_code, "_razlog": ws.close_reason})

    async def posalji(self, m: dict):
        raw_log.zapisi("gemini", "out", m)
        await self.ws.send(json.dumps(m))

    async def zatvori(self):
        """Closing is reliable even when the turn is cancelled: the session is detached at once (ziva() is False) and
        closed in the background under shield."""
        ws, citac = self.ws, self._citac
        self.ws, self._citac = None, None
        if ws is None and citac is None:
            return
        await u_pozadini(_zatvori_sesiju(ws, citac))


async def _zatvori_sesiju(ws, citac):
    if ws is not None:
        try:
            await ws.close()
        except Exception:
            pass
    if citac is not None:
        citac.cancel()


def potrosnja(u: dict | None) -> dict:
    """Live usageMetadata -> usage of a turn. thoughtsTokenCount and toolUsePromptTokenCount are carried over (measured
    live: totalTokenCount exceeds prompt+response by 1.7-17.5%), and toolUsePromptTokensDetails holds the modalities of
    the tool prompt (api-reference/live); their price is decided by receptionist.cost."""
    u = u or {}
    return {"in": u.get("promptTokenCount", 0), "out": u.get("responseTokenCount", 0),
            "in_cached": u.get("cachedContentTokenCount", 0), "ukupno": u.get("totalTokenCount", 0),
            "misli": u.get("thoughtsTokenCount", 0), "alat_ulaz": u.get("toolUsePromptTokenCount", 0),
            "in_detalji": u.get("promptTokensDetails"), "out_detalji": u.get("responseTokensDetails"),
            "alat_detalji": u.get("toolUsePromptTokensDetails")}


POLJA_ZBIRA = ("in", "out", "in_cached", "ukupno", "misli", "alat_ulaz")
DETALJI_ZBIRA = ("in_detalji", "out_detalji", "alat_detalji")


def saberi(a: dict | None, b: dict) -> dict:
    """Usage of a turn from its parts: token fields are summed, *_detalji by modality; other fields (ocena,
    ocena_osnova) come from b. Gemini Live sends usageMetadata for every generation of a turn, not cumulatively (see the
    raw capture in tests/data/gemini_rate: two lines of one turn with a toolResponse between them), so the generations
    of a turn are summed; the same sum combines the factual usage and the estimate of the second generation of a turn
    cut off at a record call. ukupno is the sum of totalTokenCount of the parts: its excess over the fields is kept for
    the counter diagnostics."""
    if a is None:
        return dict(b)
    z = {**b}
    for k in POLJA_ZBIRA:
        z[k] = (a.get(k) or 0) + (b.get(k) or 0)
    for k in DETALJI_ZBIRA:
        po: dict[str, int] = {}
        for x in (a.get(k) or []) + (b.get(k) or []):
            po[x.get("modality")] = po.get(x.get("modality"), 0) + (x.get("tokenCount") or 0)
        z[k] = [{"modality": m, "tokenCount": n} for m, n in po.items()] or None
    return z


class GeminiLive(S2S):
    """Gemini Live speech-to-speech: one session per turn, a spare session opened in advance; the product rules run in
    the turn (strict mode)."""
    ime = "gemini_live"

    def __init__(self, k, ev, tekuci, sistem: str, model: str = MODEL, glas: str = GLAS, url: str = URL):
        super().__init__(k, ev, tekuci)
        self.model, self.glas, self.url = model, glas, url
        self.instrukcije = tools.UVOD_S2S + sistem
        self.rezerva: asyncio.Task | None = None
        self.sesije: set[Sesija] = set()
        raw_log.putanja()  # a DIAG_SIROVO path outside runs/ is refused before the first call to the vendor
        # usage of the last turn of the call that had usageMetadata (basis for an estimate)
        self.posl_usage: dict | None = None

    def _setup(self, instrukcije: str, alati_: bool) -> dict:
        s = {"model": self.model,
             "generationConfig": {"responseModalities": ["AUDIO"],
                                  "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.glas}}}},
             "systemInstruction": {"parts": [{"text": instrukcije}]},
             "realtimeInputConfig": {"automaticActivityDetection": {"disabled": True}},
             "outputAudioTranscription": {}}
        if alati_:
            s["tools"] = funkcije()
        return s

    def _spremi_rezervu(self):
        self.rezerva = asyncio.create_task(Sesija(self.url, self._setup(self.instrukcije, True)).otvori())

    async def _uzmi(self) -> Sesija:
        """The ready session of the turn (the spare one if alive, otherwise a new one), then a new spare for the next
        turn at once."""
        t0 = time.monotonic()
        s = None
        rezerva = self.rezerva
        if rezerva is not None:
            try:
                # under shield: a turn cancelled while waiting (barge-in) must not cancel the spare session, the next
                # turn takes it (a direct await would cancel it, and every following turn would fail with
                # CancelledError)
                s = await asyncio.shield(rezerva)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling() or not rezerva.cancelled():
                    raise  # the turn itself was cancelled
                # only closing the call (_zatvori) cancels the spare session: the turn ends with a refusal and no new
                # session is opened, otherwise it would open after the call is closed and hang with no owner
                raise RTGreska("gemini: rezervna sesija otkazana (poziv se zatvara)") from None
            except Exception as e:
                await self.ev("rt_greska", kod="rezerva", poruka=keys.skrij(f"{type(e).__name__}: {e}")[:200])
                s = None
            if s is not None and not s.ziva():  # 120 s of inactivity closes the session (1008), goAway
                await s.zatvori()
                s = None
        self._spremi_rezervu()
        if s is None:
            s = await Sesija(self.url, self._setup(self.instrukcije, True)).otvori()
        self.sesije.add(s)
        cur = self.tekuci()
        try:
            await self.ev("s2s_sesija", seq=cur.seq if cur else None, ms=round((time.monotonic() - t0) * 1000))
        except BaseException:
            # the turn was cancelled while the event yielded the loop: the session is not yet owned by the turn, so it
            # is closed here and not at the end of the call
            self.sesije.discard(s)
            await s.zatvori()
            raise
        return s

    async def _pripremi(self, jezik: str):
        self._spremi_rezervu()
        await asyncio.shield(self.rezerva)

    async def _zatvori(self):
        """All sessions of the call are detached at once and closed in the background under shield: a cancellation
        during closing does not leave the other sessions open."""
        rezerva, sesije = self.rezerva, list(self.sesije)
        self.rezerva = None
        self.sesije.clear()
        if rezerva is not None:
            rezerva.cancel()  # opening the spare session closes its own connection (Sesija.otvori)
        await u_pozadini(self._zatvori_sve(rezerva, sesije))

    @staticmethod
    async def _zatvori_sve(rezerva, sesije):
        if rezerva is not None:
            try:
                await (await rezerva).zatvori()
            except BaseException:
                pass
        for s in sesije:
            await s.zatvori()

    async def _posalji_zvuk(self, s: Sesija, pcm16: bytes):
        await s.posalji({"realtimeInput": {"activityStart": {}}})
        korak = 16000 * 2 * KOMAD_MS // 1000
        for i in range(0, len(pcm16), korak):
            await s.posalji({"realtimeInput": {"audio": {"data": base64.b64encode(pcm16[i:i + korak]).decode(),
                                                         "mimeType": "audio/pcm;rate=16000"}}})
        await s.posalji({"realtimeInput": {"activityEnd": {}}})

    async def _odgovor(self, poruke, kontekst, z: Zadrzan):
        zvuk, ranije = self.ulaz_hoda(z.cid)
        cur = self.tekuci()
        await self.ev("s2s_ulaz", seq=cur.seq if cur else None, zvuk_ms=len(zvuk) // 8, model=self.model,
                      **({"ranije": ranije} if ranije else {}))
        iz = Iz24k()
        govor, pozivi, na_kraju, usage, s = "", [], [], None, None
        # usage is the sum of the factual usage of the generations of the turn (the price of the turn); posl_gen is the
        # usage of the last generation: the basis of an estimate (context size), and the sum of generations would double
        # the estimated input
        posl_gen = None
        # turn audio (bytes of z.ceo) and calls at the arrival of the factual usage: what follows is the second
        # generation
        oznaka = (0, 0)
        try:
            s = await self._uzmi()  # inside try: a cancelled turn closes an already taken session in finally
            turns, kraj = istorija(poruke, kontekst, zvuk, ranije)
            await s.posalji({"clientContent": {"turns": turns, "turnComplete": kraj}})
            if zvuk:
                await self._posalji_zvuk(s, u_pcm16k(zvuk))
                self.poslat(z.cid)
            drugi = False
            # The vendor digests the utterance audio before ACTIVITY_END (about 0.3 s per 1 s of audio; 8 s -> 2.26 s),
            # and a silence deadline counted from activityEnd gave a false "tišina vendora". Until a sign that the audio
            # was accepted (voiceActivity ACTIVITY_END, inputTranscription, a reply) the deadline grows with the audio
            # length; after that it is TISINA_S per message
            primljen = not zvuk
            while True:
                rok = TISINA_S if primljen else TISINA_S + PRIJEM_S_PO_S * len(zvuk) / 8000
                try:
                    # vendor silence inside a turn: the same deadline as for OpenAI and the cascade brain; closing the
                    # session (finally) is the cancellation
                    m = await asyncio.wait_for(s.q.get(), rok)
                except TimeoutError:
                    raise RTGreska(f"tišina vendora {round(rok, 1)} s") from None
                if ((m.get("voiceActivity") or {}).get("type") == "ACTIVITY_END" or "toolCall" in m
                        or {"inputTranscription", "modelTurn", "outputTranscription", "turnComplete"}
                        & set(m.get("serverContent") or {})):
                    primljen = True
                t = time.monotonic()
                if "_zatvorena" in m:
                    raise RTGreska(f"gemini veza zatvorena {m['_zatvorena']} {m.get('_razlog')}")
                if "usageMetadata" in m:
                    posl_gen = potrosnja(m["usageMetadata"])
                    usage = saberi(usage, posl_gen)
                    oznaka = (len(z.ceo), len(pozivi))
                if "goAway" in m:
                    await self.ev("rt_greska", kod="goAway", poruka=json.dumps(m["goAway"])[:100])
                zapis = None
                if (tc := m.get("toolCall")) is not None:
                    for f in tc.get("functionCalls", []):
                        pozivi.append(f)
                        r = tools.u_tag(f.get("name", ""), f.get("args") or {})
                        await self.ev("s2s_funkcija", ime=f.get("name"), tag=r[0] if r else None)
                        if r is None:
                            continue
                        if r[1]:
                            na_kraju.append(r[0])
                        else:
                            yield "akcija", r[0] + " ", t
                            if f.get("name") in tools.ZAPIS:
                                zapis = f.get("name")
                if zapis is not None:
                    # After a record call Gemini does not end the turn but speaks its own read-back for 8-10 s (seen in
                    # the raw capture); the strict mode holds that audio and the code read-back waits for the end of the
                    # turn, so the caller sits in silence. The turn therefore ends at the call: the session is closed
                    # (finally) and the code speaks the read-back. usageMetadata arrives only with turnComplete, so the
                    # cost of the turn is an estimate (_ocena), and with no basis for it the measurement fails
                    seq = cur.seq if cur else None
                    await self.ev("s2s_kraj_na_zapisu", seq=seq, funkcija=zapis)
                    # the end of the turn audio is a cut, not the end of speech: the lead is not measured
                    z.oborvan = True
                    usage = await self._ocena(seq, zvuk, bytes(z.ceo), pozivi, usage, oznaka, posl_gen)
                    break
                sc = m.get("serverContent") or {}
                for p in (sc.get("modelTurn") or {}).get("parts", []):
                    if (d := (p.get("inlineData") or {}).get("data")):
                        z.dodaj_zvuk(iz(base64.b64decode(d)), t)
                if (tx := (sc.get("outputTranscription") or {}).get("text")):
                    govor += tx
                    yield "text", tx, t
                if sc.get("turnComplete"):
                    # a record call without speech gets the function response "waiting for confirmation" and model
                    # speech after it; a closing tag (PREBACI, SPAM) has no function response, and the turn ends with
                    # the action
                    if pozivi and not govor.strip() and not na_kraju and not drugi:
                        drugi = True
                        await self.ev("s2s_nastavak", seq=cur.seq if cur else None, funkcije=[f.get("name") for f in pozivi])
                        await s.posalji({"toolResponse": {"functionResponses": [
                            {"id": f.get("id"), "name": f.get("name"),
                             "response": {"result": NASTAVI, "scheduling": "WHEN_IDLE"}} for f in pozivi]}})
                        continue
                    break
            for tag in na_kraju:
                yield "akcija", " " + tag, time.monotonic()
            # the basis of later estimates is only the factual usage of the last generation of the turn (neither an
            # estimate nor the sum of generations)
            if posl_gen is not None:
                self.posl_usage = posl_gen
        finally:
            z.kraj_zvuka(time.monotonic())
            if s is not None:
                self.sesije.discard(s)
                # a cancelled turn: closing the session stops the reply (the protocol has no cancel)
                asyncio.create_task(s.zatvori())
        if usage is not None:
            yield "usage", {**usage, "model": self.model}, time.monotonic()

    async def _ocena(self, seq, zvuk: bytes, izlaz: bytes, pozivi: list[dict], fakt: dict | None = None,
                     oznaka: tuple[int, int] = (0, 0), osnova: dict | None = None) -> dict | None:
        """Estimate the cost of a turn cut off at a record call: the input is the input of the last turn of the call
        that had usage (the history grows, the system part is the same) plus the utterance audio at the measured rate;
        the output is the turn audio delivered by the vendor plus the call text at the measured rate; thinking is the
        same as in the last turn with usage. The field ocena=True and the basis of the estimate go into the usage: the
        counter prints estimated turns separately. If the call has no turn with usage, the event s2s_potrosnja_nema is
        written (a measurement failure, not zero) and None is returned. If factual usage fakt has already arrived within
        the turn (a first generation: BEZ_SNIMANJA without speech, turnComplete, a function response, then a second
        generation with the record call), the fact stays and only the second generation is estimated on top of it: the
        input is the input of the fact (the same context, the utterance audio is already in it), the output is the audio
        and calls after the mark where the fact arrived (oznaka), thinking is the same as in the fact; the basis is
        fakt_deo. fakt is the sum of the generations of the turn that carried usageMetadata (saberi) and osnova is the
        last of them: the estimate is based on the context size of the last generation, not on the sum."""
        if fakt is not None:
            izlaz, pozivi, zvuk = izlaz[oznaka[0]:], pozivi[oznaka[1]:], b""
        p = self.posl_usage if fakt is None else (osnova if osnova is not None else fakt)
        if p is None:
            await self.ev("s2s_potrosnja_nema", seq=seq, vrsta="hod",
                          razlog="turn cut off at a record call, and the call has no turn with usage to estimate from")
            return None
        a_in = round(len(zvuk) / 8000 * OCENA_ULAZ_TOK_S)  # mu-law 8 kHz: 8000 bytes = 1 s
        a_out = round(len(izlaz) / 8000 * OCENA_IZLAZ_TOK_S)
        znakova = sum(len(json.dumps(f.get("args") or {}, ensure_ascii=False)) for f in pozivi)
        t_out = round(znakova * OCENA_POZIV_TOK_ZNAK)
        det = [dict(x) for x in p.get("in_detalji") or []]
        audio_ = next((x for x in det if x.get("modality") == "AUDIO"), None)
        if audio_ is None:
            det.append({"modality": "AUDIO", "tokenCount": a_in})
        else:
            audio_["tokenCount"] = audio_.get("tokenCount", 0) + a_in
        u = {**p, "in": p.get("in", 0) + a_in, "in_detalji": det, "out": a_out + t_out,
             "out_detalji": [{"modality": "AUDIO", "tokenCount": a_out}]}
        u["ukupno"] = u["in"] + u["out"] + u.get("misli", 0) + u.get("alat_ulaz", 0)
        u["ocena"] = True
        u["ocena_osnova"] = {"zvuk_ulaz_ms": len(zvuk) // 8, "zvuk_izlaz_ms": len(izlaz) // 8, "znakova_poziva": znakova,
                             "in_posl": p.get("in", 0), "misli_posl": p.get("misli", 0)}
        if fakt is None:
            return u
        # factual generations of the turn plus the estimate of the last one: the same helper that sums generations
        zbir = saberi(fakt, u)
        zbir["ocena_osnova"] = {**u["ocena_osnova"], "fakt_deo": fakt}
        return zbir

    async def izgovori(self, tekst: str, jezik: str, seq: int | None = None) -> AsyncIterator[tuple[str, Any, float]]:
        """Verbatim speech of a code text, streamed: a separate session without functions and with the instruction
        "izgovori tačno"; ("audio", mu-law 8 kHz) and ("text", transcript chunk) as they arrive, the end of the stream
        is turnComplete. The deadline and the release belong to engine.ZadrzanKoda: Gemini speaks at the pace of speech,
        so holding all the audio until the end of the phrase would leave the caller in silence."""
        iz, usage, s, poslato = Iz24k(), None, None, False
        try:
            s = await Sesija(self.url, self._setup(IZGOVORI, False)).otvori()
            await s.posalji({"clientContent": {"turns": [{"role": "user", "parts": [{"text": tekst}]}],
                                               "turnComplete": True}})
            poslato = True
            while True:
                m = await s.q.get()
                if "_zatvorena" in m:
                    raise RTGreska(f"gemini izgovori: veza zatvorena {m['_zatvorena']}")
                t = time.monotonic()
                sc = m.get("serverContent") or {}
                for p in (sc.get("modelTurn") or {}).get("parts", []):
                    if (d := (p.get("inlineData") or {}).get("data")):
                        yield "audio", iz(base64.b64decode(d)), t
                if (x := (sc.get("outputTranscription") or {}).get("text", "")):
                    yield "text", x, t
                if "usageMetadata" in m:
                    usage = potrosnja(m["usageMetadata"])
                if sc.get("turnComplete"):
                    break
        finally:
            if s is not None:
                await s.zatvori()
            # usage of verbatim speech goes to the call log: it is not part of the turn mozak_kraj
            if usage is not None:
                await self.ev("s2s_potrosnja", seq=seq, vrsta="izgovori", usage={**usage, "model": self.model})
            elif poslato:
                # the request went out but usageMetadata (which comes with turnComplete) did not: the session was closed
                # earlier (deadline, mismatch, cancelled turn, connection failure). The usage is unknown: an event is
                # written and the counter reports a measurement failure, not zero
                await self.ev("s2s_potrosnja_nema", seq=seq, vrsta="izgovori", razlog="usageMetadata nije stigao")
