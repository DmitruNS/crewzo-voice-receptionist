"""OpenAI Realtime: s2s in the strict mode (OpenAIRT) and the half-cascade (OpenAIPolu: their ear and brain with text
replies, our ElevenLabs voice).

The protocol follows the OpenAI documentation (developers.openai.com/api/docs/guides/realtime-conversations,
/realtime-websocket, /api/reference/resources/realtime/client-events and server-events):
- WebSocket `wss://api.openai.com/v1/realtime?model=<id>`, header `Authorization: Bearer <key>`;
- `session.update` (session.type "realtime"): `audio.input.turn_detection: null` ("the client must manually trigger
  model response"): the end of a turn is decided by our own detector; input and output audio is `audio/pcmu` (G.711 mu-law;
  the Realtime documentation gives no sample rate, so it is measured on a live probe by the audio duration);
- a turn is an out-of-band `response.create` with `response.conversation: "none"` and a `response.input` of new items
  (the history as our text, the turn context as system, the caller utterance as a user `input_audio`): the vendor does
  not accumulate the conversation, the history is kept by Poziv; such responses "can be created in parallel".
  `metadata` (up to 16 pairs) is returned in `response.created`; `response_id` is present in all response events;
- response events: `response.output_audio.delta` (delta base64), `response.output_audio_transcript.delta`,
  `response.output_text.delta`, `response.function_call_arguments.done` (name, call_id, arguments), `response.done`
  (response.status completed|cancelled|failed|incomplete, usage), `error` (error.event_id is the client event);
- cancel: `response.cancel` with `response_id` -> `response.done` with status cancelled.
The documentation does not describe the order of audio and transcript deltas: engine.Zadrzan holds the audio until the
whole transcript has been checked.

The s2s actions are function calls (receptionist/tools.py): a "start" tag goes into the turn speech at once, an "end"
tag (PREBACI, SPAM) after the transcript. A function call with no speech in the reply: for "start" tags a second
response with `function_call_output` follows (otherwise the turn stays silent); a closing tag (PREBACI, SPAM) gets no
second response, the turn ends with the action, otherwise the model would speak after the transfer or the hang-up. The
half-cascade writes tags as text, like the cascade brain."""
import asyncio
import base64
import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import websockets

from . import tools, keys, raw_log
from .engine import NasGlas, S2S, UlazZvuka, Dvizhok, Zadrzan

URL = "wss://api.openai.com/v1/realtime"
MODEL = "gpt-realtime-2.1-mini"
GLAS = "marin"
SESIJA_ROK_S = 10.0  # deadline for the answer to session.update
ZATVARANJE_ROK_S = 2.0  # wait for the reader of a closed connection
# vendor silence inside a response: the same deadline as the cascade brain (llm.py, read timeout 5 s); on expiry the
# response is cancelled and the turn speaks the greska phrase, otherwise the turn would hang until the websockets ping
# (20 + 20 s) or a barge-in
TISINA_S = 5.0
# verbatim speech of a code text (read-back, ready phrase): the instruction of an out-of-band response without functions
IZGOVORI = ("Ti si samo glas. Izgovori TAČNO tekst iz poruke korisnika, reč po reč, na jeziku na kome je napisan, bez "
            "ijedne dodate, izostavljene ili promenjene reči, bez pozdrava i komentara. Brojeve izgovori onako kako su "
            "napisani. Ništa drugo ne govoriš.")
# function result for the second response: the booking has not been executed, the calendar changes only after the
# caller's "yes" to the code read-back (the model receives the result "waiting for confirmation")
NASTAVI = ("Zahtev je primljen i čeka potvrdu pozivaoca: ništa još nije upisano, sistem upisuje tek posle njegovog «da». "
           "Sada izgovori pozivaocu svoj odgovor iz ovog koraka, bez ponovnog poziva funkcije.")
ZVUK = {"type": "audio/pcmu"}


class RTGreska(RuntimeError):
    """Vendor refusal within a turn (error, status failed, connection closed): the turn speaks the fallback phrase
    (Poziv greska)."""


def ulaz(poruke: list[dict], kontekst: str, zvuk: bytes, s2s: bool, ranije: str = "") -> list[dict]:
    """response.input of an out-of-band response: the history as our text (for s2s the tags of past turns become a
    system note, tools.bez_oznaka), the caller utterance as its audio (our text when there is no speech), the turn
    context as system at the end (as in the cascade: llm.Mozak.stream). ranije holds earlier parts of the utterance
    whose audio went into a cancelled turn: as text before the audio."""
    items = []
    for i, m in enumerate(poruke):
        uloga, tekst = m["role"], m["content"]
        if i == len(poruke) - 1 and uloga == "user" and zvuk:
            sadrzaj = ([{"type": "input_text", "text": ranije}] if ranije else []) + [
                {"type": "input_audio", "audio": base64.b64encode(zvuk).decode()}]
        elif uloga == "assistant":
            sadrzaj = [{"type": "output_text", "text": tools.bez_oznaka(tekst) if s2s else tekst}]
        else:
            sadrzaj = [{"type": "input_text", "text": tekst}]
        items.append({"type": "message", "role": uloga, "content": sadrzaj})
    items.append({"type": "message", "role": "system", "content": [{"type": "input_text", "text": kontekst}]})
    return items


def potrosnja(u: dict | None) -> dict:
    """usage from response.done -> usage of the turn (tokens by kind) for the mozak_kraj event."""
    u = u or {}
    ui, uo = u.get("input_token_details") or {}, u.get("output_token_details") or {}
    return {"in": u.get("input_tokens", 0), "out": u.get("output_tokens", 0),
            "in_audio": ui.get("audio_tokens", 0), "in_text": ui.get("text_tokens", 0),
            "in_cached": ui.get("cached_tokens", 0),
            # cache by kind: cached text and cached audio are priced differently (OpenAI pricing)
            "in_cached_text": (ui.get("cached_tokens_details") or {}).get("text_tokens", 0),
            "in_cached_audio": (ui.get("cached_tokens_details") or {}).get("audio_tokens", 0),
            "out_audio": uo.get("audio_tokens", 0), "out_text": uo.get("text_tokens", 0)}


def zbir(a: dict | None, b: dict) -> dict:
    return dict(b) if a is None else {k: a.get(k, 0) + b.get(k, 0) for k in b}


_ZATVARANJA: set[asyncio.Task] = set()  # background closings: the reference keeps the task alive until it finishes


async def u_pozadini(korutina):
    """Finish a closing even if the turn waiting for it is cancelled: the task runs under shield, the reference is kept
    in _ZATVARANJA. The waiter gets its cancellation at once and the closing itself continues."""
    t = asyncio.create_task(korutina)
    _ZATVARANJA.add(t)
    t.add_done_callback(_ZATVARANJA.discard)
    await asyncio.shield(t)


async def _zatvori_vezu(ws, citac, po_zahtevu, po_rid):
    if ws is not None:
        try:
            await ws.close()
        except Exception:
            pass
    if citac is not None:
        try:
            await asyncio.wait_for(citac, ZATVARANJE_ROK_S)
        except Exception:
            citac.cancel()
    # the reader has already given every request of this connection "veza_zatvorena": their routes are not needed
    po_rid.clear()
    po_zahtevu.clear()


class Odg:
    """One vendor response: the queue of its events (routed by response_id) and its identifiers."""

    def __init__(self, zid: str):
        self.zid, self.rid = zid, None
        self.q: asyncio.Queue = asyncio.Queue()
        self.gotov = False  # response.done (or a refusal) has arrived
        self.otkazan = False
        self.ws = None  # the connection carrying the response: a cancel goes to the same one, not to a new one


class RTVeza:
    """One Realtime connection per call. The reader distributes events to responses: response.created ties a response to
    its request by metadata.zahtev, after that by response_id; an error is matched by the event_id of the client
    event."""

    def __init__(self, ev, model: str, sesija: dict, url: str = URL):
        self.ev, self.model, self.sesija, self.url = ev, model, sesija, url
        raw_log.putanja()  # a DIAG_SIROVO path outside runs/ is refused before the first call to the vendor
        self.ws = None
        self._citac: asyncio.Task | None = None
        self.po_zahtevu: dict[str, Odg] = {}
        self.po_rid: dict[str, Odg] = {}
        self._sesija_ok: asyncio.Future | None = None
        # one opening at a time: a second turn (or verbatim speech) during an opening waits for its result instead of
        # closing a connection whose session is still being configured (ziva() is False until session.updated)
        self._otvaranje = asyncio.Lock()

    def ziva(self) -> bool:
        """The connection is open, the reader is alive and the session is CONFIGURED (session.updated): a turn on an
        unconfigured session would sound in another format (not pcmu), with the vendor detector and the default
        voice."""
        return (self.ws is not None and self.ws.close_code is None and self._citac is not None and not self._citac.done()
                and self._sesija_ok is not None and self._sesija_ok.done() and not self._sesija_ok.cancelled()
                and self._sesija_ok.exception() is None)

    async def otvori(self):
        """Connection and session; a dead connection is replaced by a new one (the next turn of the call is not
        lost)."""
        async with self._otvaranje:
            if self.ziva():
                return
            await self._otvori()

    async def _otvori(self):
        await self.zatvori()
        self._sesija_ok = asyncio.get_running_loop().create_future()
        # the whole opening is inside try: a turn cancelled during connect or while sending session.update
        # (CancelledError) also closes the connection; otherwise it would stay open and NOT configured
        try:
            self.ws = await websockets.connect(f"{self.url}?model={self.model}",
                                              additional_headers={"Authorization": f"Bearer {keys.get('OPENAI_API_KEY')}"},
                                              max_size=2**24, ping_interval=10)
            # the reader receives the state of ITS OWN connection: closing runs in the background, and by its end the
            # adapter may already hold a new connection with its own session and routes
            self._citac = asyncio.create_task(self._citaj(self.ws, self._sesija_ok, self.po_zahtevu, self.po_rid))
            eid = "sesija-" + uuid.uuid4().hex[:8]
            self._sesija_eid = eid  # set before sending: an error answering session.update is recognized in any order
            raw_log.zapisi("openai", "out", {"type": "session.update", "event_id": eid, "session": self.sesija})
            await self.ws.send(json.dumps({"type": "session.update", "event_id": eid, "session": self.sesija}))
            await asyncio.wait_for(asyncio.shield(self._sesija_ok), SESIJA_ROK_S)
        except BaseException as e:
            # a refusal or timeout of session.update: the connection is closed, and the next turn opens a new one and
            # configures the session
            if not self._sesija_ok.done():
                self._sesija_ok.set_exception(RTGreska(f"session.update: {type(e).__name__}"))
            # mark the exception as retrieved: avoids "Future exception was never retrieved"
            self._sesija_ok.exception()
            await self.zatvori()
            if isinstance(e, TimeoutError):
                raise RTGreska(f"session.update: nema session.updated za {SESIJA_ROK_S} s") from None
            raise

    async def _citaj(self, ws, sesija_ok, po_zahtevu, po_rid):
        # a vendor error before session.updated (invalid_api_key and similar): the reason for closing, not a guess
        pre_sesije = None
        try:
            async for raw in ws:
                m = json.loads(raw)
                raw_log.zapisi("openai", "in", m)
                vrsta = m.get("type", "")
                if vrsta == "session.updated":
                    if not sesija_ok.done():
                        sesija_ok.set_result(m)
                    continue
                if vrsta == "error":
                    err = m.get("error") or {}
                    eid = err.get("event_id")
                    if eid is not None and eid == getattr(self, "_sesija_eid", None) and not sesija_ok.done():
                        sesija_ok.set_exception(RTGreska(f"session.update: {err.get('code')} {err.get('message')}"))
                    elif (o := po_zahtevu.pop(eid, None)) is not None:
                        # the request ended with a refusal: drop it from the routes at once, even if the turn is already
                        # cancelled and nobody reads the queue
                        o.gotov = True
                        o.q.put_nowait(m)
                    # an error outside a response (a cancel of an already finished response and the like): logged, the
                    # turn is untouched
                    else:
                        await self.ev("rt_greska", kod=err.get("code"), poruka=keys.skrij(str(err.get("message")))[:200])
                        if sesija_ok is not None and not sesija_ok.done():
                            pre_sesije = err
                    continue
                if vrsta == "response.created":
                    r = m.get("response") or {}
                    o = po_zahtevu.get((r.get("metadata") or {}).get("zahtev"))
                    if o is None:
                        continue
                    o.rid = r.get("id")
                    po_rid[o.rid] = o
                    if o.otkazan:  # the turn was cancelled before the vendor named the response
                        await self._posalji_otkaz(o)
                    o.q.put_nowait(m)
                    continue
                rid = m.get("response_id") or (m.get("response") or {}).get("id")
                if (o := po_rid.get(rid)) is not None:
                    o.q.put_nowait(m)
                    if vrsta == "response.done":
                        o.gotov = True
                        po_rid.pop(rid, None)
                        po_zahtevu.pop(o.zid, None)
        except websockets.ConnectionClosed:
            pass
        finally:
            kraj = {"type": "veza_zatvorena", "close_code": ws.close_code}
            for o in list(po_zahtevu.values()):
                o.q.put_nowait(kraj)
            if sesija_ok is not None and not sesija_ok.done():
                # the vendor named a reason before closing: it goes into the exception, so the owner reads "does not
                # accept the key" and not "the vendor returned an error" (rt_greska invalid_api_key)
                razlog = "" if pre_sesije is None else keys.skrij(
                    f": {pre_sesije.get('code')} {pre_sesije.get('message')}")[:200]
                sesija_ok.set_exception(RTGreska("veza zatvorena pre session.updated" + razlog))

    async def odgovor(self, response: dict) -> Odg:
        """response.create; the response events go to Odg.q."""
        await self.otvori()
        o = Odg("z" + uuid.uuid4().hex[:12])
        o.ws = self.ws
        self.po_zahtevu[o.zid] = o
        response = {**response, "metadata": {**response.get("metadata", {}), "zahtev": o.zid}}
        try:
            raw_log.zapisi("openai", "out", {"type": "response.create", "event_id": o.zid, "response": response})
            await self.ws.send(json.dumps({"type": "response.create", "event_id": o.zid, "response": response}))
        except BaseException:
            # the turn was cancelled (or the connection dropped) during the send: the request may have gone out, and the
            # caller will neither receive the response nor cancel it, so the cancel happens here: at once if the vendor
            # has already named the response, otherwise by the reader on response.created
            if not o.otkazan:
                o.otkazan = True
                if o.rid is not None and not o.gotov:
                    await self._posalji_otkaz(o)
            raise
        return o

    async def dogadjaji(self, o: Odg):
        """Response events up to response.done; a vendor refusal raises RTGreska."""
        while True:
            try:
                m = await asyncio.wait_for(o.q.get(), TISINA_S)
            except TimeoutError:
                await self.otkazi(o)
                raise RTGreska(f"tišina vendora {TISINA_S} s") from None
            vrsta = m.get("type")
            if vrsta == "error":
                err = m.get("error") or {}
                o.gotov = True
                self.po_zahtevu.pop(o.zid, None)
                raise RTGreska(f"{err.get('code')}: {err.get('message')}")
            if vrsta == "veza_zatvorena":
                o.gotov = True
                raise RTGreska(f"veza zatvorena {m.get('close_code')}")
            yield m
            if vrsta == "response.done":
                return

    async def otkazi(self, o: Odg):
        """The turn was cancelled: a response that is still running is cancelled (response.cancel with response_id)."""
        if o.gotov or o.otkazan:
            return
        o.otkazan = True
        if o.rid is not None:
            await self._posalji_otkaz(o)

    async def _posalji_otkaz(self, o: Odg):
        if o.ws is None:
            return
        try:
            raw_log.zapisi("openai", "out", {"type": "response.cancel", "response_id": o.rid})
            await o.ws.send(json.dumps({"type": "response.cancel", "response_id": o.rid}))
        except websockets.ConnectionClosed:
            pass

    async def zatvori(self):
        """Closing is reliable even when the turn is cancelled: the connection is detached from the adapter at once
        (ziva() is False, the next turn opens a new one), and the closing itself and the wait for the reader run in the
        background under shield: a second cancellation during the closing does not leave an open connection and a live
        reader until the end of the call."""
        ws, citac, po_zahtevu, po_rid = self.ws, self._citac, self.po_zahtevu, self.po_rid
        self.ws, self._citac = None, None
        self.po_zahtevu, self.po_rid = {}, {}
        if ws is None and citac is None:
            return
        await u_pozadini(_zatvori_vezu(ws, citac, po_zahtevu, po_rid))


def _sesija(instrukcije: str, modaliteti: list[str], glas: str, alati_: list[dict] | None) -> dict:
    s = {"type": "realtime", "instructions": instrukcije, "output_modalities": modaliteti,
         "audio": {"input": {"format": ZVUK, "turn_detection": None},
                   "output": {"format": ZVUK, "voice": glas}}}
    if alati_ is not None:
        s["tools"] = alati_
        s["tool_choice"] = "auto"
    return s


def funkcije() -> list[dict]:
    """The action functions (tools.opisi_funkcija) in the Realtime form: type function, name, description,
    parameters."""
    return [{"type": "function", **f} for f in tools.opisi_funkcija()]


class OpenAIRT(S2S):
    """OpenAI Realtime speech-to-speech: their ear, brain and voice; the product rules run in the turn (strict mode of
    engine.S2S)."""
    ime = "openai_rt"

    def __init__(self, k, ev, tekuci, sistem: str, model: str = MODEL, glas: str = GLAS, url: str = URL):
        super().__init__(k, ev, tekuci)
        self.model, self.glas = model, glas
        self.instrukcije = tools.UVOD_S2S + sistem
        self.alati = funkcije()
        self.veza = RTVeza(lambda ime_, **kw: self.ev(ime_, **kw), model,
                           _sesija(self.instrukcije, ["audio"], glas, self.alati), url)

    async def _pripremi(self, jezik: str):
        await self.veza.otvori()

    async def _zatvori(self):
        await self.veza.zatvori()

    async def _odgovor(self, poruke, kontekst, z: Zadrzan):
        zvuk, ranije = self.ulaz_hoda(z.cid)
        cur = self.tekuci()
        await self.ev("s2s_ulaz", seq=cur.seq if cur else None, zvuk_ms=len(zvuk) // 8, model=self.model,
                      **({"ranije": ranije} if ranije else {}))
        osnova = {"conversation": "none", "instructions": self.instrukcije, "tools": self.alati, "tool_choice": "auto",
                  "output_modalities": ["audio"], "metadata": {"cid": z.cid}}
        ulaz_ = ulaz(poruke, kontekst, zvuk, s2s=True, ranije=ranije)
        na_kraju: list[str] = []
        usage = None
        o = await self.veza.odgovor({**osnova, "input": ulaz_})
        if zvuk:
            self.poslat(z.cid)
        govor, pozivi = "", []
        try:
            async for m in self._tok(o, z, pozivi):
                if m[0] == "text":
                    govor += m[1]
                    yield m
                elif m[0] == "tag":
                    tag, kraj = m[1]
                    if kraj:
                        na_kraju.append(tag)
                    else:
                        yield "akcija", tag + " ", m[2]
                else:
                    usage = zbir(usage, m[1])
            # A function call with no speech: for a "start" tag a second response carries the function result, otherwise
            # the turn stays silent; a closing tag (PREBACI, SPAM) ends the turn with the action and there is no second
            # response. A record call (tools.ZAPIS) without speech does not wait for a second response either, as with
            # Gemini: the code speaks the read-back and the booking result (agent: pre_potvrde, ishod koda). Waiting for
            # the speech of a second response was a failure mode: the vendor stayed silent for 5 s, the caller heard the
            # greska phrase "javiće vam se" after 9.8 s of silence, and the booking went on anyway
            zapis = next((p["name"] for p in pozivi if p["name"] in tools.ZAPIS), None)
            if pozivi and not govor.strip() and not na_kraju and zapis is not None:
                await self.ev("s2s_kraj_na_zapisu", seq=cur.seq if cur else None, funkcija=zapis)
            elif pozivi and not govor.strip() and not na_kraju:
                dalje = ulaz_[:-1] + [{"type": "function_call", "call_id": p["call_id"], "name": p["name"],
                                       "arguments": p["arguments"]} for p in pozivi] + \
                        [{"type": "function_call_output", "call_id": p["call_id"], "output": NASTAVI} for p in pozivi] + \
                        ulaz_[-1:]
                await self.ev("s2s_nastavak", seq=cur.seq if cur else None, funkcije=[p["name"] for p in pozivi])
                o = await self.veza.odgovor({**osnova, "tool_choice": "none", "input": dalje})
                async for m in self._tok(o, z, []):
                    if m[0] == "text":
                        yield m
                    elif m[0] == "usage":
                        usage = zbir(usage, m[1])
            for tag in na_kraju:
                yield "akcija", " " + tag, time.monotonic()
        finally:
            await self.veza.otkazi(o)
            z.kraj_zvuka(time.monotonic())
        if usage is not None:
            yield "usage", {**usage, "model": self.model}, time.monotonic()

    async def _tok(self, o: Odg, z: Zadrzan, pozivi: list):
        """Events of one response -> ("text", transcript chunk, t) / ("tag", (tag, at end), t) / ("usage", usage, t);
        the audio goes to the hold z."""
        async for m in self.veza.dogadjaji(o):
            t = time.monotonic()
            vrsta = m.get("type")
            if vrsta == "response.output_audio.delta":
                z.dodaj_zvuk(base64.b64decode(m.get("delta", "")), t)
            elif vrsta == "response.output_audio_transcript.delta":
                if m.get("delta"):
                    yield "text", m["delta"], t
            elif vrsta == "response.function_call_arguments.done":
                pozivi.append(m)
                r = tools.u_tag(m.get("name", ""), m.get("arguments", ""))
                await self.ev("s2s_funkcija", ime=m.get("name"), tag=r[0] if r else None)
                if r is not None:
                    yield "tag", r, t
            elif vrsta == "response.done":
                r = m.get("response") or {}
                status = r.get("status")
                if status == "failed":
                    raise RTGreska(f"failed: {json.dumps(r.get('status_details'), ensure_ascii=False)[:300]}")
                if status != "completed":
                    await self.ev("s2s_odgovor_kraj", status=status,
                                  razlog=(r.get("status_details") or {}).get("reason"))
                yield "usage", potrosnja(r.get("usage")), t

    async def izgovori(self, tekst: str, jezik: str, seq: int | None = None) -> AsyncIterator[tuple[str, Any, float]]:
        """Verbatim speech of a code text with the engine voice, streamed: an out-of-band response without functions;
        ("audio", mu-law) and ("text", transcript delta) as they arrive, ("transkript", final text) from
        output_audio_transcript.done, and the end of the stream is response.done. The deadline and the release belong to
        engine.ZadrzanKoda."""
        o, kraj = None, False
        try:
            o = await self.veza.odgovor({"conversation": "none", "instructions": IZGOVORI, "tools": [],
                                         "tool_choice": "none", "output_modalities": ["audio"],
                                         "metadata": {"cid": "izgovori"},
                                         "input": [{"type": "message", "role": "user",
                                                    "content": [{"type": "input_text", "text": tekst}]}]})
            async for m in self.veza.dogadjaji(o):
                vrsta, t = m.get("type"), time.monotonic()
                if vrsta == "response.output_audio.delta":
                    yield "audio", base64.b64decode(m.get("delta", "")), t
                elif vrsta == "response.output_audio_transcript.delta":
                    if m.get("delta"):
                        yield "text", m["delta"], t
                elif vrsta == "response.output_audio_transcript.done":
                    if m.get("transcript") is not None:
                        yield "transkript", m["transcript"], t
                elif vrsta == "response.done":
                    kraj = True
                    r = m.get("response") or {}
                    # usage of verbatim speech goes to the call log: it is not part of the turn mozak_kraj
                    await self.ev("s2s_potrosnja", seq=seq, vrsta="izgovori", usage={**potrosnja(r.get("usage")),
                                                                            "model": self.model})
                    if r.get("status") != "completed":
                        raise RTGreska(f"izgovori: {r.get('status')}")
        finally:
            if o is not None:
                await self.veza.otkazi(o)
                if not kraj and not o.gotov:
                    # the stream was closed before response.done (mismatch, deadline, cancelled turn): the vendor ends a
                    # cancelled response with a response.done carrying its usage; it is read to the end in the
                    # background and neither the caller nor our voice waits for it
                    t = asyncio.create_task(self._docitaj_izgovori(o, seq))
                    _ZATVARANJA.add(t)
                    t.add_done_callback(_ZATVARANJA.discard)

    async def _docitaj_izgovori(self, o: Odg, seq: int | None = None):
        """Usage of cancelled verbatim speech, taken from the facts: the response.done of the cancelled response (status
        cancelled, usage) goes to the log as s2s_potrosnja; if it does not arrive within TISINA_S, or the vendor reports
        an error, or the connection ends, an s2s_potrosnja_nema event with the reason is written (the cost counter
        reports a measurement failure, not zero)."""
        try:
            async with asyncio.timeout(TISINA_S):
                while True:
                    m = await o.q.get()
                    vrsta = m.get("type")
                    if vrsta == "response.done":
                        r = m.get("response") or {}
                        await self.ev("s2s_potrosnja", seq=seq, vrsta="izgovori", status=r.get("status"),
                                      usage={**potrosnja(r.get("usage")), "model": self.model})
                        return
                    if vrsta in ("error", "veza_zatvorena"):
                        await self.ev("s2s_potrosnja_nema", seq=seq, vrsta="izgovori", razlog=vrsta)
                        return
        except TimeoutError:
            await self.ev("s2s_potrosnja_nema", seq=seq, vrsta="izgovori", razlog=f"response.done nije stigao {TISINA_S} s")


class OpenAIPolu(UlazZvuka, NasGlas, Dvizhok):
    """OpenAI half-cascade: their ear and brain (a text reply, output_modalities ["text"]), our ElevenLabs voice. Tags
    are written as text, like the cascade brain (the rules of profile.sistem() without the function preface)."""
    ime = "openai_polu"

    def __init__(self, k, ev, tekuci, sistem: str, model: str = MODEL, url: str = URL):
        super().__init__(k, ev, tekuci)
        self.glasovi = {}
        self._ulaz_init()
        self.model, self.instrukcije = model, sistem
        self.veza = RTVeza(lambda ime_, **kw: self.ev(ime_, **kw), model, _sesija(sistem, ["text"], GLAS, None), url)

    async def pripremi(self, jezik: str):
        await self.nas_glas(jezik)
        await self.veza.otvori()

    async def izlaz(self, jezik: str):
        return await self.nas_glas(jezik)

    async def govor(self, poruke, kontekst, cid=None):
        zvuk, ranije = self.ulaz_hoda(cid)
        cur = self.tekuci()
        await self.ev("s2s_ulaz", seq=cur.seq if cur else None, zvuk_ms=len(zvuk) // 8, model=self.model,
                      **({"ranije": ranije} if ranije else {}))
        o = await self.veza.odgovor({"conversation": "none", "instructions": self.instrukcije,
                                     "output_modalities": ["text"], "metadata": {"cid": cid or ""},
                                     "input": ulaz(poruke, kontekst, zvuk, s2s=False, ranije=ranije)})
        if zvuk:
            self.poslat(cid)
        usage = None
        try:
            async for m in self.veza.dogadjaji(o):
                t = time.monotonic()
                vrsta = m.get("type")
                if vrsta == "response.output_text.delta" and m.get("delta"):
                    yield "text", m["delta"], t
                elif vrsta == "response.done":
                    r = m.get("response") or {}
                    if r.get("status") == "failed":
                        raise RTGreska(f"failed: {json.dumps(r.get('status_details'), ensure_ascii=False)[:300]}")
                    usage = potrosnja(r.get("usage"))
        finally:
            await self.veza.otkazi(o)
        if usage is not None:
            yield "usage", {**usage, "model": self.model}, time.monotonic()

    async def zatvori(self) -> int:
        await self.veza.zatvori()
        return await self._zatvori_glasove()
