"""OpenAI Realtime adapter against a local protocol server (websockets.serve), driven by the events described in the
OpenAI documentation (realtime-conversations, client-events, server-events). No vendor network.
Run: .venv/bin/python -m tests.openai_realtime (exit code 1 on failure)."""
import asyncio
import base64
import dataclasses
import json
import os
import sys

os.environ["SEKRETAR_BEZ_MREZE"] = "1"
os.environ["OPENAI_API_KEY"] = "test-kljuc"  # keys.get prefers the environment over the file: the real key is never read

import websockets

from receptionist import agent, engine, openai_realtime, phrase_cache
from receptionist.config import KONFIGI
from tests.call_flow import LazniNasGlas, poziv_ceo

bad = 0
GOVOR, TISINA = b"\x10" * 160, b"\xff" * 160  # caller frames of 20 ms (speech and silence according to the VAD decision of the test)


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


class Server:
    """Fake Realtime server: session.update -> session.updated; for every response.create it sends the events from
    scenarij(n, zahtev) (n is the response number from 0) with a response_id; response.cancel -> response.done cancelled."""

    def __init__(self, scenarij, stani_posle=None, sesija=None):
        # sesija: what to answer to session.update by connection number: "ok", "error" (refusal by event_id) or "nema"
        self.scenarij, self.stani_posle, self.sesija = scenarij, stani_posle, sesija or []
        self.primljeno, self.zaglavlja, self.n, self.veze = [], [], 0, 0
        self.stani = asyncio.Event()
        self.otkazani = set()
        self.otkaz_usage = None  # usage in the response.done of a cancelled response (per the documentation usage is billing and done always arrives)

    async def __aenter__(self):
        self.srv = await websockets.serve(self.obradi, "127.0.0.1", 0)
        self.url = f"ws://127.0.0.1:{self.srv.sockets[0].getsockname()[1]}/v1/realtime"
        return self

    async def __aexit__(self, *a):
        self.srv.close()
        await self.srv.wait_closed()

    def poslati(self, vrsta):
        return [m for m in self.primljeno if m.get("type") == vrsta]

    async def obradi(self, ws):
        self.veze += 1
        ses = {"zatvorena": False}
        self.zatvorene = getattr(self, "zatvorene", [])
        self.zatvorene.append(ses)
        self.zaglavlja.append({k.lower(): v for k, v in ws.request.headers.raw_items()})
        self.putanja = ws.request.path
        async for raw in ws:
            m = json.loads(raw)
            self.primljeno.append(m)
            if m["type"] == "session.update":
                mod = self.sesija[self.veze - 1] if self.veze - 1 < len(self.sesija) else "ok"
                if mod == "ok":
                    await ws.send(json.dumps({"type": "session.updated", "session": m["session"]}))
                elif mod == "kasni":  # the session is configured slowly: session.updated after 0.2 s
                    await asyncio.sleep(0.2)
                    self.posle_sesije = len(self.primljeno)
                    await ws.send(json.dumps({"type": "session.updated", "session": m["session"]}))
                elif mod == "kljuc":  # like live OpenAI on a revoked key: an error without event_id and a close before session.updated
                    await ws.send(json.dumps({"type": "error", "error": {
                        "type": "invalid_request_error", "code": "invalid_api_key", "event_id": None,
                        "message": "Incorrect API key provided: sk-proj-****...0000. You can find your API key at x."}}))
                    await ws.close()
                    break
                elif mod == "error":
                    await ws.send(json.dumps({"type": "error", "error": {"type": "invalid_request_error", "code": "x",
                                                                          "message": "bad session",
                                                                          "event_id": m["event_id"]}}))
            elif m["type"] == "response.create":
                n, self.n = self.n, self.n + 1
                asyncio.create_task(self.odgovori(ws, n, m))
            elif m["type"] == "response.cancel":
                self.otkazani.add(m.get("response_id"))
        ses["zatvorena"] = True

    async def odgovori(self, ws, n, zahtev):
        rid = f"resp_{n}"
        for e in self.scenarij(n, zahtev):
            if isinstance(e, float):  # vendor pause, seconds
                await asyncio.sleep(e)
                continue
            if e == "STANI":
                await self.stani.wait()
                if rid in self.otkazani:
                    await ws.send(json.dumps({"type": "response.done", "response": {
                        "id": rid, "status": "cancelled", **({"usage": self.otkaz_usage} if self.otkaz_usage else {})}}))
                    return
                continue
            if e == "ZATVORI":
                await ws.close()
                return
            if e.get("type") == "error":
                e = {**e, "error": {**e["error"], "event_id": zahtev["event_id"]}}
            elif e["type"] == "response.created":
                e = {**e, "response": {"id": rid, "status": "in_progress",
                                       "metadata": zahtev["response"].get("metadata")}}
            elif e["type"] == "response.done":
                e = {**e, "response": {"id": rid, **e.get("response", {})}}
            else:
                e = {**e, "response_id": rid}
            await ws.send(json.dumps(e))
            await asyncio.sleep(0.005)


def zvuk(b):
    return {"type": "response.output_audio.delta", "delta": base64.b64encode(b).decode(), "item_id": "i1"}


def tr(t):
    return {"type": "response.output_audio_transcript.delta", "delta": t, "item_id": "i1"}


def poziv_f(name, args, call_id="call_1"):
    return {"type": "response.function_call_arguments.done", "name": name, "call_id": call_id,
            "arguments": json.dumps(args, ensure_ascii=False), "item_id": "f1"}


KRAJ = {"type": "response.done", "response": {"status": "completed", "usage": {
    "input_tokens": 900, "output_tokens": 120, "input_token_details": {"audio_tokens": 50, "text_tokens": 850,
                                                                      "cached_tokens": 800,
                                                                      "cached_tokens_details": {"text_tokens": 780,
                                                                                                "audio_tokens": 20}},
    "output_token_details": {"audio_tokens": 100, "text_tokens": 20}}}}
CREATED = {"type": "response.created"}
M = b"\x55" * 160


def rt_poziv(url, kod_glas="dvizhok"):
    """The real Poziv (call_flow.poziv_ceo) on OpenAIRT against the fake server; our own voice runs without a network."""
    p = poziv_ceo("K9P", None)
    p.k = dataclasses.replace(KONFIGI["K9P"], s2s_kod_glas=kod_glas)
    d = p.dvizhok = openai_realtime.OpenAIRT(p.k, lambda ime_, **kw: p.ev(ime_, **kw), lambda: p.cur, "PRAVILA TESTA",
                                       url=url)
    d.nas = LazniNasGlas()

    async def nas_glas(jezik):
        return d.nas
    d.nas_glas = nas_glas
    p._glas = lambda jezik: agent.Poziv._glas(p, jezik)
    return p, d


async def hod(p, d, user, seq=1, zvuk_pozivaoca=None, tekstovi=None):
    """A whole turn: caller audio into the engine buffer, the turn start mark, _odgovor, and waiting for the s2s output."""
    for fr, g in zvuk_pozivaoca or []:
        d.zvuk_pozivaoca(fr, g)
    o = agent.Odgovor(seq, user)
    d.oznaci(o.cid, tekstovi)
    p.cur = o
    await asyncio.wait_for(p._odgovor(o), 5)
    for z in list(getattr(d, "konteksti", {}).values()):
        if z.zadatak is not None:
            await asyncio.wait_for(z.zadatak, 5)
    for _ in range(20):
        await asyncio.sleep(0)
    return o


async def sesija_i_hod():
    def sc(n, z):
        # audio before the transcript (the documentation does not define the order): the caller does not hear it until the check
        return [CREATED, zvuk(M), zvuk(M), tr("Pregled "), tr("košta "), tr("tri hiljade dinara."), zvuk(M),
                {"type": "response.output_audio.done"}, KRAJ]
    async with Server(sc) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        su = s.poslati("session.update")
        ses = su[0]["session"] if su else {}
        proveri("rt: connection: model in the URL, the key in a Bearer header",
                s.putanja.endswith("?model=" + openai_realtime.MODEL)
                and s.zaglavlja[0].get("authorization") == "Bearer test-kljuc", f"{s.putanja} {list(s.zaglavlja[0])}")
        proveri("rt: session.update: our own end-of-turn detector (turn_detection null), mu-law both ways, audio",
                ses.get("type") == "realtime" and ses["audio"]["input"]["turn_detection"] is None
                and ses["audio"]["input"]["format"] == {"type": "audio/pcmu"}
                and ses["audio"]["output"]["format"] == {"type": "audio/pcmu"} and ses["output_modalities"] == ["audio"],
                json.dumps(ses, ensure_ascii=False)[:300])
        proveri("rt: action functions: all six from alati, the rules with the function preface",
                sorted(t["name"] for t in ses.get("tools", [])) == sorted(openai_realtime.tools.ALATI)
                and all(t["type"] == "function" for t in ses["tools"])
                and ses["instructions"].startswith(openai_realtime.tools.UVOD_S2S) and ses["instructions"].endswith("PRAVILA TESTA"),
                "")
        p.history = [{"role": "user", "content": "(poziv je primljen)"},
                     {"role": "assistant", "content": "[ZAKAZI|Ana|0641234567|subota 10:00|dr X|pregled] Zakazano."}]
        zv = [(TISINA, False)] * 40 + [(GOVOR, True)] * 10 + [(TISINA, False)] * 5
        o = await hod(p, d, "Koliko košta pregled?", zvuk_pozivaoca=zv)
        rc = s.poslati("response.create")
        r = rc[0]["response"] if rc else {}
        ul = r.get("input", [])
        proveri("rt: a turn is an out-of-band response (conversation none) with the turn metadata and functions",
                r.get("conversation") == "none" and r.get("metadata", {}).get("cid") == o.cid
                and r.get("tool_choice") == "auto" and len(r.get("tools", [])) == 6, json.dumps(r)[:200])
        poslednji = ul[-2]["content"][0] if len(ul) >= 2 else {}
        audio_ = base64.b64decode(poslednji.get("audio", "")) if poslednji.get("type") == "input_audio" else b""
        proveri("rt: caller utterance: its audio; leading silence trimmed to 500 ms before speech",
                ul[-2]["role"] == "user" and audio_ == TISINA * 25 + GOVOR * 10 + TISINA * 5,
                f"{poslednji.get('type')} {len(audio_)}")
        proveri("rt: turn context: system at the end, history as our text, the tag of the previous turn as a system note",
                ul[-1]["role"] == "system" and ul[-1]["content"][0]["type"] == "input_text"
                and ul[0]["content"][0] == {"type": "input_text", "text": "(poziv je primljen)"}
                and ul[1]["content"][0]["type"] == "output_text" and "[ZAKAZI" not in ul[1]["content"][0]["text"]
                and "(sistem: izvršena funkcija zakazi" in ul[1]["content"][0]["text"], json.dumps(ul[:2], ensure_ascii=False))
        pusten = [kw for e, kw in p.dogadjaji if e == "s2s_pusten"]
        proveri("rt: model audio is held until the check and released whole after the transcript is approved",
                o.audio == [M, M, M] and pusten and pusten[0]["nacin"] == "model", f"{len(o.audio)} {pusten}")
        mk = [kw for e, kw in p.dogadjaji if e == "mozak_kraj"]
        proveri("rt: turn usage per token kind in mozak_kraj",
                mk and mk[0]["usage"] == {"in": 900, "out": 120, "in_audio": 50, "in_text": 850, "in_cached": 800,
                                          "in_cached_text": 780, "in_cached_audio": 20, "out_audio": 100, "out_text": 20, "model": openai_realtime.MODEL}, str(mk))
        proveri("rt: history holds the transcript that was spoken", p.history[-1]["content"] == "Pregled košta tri hiljade dinara.",
                str(p.history[-1:]))
        # committing the turn removed the audio of its utterance: the next turn without new speech goes as text
        p._skini_segmente(o)
        proveri("rt: a committed turn removed its audio from the engine", d.ulaz == [] and d.ulaz_hoda("nema") == (b"", ""),
                str(len(d.ulaz)))
        await d.zatvori()


async def funkcije():
    # 1. a function call "at the start" without speech (not a booking): a second response with the function result (tool_choice none), its speech
    # goes after the tag
    def sc(n, z):
        if n == 0:
            return [CREATED, poziv_f("bez_snimanja", {}), KRAJ]
        return [CREATED, zvuk(M), tr("U redu, ne snimam."), KRAJ]
    async with Server(sc) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        o = await hod(p, d, "Ne želim da se razgovor snima.")
        rc = [m for m in s.poslati("response.create") if m["response"].get("instructions") != openai_realtime.IZGOVORI]
        drugi = rc[1]["response"] if len(rc) > 1 else {}
        vrste = [x.get("type") for x in drugi.get("input", [])]
        proveri("rt: a function call without speech (not a booking): a second response with function_call and function_call_output, no functions",
                len(rc) == 2 and drugi.get("tool_choice") == "none" and "function_call" in vrste
                and "function_call_output" in vrste and drugi["input"][-1]["role"] == "system"
                and [x["output"] for x in drugi["input"] if x["type"] == "function_call_output"] == [openai_realtime.NASTAVI]
                and "ništa još nije upisano" in openai_realtime.NASTAVI,
                f"{len(rc)} {vrste} {drugi.get('tool_choice')}")
        proveri("rt: the function call tag is in the turn speech, the speech of the second response follows it",
                o.text.startswith("[BEZ_SNIMANJA]") and "U redu, ne snimam." in o.text, o.text)
        await d.zatvori()

    # 1b. a booking call without speech: there is no second response (the vendor stayed silent for 5 s on a second response and the caller
    # heard the greska phrase); the turn ends at the call and the code speaks the readback as verbatim speech (IZGOVORI)
    zk = {"ime_prezime": "Ana Petrović", "telefon": "0641234567", "termin": "subota 10:00", "lekar": "dr Marković",
          "razlog": "pregled"}
    tag_zk = "[ZAKAZI|Ana Petrović|0641234567|subota 10:00|dr Marković|pregled]"

    def sc1b(n, z):
        if n == 0:
            return [CREATED, poziv_f("zakazi", zk), KRAJ]
        return [CREATED, zvuk(M), tr("Ovo ne sme da se čuje."), KRAJ]
    async with Server(sc1b) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        o = await hod(p, d, "Ana Petrović, 0641234567, subota u deset kod dr Markovića, pregled.")
        rc = [m for m in s.poslati("response.create") if m["response"].get("instructions") != openai_realtime.IZGOVORI]
        izg = [m for m in s.poslati("response.create") if m["response"].get("instructions") == openai_realtime.IZGOVORI]
        kraj = [kw for e, kw in p.dogadjaji if e == "s2s_kraj_na_zapisu"]
        proveri("rt: a booking call without speech: no second model response, the turn ends at the call, the code speaks the readback",
                len(rc) == 1 and not [e for e, _ in p.dogadjaji if e == "s2s_nastavak"]
                and [k.get("funkcija") for k in kraj] == ["zakazi"] and o.text.startswith(tag_zk)
                and "Ovo ne sme" not in o.text and izg and o.sverka and o.sverka[0] == tag_zk,
                f"{len(rc)} {len(izg)} {kraj} {o.text!r} {o.sverka}")
        await d.zatvori()

    # 2. a closing tag (PREBACI) without speech: no second model response; the code says the ready "connecting you"
    # phrase as verbatim speech (agent._zavrsni_kodom), the turn is spoken and ends with the action
    def sc2(n, z):
        return [CREATED, poziv_f("prebaci", {}), KRAJ]
    async with Server(sc2) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        akcije = []

        async def akcija(tag, o):
            akcije.append(tag)
        p._akcija = akcija
        o = await hod(p, d, "Hitno mi je, boli me jako.")
        rc = [m for m in s.poslati("response.create") if m["response"].get("instructions") != openai_realtime.IZGOVORI]
        izg = [m for m in s.poslati("response.create") if m["response"].get("instructions") == openai_realtime.IZGOVORI]
        fraza = phrase_cache.tekst("povezujem", "sr")
        proveri("rt: a closing tag without speech: no second model response, the code says the povezujem phrase, the "
                "turn ends with the handoff action",
                len(rc) == 1 and len(izg) == 1 and fraza in json.dumps(izg, ensure_ascii=False)
                and o.text.strip() == "[PREBACI]" and akcije == ["[PREBACI]"],
                f"{len(rc)} {len(izg)} {o.text!r} {akcije}")
        await d.zatvori()

    # 3. speech plus a closing tag: the tag goes to the end of the turn speech (PRAVILA: PREBACI at the end), no second response
    def sc3(n, z):
        return [CREATED, poziv_f("prebaci", {}), zvuk(M), tr("Odmah vas povezujem sa dežurnim lekarom."), KRAJ]
    async with Server(sc3) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        akcije = []

        async def akcija3(tag, o):
            akcije.append(tag)
        p._akcija = akcija3
        o = await hod(p, d, "Hitno mi je.")
        proveri("rt: speech plus a closing tag: the tag is at the end of the turn speech and executed, no second response",
                o.text.endswith("[PREBACI]") and o.text.startswith("Odmah vas povezujem") and akcije == ["[PREBACI]"]
                and len(s.poslati("response.create")) == 1, f"{o.text!r} {akcije}")
        await d.zatvori()


async def otkaz_i_greske():
    # a cancelled turn: the vendor response is cancelled with response.cancel and its response_id, the model audio is not played
    def sc(n, z):
        return [CREATED, zvuk(M), tr("Pregled "), "STANI", tr("košta."), KRAJ]
    async with Server(sc) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        o = agent.Odgovor(1, "Koliko košta?")
        d.oznaci(o.cid)
        p.cur = o
        zad = asyncio.create_task(p._odgovor(o))
        for _ in range(200):
            if s.poslati("response.create") and any(e == "llm_prvi" for e, _ in p.dogadjaji):
                break
            await asyncio.sleep(0.01)
        zad.cancel()
        try:
            await zad
        except asyncio.CancelledError:
            pass
        for _ in range(100):
            if s.poslati("response.cancel"):
                break
            await asyncio.sleep(0.01)
        s.stani.set()
        await asyncio.sleep(0.05)
        proveri("rt: a cancelled turn: response.cancel with the response id, no model audio",
                [m.get("response_id") for m in s.poslati("response.cancel")] == ["resp_0"] and M not in o.audio,
                f"{s.poslati('response.cancel')} {len(o.audio)}")
        await d.zatvori()

    # a vendor refusal (error with the request event_id): a fallback phrase, the call is not lost
    def sc2(n, z):
        return [{"type": "error", "error": {"type": "invalid_request_error", "code": "x", "message": "los zahtev"}}]
    async with Server(sc2) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        try:
            await hod(p, d, "Halo?")
        except TimeoutError:
            pass  # the turn hung on the vendor error: the check below fails by name instead of crashing the suite
        gr = [kw for e, kw in p.dogadjaji if e == "greska"]
        proveri("rt: vendor error by the request event_id: phrase greska_hod (first failure in a row)", p.zamene == ["greska_hod"] and gr
                and "los zahtev" in gr[0]["err"], f"{p.zamene} {gr}")
        await d.zatvori()

    # status failed is also a turn failure
    def sc3(n, z):
        return [CREATED, {"type": "response.done", "response": {"status": "failed",
                                                               "status_details": {"type": "failed"}}}]
    async with Server(sc3) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        await hod(p, d, "Halo?")
        proveri("rt: response.done failed: phrase greska_hod (first failure in a row)", p.zamene == ["greska_hod"], str(p.zamene))
        await d.zatvori()

    # the vendor closed the connection mid-response: the turn gives greska, the next turn of the call opens a new connection
    def sc4(n, z):
        if n == 0:
            return [CREATED, zvuk(M), "ZATVORI"]
        return [CREATED, zvuk(M), tr("Izvolite."), KRAJ]
    async with Server(sc4) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        await hod(p, d, "Halo?")
        prvi = list(p.zamene)
        o2 = await hod(p, d, "Halo, čujete li me?", seq=2)
        proveri("rt: a dropped connection gives greska_hod, the next turn runs on a new connection",
                prvi == ["greska_hod"] and s.veze == 2 and o2.audio == [M], f"{prvi} {s.veze} {len(o2.audio)}")
        await d.zatvori()


async def s2s_step3_checks():
    """session.update refusal and deadline, vendor silence within a turn, cancellation before response.created."""
    # 1. session.update refusal: the connection is closed, no turn runs on an unconfigured session; the next turn opens a new connection
    async with Server(lambda n, z: [CREATED, zvuk(M), tr("Izvolite."), KRAJ], sesija=["error", "ok"]) as s:
        p, d = rt_poziv(s.url)
        try:
            await d.pripremi("sr")
            greska = None
        except openai_realtime.RTGreska as e:
            greska = str(e)
        await dok(lambda: s.zatvorene and s.zatvorene[0]["zatvorena"])
        proveri("session: session.update refusal: preparation fails, the connection is closed, not alive",
                greska and "bad session" in greska and not d.veza.ziva() and s.zatvorene[0]["zatvorena"]
                and not s.poslati("response.create"), f"{greska} {d.veza.ziva()} {s.zatvorene}")
        o = await hod(p, d, "Halo?")
        su = s.poslati("session.update")
        proveri("session: the next turn uses a new connection with a configured session, the model audio is spoken",
                s.veze == 2 and len(su) == 2 and o.audio == [M] and len(s.poslati("response.create")) == 1,
                f"{s.veze} {len(su)} {len(o.audio)}")
        await d.zatvori()
    # 1c. two turns during session setup: one connection, both responses come after session.updated
    async with Server(lambda n, z: [CREATED, KRAJ], sesija=["kasni"]) as s:
        p, d = rt_poziv(s.url)
        rez = await asyncio.gather(d.veza.odgovor({"conversation": "none", "input": []}),
                                   d.veza.odgovor({"conversation": "none", "input": []}), return_exceptions=True)
        await asyncio.sleep(0.1)
        rc = [i for i, m in enumerate(s.primljeno) if m["type"] == "response.create"]
        proveri("session: opening during session setup: one connection, requests after session.updated",
                not any(isinstance(x, BaseException) for x in rez) and s.veze == 1 and len(rc) == 2
                and min(rc) >= getattr(s, "posle_sesije", 99) and d.veza.ziva(),
                f"{[type(x).__name__ for x in rez]} {s.veze} {rc} {getattr(s, 'posle_sesije', None)}")
        await d.zatvori()
    # 1d. the turn is cancelled while session.update is being sent: the connection is closed, the next turn opens a new
    # connection with session setup, with no "Future exception was never retrieved"
    async with Server(lambda n, z: [CREATED, zvuk(M), tr("Izvolite."), KRAJ]) as s:
        p, d = rt_poziv(s.url)
        pravi_connect, kocnica, u_slanju = openai_realtime.websockets.connect, asyncio.Event(), asyncio.Event()

        async def connect(*a, **kw):
            ws = await pravi_connect(*a, **kw)
            pravi_send = ws.send

            async def send(poruka):
                if '"session.update"' in poruka and not kocnica.is_set():
                    u_slanju.set()
                    await kocnica.wait()  # sending session.update "hangs", the turn is cancelled inside it
                await pravi_send(poruka)
            ws.send = send
            return ws
        loop = asyncio.get_running_loop()
        izuzeci = []
        stari_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _petlja, c: izuzeci.append(c.get("message")))
        openai_realtime.websockets.connect = connect
        try:
            zad = asyncio.create_task(d.veza.otvori())
            await asyncio.wait_for(u_slanju.wait(), 2)
            zad.cancel()
            try:
                await zad
            except asyncio.CancelledError:
                pass
            kocnica.set()
            await asyncio.sleep(0.1)
            otvorena_posle_otkaza = d.veza.ws is not None
            o = await hod(p, d, "Halo?")
            await dok(lambda: s.zatvorene[0]["zatvorena"])
            import gc
            gc.collect()
            await asyncio.sleep(0)
        finally:
            openai_realtime.websockets.connect = pravi_connect
            loop.set_exception_handler(stari_handler)
        vrste = [m["type"] for m in s.primljeno]
        proveri("session: a turn cancelled while session.update is being sent: the connection is closed, the next turn is on a new configured one",
                not otvorena_posle_otkaza and s.zatvorene[0]["zatvorena"] and s.veze == 2
                and vrste.index("session.update") < vrste.index("response.create") and o.audio == [M]
                and not [x for x in izuzeci if "never retrieved" in str(x)],
                f"{otvorena_posle_otkaza} {s.veze} {vrste} {izuzeci}")
        await d.zatvori()
    # 1e. a double cancel: the turn is cancelled while session.update is being sent, the second cancel arrives during the connection close
    # (ws.close hangs). The connection stays open, the reader is alive, the session is not configured; the next turn must open a
    # new connection with session setup (only the session check in ziva() guards this)
    async with Server(lambda n, z: [CREATED, zvuk(M), tr("Izvolite."), KRAJ]) as s:
        p, d = rt_poziv(s.url)
        pravi_connect = openai_realtime.websockets.connect
        kocnica, u_slanju, kocnica_z, u_zatvaranju = asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def connect(*a, **kw):
            ws = await pravi_connect(*a, **kw)
            pravi_send, pravi_close = ws.send, ws.close

            async def send(poruka):
                if '"session.update"' in poruka and not kocnica.is_set():
                    u_slanju.set()
                    await kocnica.wait()
                await pravi_send(poruka)

            async def close(*x, **y):
                if not kocnica_z.is_set():
                    u_zatvaranju.set()
                    await kocnica_z.wait()  # the close "hangs", the second cancel arrives inside it
                await pravi_close(*x, **y)
            ws.send, ws.close = send, close
            return ws
        loop = asyncio.get_running_loop()
        izuzeci = []
        stari_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _petlja, c: izuzeci.append(c.get("message")))
        openai_realtime.websockets.connect = connect
        try:
            zad = asyncio.create_task(d.veza.otvori())
            await asyncio.wait_for(u_slanju.wait(), 2)
            zad.cancel()
            await asyncio.wait_for(u_zatvaranju.wait(), 2)
            zad.cancel()
            try:
                await zad
            except asyncio.CancelledError:
                pass
            kocnica.set()
            kocnica_z.set()
            await asyncio.sleep(0.1)
            ziva_posle = d.veza.ziva()
            o = await hod(p, d, "Halo?")
            await dok(lambda: s.zatvorene[0]["zatvorena"])
            import gc
            gc.collect()
            await asyncio.sleep(0)
        finally:
            openai_realtime.websockets.connect = pravi_connect
            loop.set_exception_handler(stari_handler)
        vrste = [m["type"] for m in s.primljeno]
        proveri("session: a double cancel (the second during the close): the connection is not alive, the next turn is on a new and "
                "configured one, the old one is closed",
                not ziva_posle and s.veze == 2 and s.zatvorene[0]["zatvorena"]
                and vrste.index("session.update") < vrste.index("response.create") and o.audio == [M]
                and not [x for x in izuzeci if "never retrieved" in str(x)],
                f"{ziva_posle} {s.veze} {vrste} {s.zatvorene} {izuzeci}")
        await d.zatvori()
    # 1f. the vendor refused the key with an error without event_id and closed the connection before session.updated:
    # the vendor reason is in the preparation exception, and the owner banner says the key is refused, without the key or its mask
    async with Server(lambda n, z: [], sesija=["kljuc"]) as s:
        p, d = rt_poziv(s.url)
        try:
            await d.pripremi("sr")
            greska = None
        except openai_realtime.RTGreska as e:
            greska = f"RTGreska: {e}"
        from receptionist import call_bridge
        razlog = call_bridge.razlog_recima(greska or "")
        proveri("session: key refusal before session.updated: the vendor reason (invalid_api_key) is in the exception, the banner says the key is "
                "refused, no key mask",
                greska is not None and "invalid_api_key" in greska and razlog.startswith("the vendor does not accept the key")
                and "sk-proj" not in greska and "****" not in greska and not d.veza.ziva(), f"{greska} | {razlog}")
        await d.zatvori()
    # 1g. the session.update deadline: the same
    stari = openai_realtime.SESIJA_ROK_S
    openai_realtime.SESIJA_ROK_S = 0.2
    try:
        async with Server(lambda n, z: [], sesija=["nema"]) as s:
            p, d = rt_poziv(s.url)
            try:
                await d.veza.otvori()
                greska = None
            except openai_realtime.RTGreska as e:
                greska = str(e)
            await dok(lambda: s.zatvorene and s.zatvorene[0]["zatvorena"])
            proveri("session: no answer to session.update in time: refusal, the connection is closed",
                    greska and "session.updated" in greska and not d.veza.ziva() and s.zatvorene[0]["zatvorena"],
                    f"{greska} {s.zatvorene}")
            await d.zatvori()
    finally:
        openai_realtime.SESIJA_ROK_S = stari
    # 2. vendor silence inside a response: at the deadline the response is cancelled, the turn gives the greska phrase
    stari = openai_realtime.TISINA_S
    openai_realtime.TISINA_S = 0.2
    try:
        async with Server(lambda n, z: [CREATED, zvuk(M), "STANI"]) as s:
            p, d = rt_poziv(s.url)
            await d.pripremi("sr")
            try:
                await hod(p, d, "Halo?")
            except TimeoutError:
                pass  # the turn hung: the check below fails by name
            await asyncio.sleep(0.05)
            proveri("session: vendor silence beyond the deadline: response.cancel and phrase greska_hod (first failure in a row), no model audio",
                    p.zamene == ["greska_hod"] and [m.get("response_id") for m in s.poslati("response.cancel")] == ["resp_0"]
                    and any("tišina" in kw.get("err", "") for e, kw in p.dogadjaji if e == "greska"),
                    f"{p.zamene} {s.poslati('response.cancel')}")
            s.stani.set()
            await d.zatvori()
    finally:
        openai_realtime.TISINA_S = stari
    # 3. the turn is cancelled before response.created, then the vendor refuses the request: the request route is not left until the end of the call
    async with Server(lambda n, z: ["STANI", {"type": "error", "error": {"type": "x", "code": "y", "message": "z"}}]) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        o = await d.veza.odgovor({"conversation": "none", "input": []})
        await d.veza.otkazi(o)
        s.stani.set()
        await asyncio.sleep(0.1)
        proveri("session: a request cancelled before response.created and refused by the vendor: the route is removed",
                d.veza.po_zahtevu == {} and o.gotov, f"{list(d.veza.po_zahtevu)}")
        await d.zatvori()
    # 3b. cancelled before response.created, the vendor names the response later: the cancel goes by its id, the route is removed on response.done
    async with Server(lambda n, z: ["STANI", CREATED, zvuk(M), KRAJ]) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        o = await d.veza.odgovor({"conversation": "none", "input": []})
        await d.veza.otkazi(o)
        s.stani.set()
        await asyncio.sleep(0.1)
        proveri("session: a response cancelled before response.created is cancelled by the id from response.created, the route is removed",
                [m.get("response_id") for m in s.poslati("response.cancel")] == ["resp_0"] and d.veza.po_zahtevu == {}
                and d.veza.po_rid == {}, f"{s.poslati('response.cancel')} {list(d.veza.po_zahtevu)}")
        await d.zatvori()


async def izgovori_():
    def sc(n, z):
        return [CREATED, zvuk(M), zvuk(M), tr("Subota "), 0.4, tr("u deset."),
                {"type": "response.output_audio_transcript.done", "transcript": "Subota u deset."}, KRAJ]
    async with Server(sc) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        zv, tk, vidovi, kraj, t_zvuk = [], "", [], None, None
        async for kind, x, _ in d.izgovori("Subota u deset.", "sr", seq=3):
            vidovi.append(kind)
            if kind == "audio":
                zv.append(x)
                t_zvuk = t_zvuk or asyncio.get_running_loop().time()
            elif kind == "text":
                tk += x
            elif kind == "transkript":
                kraj = x
        r = s.poslati("response.create")[0]["response"]
        proveri("rt: verbatim speech of a code text: an out-of-band response without functions, the text as the user turn, audio and transcript",
                zv == [M, M] and tk == "Subota u deset." and r["tool_choice"] == "none" and r["tools"] == []
                and r["instructions"] == openai_realtime.IZGOVORI
                and r["input"] == [{"type": "message", "role": "user",
                                    "content": [{"type": "input_text", "text": "Subota u deset."}]}], f"{len(zv)} {tk!r}")
        proveri("rt: verbatim speech streams as it arrives: audio, transcript chunks, the final transcript",
                vidovi == ["audio", "audio", "text", "text", "transkript"] and kraj == "Subota u deset."
                and asyncio.get_running_loop().time() - t_zvuk >= 0.3, str(vidovi))
        pot = [kw for e, kw in p.dogadjaji if e == "s2s_potrosnja"]
        proveri("rt: usage of verbatim speech goes to the call log as an event with the turn number", len(pot) == 1
                and pot[0]["vrsta"] == "izgovori" and pot[0].get("seq") == 3 and pot[0]["usage"]["out_audio"] == 100 and pot[0]["usage"]["model"] == openai_realtime.MODEL, str(pot))
        await d.zatvori()
    # the stream closed before response.done (mismatch, deadline, a turn cancelled by a barge-in): the response is
    # cancelled and the usage of the cancelled response (response.done cancelled) goes to the log as it is, the stream does not wait for it
    async with Server(lambda n, z: [CREATED, zvuk(M), tr("Subota "), "STANI"]) as s:
        s.otkaz_usage = {"output_tokens": 7, "output_token_details": {"audio_tokens": 7}}
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        tok, vidovi = d.izgovori("Subota u deset.", "sr", seq=5), []
        async for kind, x, _ in tok:
            vidovi.append(kind)
            if kind == "text":
                break
        t0 = asyncio.get_running_loop().time()
        await tok.aclose()
        zatvoren_za = asyncio.get_running_loop().time() - t0
        await dok(lambda: s.poslati("response.cancel"))
        s.stani.set()
        await dok(lambda: [e for e, _ in p.dogadjaji if e == "s2s_potrosnja"])
        pot = [kw for e, kw in p.dogadjaji if e == "s2s_potrosnja"]
        proveri("rt: verbatim speech closed early: the response is cancelled, the usage of the cancelled response goes to the log as it is",
                vidovi == ["audio", "text"] and zatvoren_za < 0.1
                and [m.get("response_id") for m in s.poslati("response.cancel")] == ["resp_0"]
                and len(pot) == 1 and pot[0]["vrsta"] == "izgovori" and pot[0].get("status") == "cancelled"
                and pot[0].get("seq") == 5
                and pot[0]["usage"]["out_audio"] == 7 and pot[0]["usage"]["model"] == openai_realtime.MODEL,
                f"{vidovi} {zatvoren_za:.3f} {pot}")
        await d.zatvori()
    # the vendor did not send response.done of the cancelled response within TISINA_S: the usage is unknown, an event is written instead of silence
    stari = openai_realtime.TISINA_S
    openai_realtime.TISINA_S = 0.2
    try:
        async with Server(lambda n, z: [CREATED, zvuk(M), tr("Subota "), 3.0]) as s:
            p, d = rt_poziv(s.url)
            await d.pripremi("sr")
            tok = d.izgovori("Subota u deset.", "sr", seq=6)
            async for kind, x, _ in tok:
                if kind == "text":
                    break
            await tok.aclose()
            await dok(lambda: [e for e, _ in p.dogadjaji if e == "s2s_potrosnja_nema"])
            proveri("rt: the usage of a cancelled verbatim speech did not arrive: event s2s_potrosnja_nema, no s2s_potrosnja",
                    [(kw.get("vrsta"), kw.get("seq")) for e, kw in p.dogadjaji if e == "s2s_potrosnja_nema"] == [("izgovori", 6)]
                    and not [e for e, _ in p.dogadjaji if e == "s2s_potrosnja"], str(p.dogadjaji[-3:]))
            await d.zatvori()
        # the link ended before the response.done of the cancelled response: the usage is unknown, an event with a reason is written, not silence
        openai_realtime.TISINA_S = 3.0
        async with Server(lambda n, z: [CREATED, zvuk(M), tr("Subota "), 0.3, "ZATVORI"]) as s:
            p, d = rt_poziv(s.url)
            await d.pripremi("sr")
            tok = d.izgovori("Subota u deset.", "sr", seq=8)
            async for kind, x, _ in tok:
                if kind == "text":
                    break
            await tok.aclose()
            await dok(lambda: [e for e, _ in p.dogadjaji if e == "s2s_potrosnja_nema"])
            nema = [kw for e, kw in p.dogadjaji if e == "s2s_potrosnja_nema"]
            proveri("rt: the link ended before the usage of a cancelled verbatim speech: s2s_potrosnja_nema with a reason, "
                    "not silently", [(x.get("vrsta"), x.get("razlog"), x.get("seq")) for x in nema] == [("izgovori", "veza_zatvorena", 8)]
                    and not [e for e, _ in p.dogadjaji if e == "s2s_potrosnja"], str(p.dogadjaji[-3:]))
            await d.zatvori()
    finally:
        openai_realtime.TISINA_S = stari


async def ishod_posle_potvrde():
    """A "yes" to a readback that code had spoken, while the model answers with a new zakazi call without speech: the
    result is spoken by code (ISHOD) as verbatim engine speech, the turn is spoken and recorded, the tag is executed."""
    tel = "0642223344"
    zapis = f"[ZAKAZI|Jelena Stojanović|{tel}|četvrtak 10:30|dr Marković|pregled]"
    zk = {"ime_prezime": "Jelena Stojanović", "telefon": tel, "termin": "četvrtak 10:30", "lekar": "dr Marković",
          "razlog": "pregled"}
    ishod = {}

    def ev(p, ime):
        return [kw for e, kw in p.dogadjaji if e == ime]

    def sc(n, z):
        if (z.get("response") or {}).get("instructions") == openai_realtime.IZGOVORI:
            t = ishod.get("t", "")
            return [CREATED, zvuk(M), tr(t), {"type": "response.output_audio_transcript.done", "transcript": t}, KRAJ]
        return [CREATED, poziv_f("zakazi", zk), KRAJ]
    async with Server(sc) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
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
        dos = ev(p, "s2s_doslovno")
        proveri("rt: a \"yes\" to the readback, the model answered with a booking call without speech: code speaks the result as verbatim speech, the turn "
                "is spoken, the booking is executed",
                [x.get("tekst") for x in ev(p, "ishod_koda")] == [ishod["t"]] and ishod["t"]
                and dos and dos[0]["ok"] and dos[0]["tekst"].strip() == ishod["t"] and M in o.audio
                and [(x.get("tag"), x.get("rezultat", "")[:9]) for x in akc] == [(zapis, "zakazano:")]
                and p.ceka_potvrdu is None and any(z.okno == "četvrtak 10:30" for z in p.kal.moje),
                f"{ev(p, 'ishod_koda')} {dos} {akc} {p.ceka_potvrdu}")
        await d.zatvori()


async def ponovi_sverku():
    """A repeat of an interrupted readback by code through the whole engine (Poziv._odgovor ->
    S2S.govor_koda -> Zadrzan._zavrsi -> _izgovori): the vendor model is not asked, the readback is spoken as verbatim engine
    speech (OpenAIRT) or with our own voice (OpenAIPolu, the Dvizhok.govor_koda base), and the tag waits for a "yes" to the repeat."""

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

    def sc(n, z):
        t = tekst.get("s", "")
        return [CREATED, zvuk(M), tr(t), {"type": "response.output_audio_transcript.done", "transcript": t}, KRAJ]
    async with Server(sc) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        sverka = tekst["s"] = postavi(p)
        o = await hod(p, d, "Da.", seq=5)
        rc = s.poslati("response.create")
        dos = ev(p, "s2s_doslovno")
        proveri("rt: a readback interrupted by an agreement is repeated by code: the model is not asked, the readback is verbatim engine speech, "
                "the tag waits",
                len(rc) == 1 and rc[0]["response"]["instructions"] == openai_realtime.IZGOVORI and not ev(p, "s2s_ulaz")
                and dos and dos[0]["ok"] and dos[0]["tekst"].strip() == sverka and M in o.audio
                and p.ceka_potvrdu == zapis and [k.get("pokusaj") for k in ev(p, "sverka_ponovljena")] == [1],
                f"{len(rc)} {dos} {p.ceka_potvrdu} {ev(p, 'sverka_ponovljena')}")
        await d.zatvori()

    async with Server(lambda n, z: [CREATED, KRAJ]) as s:
        p = poziv_ceo("K9P", None)
        d = p.dvizhok = openai_realtime.OpenAIPolu(p.k, lambda ime_, **kw: p.ev(ime_, **kw), lambda: p.cur, "PRAVILA TESTA",
                                             url=s.url)
        d.nas = LazniNasGlas()

        async def nas_glas(jezik):
            return d.nas
        d.nas_glas = nas_glas
        p._glas = lambda jezik: agent.Poziv._glas(p, jezik)
        await d.pripremi("sr")
        sverka = postavi(p)
        o = await hod(p, d, "Da.", seq=5)
        proveri("polu: a readback interrupted by an agreement is repeated by code with our own voice, the model is not asked, the tag waits",
                not s.poslati("response.create") and "".join(d.nas.poslato).strip() == sverka
                and p.ceka_potvrdu == zapis and [k.get("pokusaj") for k in ev(p, "sverka_ponovljena")] == [1],
                f"{d.nas.poslato} {p.ceka_potvrdu} {ev(p, 'sverka_ponovljena')}")
        await d.zatvori()


async def polu():
    def sc(n, z):
        return [CREATED, {"type": "response.output_text.delta", "delta": "Pregled košta "},
                {"type": "response.output_text.delta", "delta": "tri hiljade dinara."}, KRAJ]
    async with Server(sc) as s:
        p = poziv_ceo("K9P", None)
        d = p.dvizhok = openai_realtime.OpenAIPolu(p.k, lambda ime_, **kw: p.ev(ime_, **kw), lambda: p.cur, "PRAVILA TESTA",
                                             url=s.url)
        d.nas = LazniNasGlas()

        async def nas_glas(jezik):
            return d.nas
        d.nas_glas = nas_glas
        p._glas = lambda jezik: agent.Poziv._glas(p, jezik)
        await d.pripremi("sr")
        ses = s.poslati("session.update")[0]["session"]
        proveri("polu: a text session without functions (tags as text, like the cascade), the rules without the preface",
                ses["output_modalities"] == ["text"] and "tools" not in ses and ses["instructions"] == "PRAVILA TESTA"
                and ses["audio"]["input"]["turn_detection"] is None, json.dumps(ses)[:200])
        p.history = [{"role": "assistant", "content": "[ZAKAZI|Ana|064|subota 10:00|dr X|pregled] Zakazano."}]
        await hod(p, d, "Koliko košta pregled?", zvuk_pozivaoca=[(GOVOR, True)] * 5)
        r = s.poslati("response.create")[0]["response"]
        proveri("polu: a turn is a text answer, caller audio, history with tags as in the cascade",
                r["output_modalities"] == ["text"] and r["input"][-2]["content"][0]["type"] == "input_audio"
                and r["input"][0]["content"][0]["text"].startswith("[ZAKAZI"), json.dumps(r)[:200])
        proveri("polu: the speech of their brain is spoken with our own voice", "".join(d.nas.poslato).strip() == "Pregled košta tri hiljade dinara."
                and p.history[-1]["content"] == "Pregled košta tri hiljade dinara.", f"{d.nas.poslato}")
        await d.zatvori()


def ulaz_zvuka():
    d = openai_realtime.OpenAIRT(KONFIGI["K9P"], None, lambda: None, "x", url="ws://nije")
    for _ in range(10):
        d.zvuk_pozivaoca(TISINA, False)
    d.oznaci("a")
    proveri("ulaz: an utterance without speech according to the detector: the turn goes as text", d.ulaz_hoda("a") == (b"", ""), "")
    for _ in range(3):
        d.zvuk_pozivaoca(GOVOR, True)
    d.oznaci("b")  # turn a is cancelled (the caller went on) without audio sent, turn b hears everything
    proveri("ulaz: a new turn after a cancelled one with nothing sent hears the whole utterance, silence up to 500 ms",
            d.ulaz_hoda("b") == (TISINA * 10 + GOVOR * 3, ""), str(len(d.ulaz_hoda("b")[0])))
    d.zvuk_pozivaoca(GOVOR, True)
    d.fiksiran("b")
    proveri("ulaz: committing removes audio only up to the mark of its own turn, the mark of the cancelled turn is removed",
            d.ulaz == [(GOVOR, True)] and d.ulaz_od == 13 and "a" not in d.oznake, f"{len(d.ulaz)} {d.ulaz_od} {d.oznake}")
    d.fiksiran("nepoznat")
    proveri("ulaz: committing a turn without a mark (a repeat) removes nothing", d.ulaz == [(GOVOR, True)], "")
    k = engine.Kaskada(KONFIGI["K9P"], None, lambda: None, mozak=None)
    k.zvuk_pozivaoca(GOVOR, True)
    k.oznaci("x")
    k.fiksiran("x")
    proveri("ulaz: the cascade does not accumulate caller audio", not hasattr(k, "ulaz"), "")
    # Audio that went to the vendor in a cancelled turn is not sent again by the next turn (21.6 s of audio went out twice
    # in a live call): only the new part after it goes as audio, the earlier caller segments go as text
    d = openai_realtime.OpenAIRT(KONFIGI["K9P"], None, lambda: None, "x", url="ws://nije")
    for fr, g in [(TISINA, False)] * 30 + [(GOVOR, True)] * 4:
        d.zvuk_pozivaoca(fr, g)
    d.oznaci("a", ["Halo,"])
    proveri("ulaz: the first turn: audio with silence up to 500 ms, no earlier text",
            d.ulaz_hoda("a") == (TISINA * 25 + GOVOR * 4, ""), str(len(d.ulaz_hoda("a")[0])))
    d.poslat("a")  # the audio of turn a went to the vendor, the turn is cancelled (the caller went on)
    for fr, g in [(TISINA, False)] * 3 + [(GOVOR, True)] * 2:
        d.zvuk_pozivaoca(fr, g)
    d.oznaci("b", ["Halo,", "treba mi termin."])
    proveri("ulaz: a turn after a cancelled one with audio sent: only the new part as audio, the part that went out as Scribe text",
            d.ulaz_hoda("b") == (TISINA * 3 + GOVOR * 2, "Halo,"), f"{len(d.ulaz_hoda('b')[0])} {d.ulaz_hoda('b')[1]!r}")
    d.poslat("b")
    d.oznaci("c", ["Halo,", "treba mi termin."])
    proveri("ulaz: no new audio after the part that went out: the turn goes as text of the whole utterance", d.ulaz_hoda("c") == (b"", ""), "")
    d.zvuk_pozivaoca(GOVOR, True)
    d.oznaci("e", ["Halo,", "treba mi termin.", "Sutra."])
    proveri("ulaz: a chain of cancelled turns: audio only after the last one that went out, all earlier segments as text",
            d.ulaz_hoda("e") == (GOVOR, "Halo, treba mi termin."), f"{d.ulaz_hoda('e')[1]!r}")
    d.fiksiran("e")
    d.zvuk_pozivaoca(GOVOR, True)
    d.oznaci("f", ["Da."])
    proveri("ulaz: committing removes the mark of the part that went out: the next turn is whole audio, with no earlier text",
            d.poslato is None and d.ulaz_hoda("f") == (GOVOR, ""), f"{d.poslato}")
    d = openai_realtime.OpenAIRT(KONFIGI["K9P"], None, lambda: None, "x", url="ws://nije")
    d.zvuk_pozivaoca(GOVOR, True)
    d.oznaci("a", ["Halo,"])
    d.ulaz_hoda("a")  # turn a is cancelled before sending (nothing went to the vendor)
    d.zvuk_pozivaoca(GOVOR, True)
    d.oznaci("b", ["Halo,", "termin."])
    proveri("ulaz: a turn cancelled before sending does not eat the audio: the next one hears the whole utterance as audio",
            d.ulaz_hoda("b") == (GOVOR * 2, ""), f"{d.ulaz_hoda('b')[1]!r}")


async def snimi_hod(p, d, s, user, zvuk_pozivaoca, tekstovi):
    """A turn cancelled by the caller after the request went to the vendor (the audio went out): the turn task is cancelled, as Poziv does on a barge-in."""
    for fr, g in zvuk_pozivaoca:
        d.zvuk_pozivaoca(fr, g)
    o = agent.Odgovor(1, user)
    d.oznaci(o.cid, tekstovi)
    p.cur = o
    bilo = len(s.poslati("response.create"))
    zad = asyncio.create_task(p._odgovor(o))
    await dok(lambda: len(s.poslati("response.create")) > bilo)
    await asyncio.sleep(0.02)
    zad.cancel()
    try:
        await zad
    except asyncio.CancelledError:
        pass
    p.cur = None


async def g2_adapteri():
    """After a cancelled turn whose audio went out, the next turn sends only the new part as audio and the earlier caller
    segments as input_text before the audio; in both OpenAIRT and OpenAIPolu."""
    zv1, zv2 = [(TISINA, False)] * 5 + [(GOVOR, True)] * 10, [(GOVOR, True)] * 3

    def sc(n, z):
        return [CREATED, "STANI"] if n == 0 else [CREATED, zvuk(M), tr("Izvolite."), KRAJ]
    async with Server(sc) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        await snimi_hod(p, d, s, "Halo,", zv1, ["Halo,"])
        await hod(p, d, "Halo, treba mi termin.", seq=2, zvuk_pozivaoca=zv2, tekstovi=["Halo,", "treba mi termin."])
        rc = s.poslati("response.create")
        sad = rc[1]["response"]["input"][-2]["content"] if len(rc) > 1 else []
        ul = [kw for e, kw in p.dogadjaji if e == "s2s_ulaz"]
        proveri("rt: a turn after a cancelled one: the earlier part as text, only the new part as audio",
                sad == [{"type": "input_text", "text": "Halo,"},
                        {"type": "input_audio", "audio": base64.b64encode(GOVOR * 3).decode()}]
                and ul[-1].get("ranije") == "Halo," and ul[-1]["zvuk_ms"] == 60, f"{json.dumps(sad)[:160]} {ul[-1:]}")
        s.stani.set()
        await d.zatvori()

    def sc2(n, z):
        return [CREATED, "STANI"] if n == 0 else [CREATED, {"type": "response.output_text.delta", "delta": "Izvolite."}, KRAJ]
    async with Server(sc2) as s:
        p = poziv_ceo("K9P", None)
        d = p.dvizhok = openai_realtime.OpenAIPolu(p.k, lambda ime_, **kw: p.ev(ime_, **kw), lambda: p.cur, "PRAVILA TESTA",
                                             url=s.url)
        d.nas = LazniNasGlas()

        async def nas_glas(jezik):
            return d.nas
        d.nas_glas = nas_glas
        p._glas = lambda jezik: agent.Poziv._glas(p, jezik)
        await d.pripremi("sr")
        await snimi_hod(p, d, s, "Halo,", zv1, ["Halo,"])
        await hod(p, d, "Halo, treba mi termin.", seq=2, zvuk_pozivaoca=zv2, tekstovi=["Halo,", "treba mi termin."])
        rc = s.poslati("response.create")
        sad = rc[1]["response"]["input"][-2]["content"] if len(rc) > 1 else []
        proveri("polu: a turn after a cancelled one: the earlier part as text, only the new part as audio",
                sad == [{"type": "input_text", "text": "Halo,"},
                        {"type": "input_audio", "audio": base64.b64encode(GOVOR * 3).decode()}], json.dumps(sad)[:160])
        s.stani.set()
        await d.zatvori()


async def g2_otprema():
    """The "audio went to the vendor" mark is set strictly after sending. A turn cancelled while the request has not gone out yet
    (veza.odgovor waits: the connection is being reopened) does not eat the audio: the next turn sends the whole utterance audio,
    without the earlier part as text; in both OpenAIRT and OpenAIPolu."""
    zv1, zv2 = [(TISINA, False)] * 5 + [(GOVOR, True)] * 10, [(GOVOR, True)] * 3
    ceo = base64.b64encode(TISINA * 5 + GOVOR * 13).decode()

    async def snimi_u_otpremi(p, d):
        usao, stoj = asyncio.Event(), asyncio.Event()
        prava = d.veza.odgovor

        async def spora(response):
            d.veza.odgovor = prava  # only the first request waits
            usao.set()
            await stoj.wait()
            return await prava(response)
        d.veza.odgovor = spora
        for fr, g in zv1:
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

    def sc(n, z):
        return [CREATED, zvuk(M), tr("Izvolite."), KRAJ]
    async with Server(sc) as s:
        p, d = rt_poziv(s.url)
        await d.pripremi("sr")
        await snimi_u_otpremi(p, d)
        await hod(p, d, "Halo, treba mi termin.", seq=2, zvuk_pozivaoca=zv2, tekstovi=["Halo,", "treba mi termin."])
        rc = s.poslati("response.create")
        sad = rc[0]["response"]["input"][-2]["content"] if rc else []
        ul = [kw for e, kw in p.dogadjaji if e == "s2s_ulaz"]
        proveri("rt: a turn cancelled before the request is sent: the next one sends the whole utterance audio, not the earlier part as text",
                len(rc) == 1 and sad == [{"type": "input_audio", "audio": ceo}] and "ranije" not in ul[-1],
                f"{len(rc)} {json.dumps(sad)[:120]} {ul[-1:]}")
        await d.zatvori()

    def sc2(n, z):
        return [CREATED, {"type": "response.output_text.delta", "delta": "Izvolite."}, KRAJ]
    async with Server(sc2) as s:
        p = poziv_ceo("K9P", None)
        d = p.dvizhok = openai_realtime.OpenAIPolu(p.k, lambda ime_, **kw: p.ev(ime_, **kw), lambda: p.cur, "PRAVILA TESTA",
                                             url=s.url)
        d.nas = LazniNasGlas()

        async def nas_glas(jezik):
            return d.nas
        d.nas_glas = nas_glas
        p._glas = lambda jezik: agent.Poziv._glas(p, jezik)
        await d.pripremi("sr")
        await snimi_u_otpremi(p, d)
        await hod(p, d, "Halo, treba mi termin.", seq=2, zvuk_pozivaoca=zv2, tekstovi=["Halo,", "treba mi termin."])
        rc = s.poslati("response.create")
        sad = rc[0]["response"]["input"][-2]["content"] if rc else []
        proveri("polu: a turn cancelled before the request is sent: the next one sends the whole utterance audio, not the earlier part as text",
                len(rc) == 1 and sad == [{"type": "input_audio", "audio": ceo}], f"{len(rc)} {json.dumps(sad)[:120]}")
        await d.zatvori()


async def poziv_kadrovi():
    """Poziv.on_frame hands every frame to the engine together with the detector decision, _start_odgovor sets the mark,
    _skini_segmente commits (the real Poziv methods on a fake engine)."""
    red = []

    class D(engine.Dvizhok):
        def zvuk_pozivaoca(self, ulaw, govori):
            red.append(("kadar", govori))

        def oznaci(self, cid, tekstovi=None):
            red.append(("oznaci", cid, tekstovi))

        def fiksiran(self, cid):
            red.append(("fiksiran", cid))
    p = poziv_ceo("K9P", None)
    p.dvizhok = D(p.k, None, None)
    p.vad_buf, p.vad_p, p.speech_ms, p.sil_ms = agent.np.zeros(0, dtype=agent.np.float32), 0.9, 0, 0

    async def posalji(*a, **kw):
        pass
    p._stt_posalji = posalji
    p.govor_posle_commit_ms = 0

    async def ev(*a, **kw):
        pass
    p.ev = ev
    await agent.Poziv.on_frame(p, GOVOR)
    proveri("poziv: a caller frame goes to the engine with the detector decision", red == [("kadar", p.vad_p >= p.k.vad_prag)], str(red))

    async def odg(o):
        pass
    p._odgovor = odg
    p.segments, p.seq = ["Halo"], 0
    agent.Poziv._start_odgovor(p, "Halo")
    o = p.cur
    agent.Poziv._skini_segmente(p, o)
    proveri("poziv: the turn start sets a mark, committing removes it by the turn cid",
            red[1:] == [("oznaci", o.cid, ["Halo"]), ("fiksiran", o.cid)], str(red))
    await asyncio.sleep(0)


async def zatvaranje():
    """Reliable closing: a double cancel leaves neither the connection nor the reader behind; a background close of an
    old connection does not touch the new one."""
    pravi_connect = openai_realtime.websockets.connect

    def kocnice():
        k = {"send": asyncio.Event(), "u_send": asyncio.Event(), "close": asyncio.Event(), "u_close": asyncio.Event()}

        async def connect(*a, **kw):
            ws = await pravi_connect(*a, **kw)
            pravi_send, pravi_close = ws.send, ws.close

            async def send(poruka):
                if '"session.update"' in poruka and not k["send"].is_set():
                    k["u_send"].set()
                    await k["send"].wait()
                await pravi_send(poruka)

            async def close(*x, **y):
                if not k["close"].is_set():
                    k["u_close"].set()
                    await k["close"].wait()
                await pravi_close(*x, **y)
            ws.send, ws.close = send, close
            return ws
        return k, connect

    async def dvojni_otkaz(d, k):
        zad = asyncio.create_task(d.veza.otvori())
        await asyncio.wait_for(k["u_send"].wait(), 2)
        citac = d.veza._citac
        zad.cancel()
        await asyncio.wait_for(k["u_close"].wait(), 2)
        zad.cancel()
        try:
            await zad
        except asyncio.CancelledError:
            pass
        return citac

    # 1. a double cancel: the connection is removed from the adapter at once, the close is finished without a following turn
    async with Server(lambda n, z: [CREATED, zvuk(M), tr("Izvolite."), KRAJ]) as s:
        p, d = rt_poziv(s.url)
        k, connect = kocnice()
        openai_realtime.websockets.connect = connect
        try:
            citac = await dvojni_otkaz(d, k)
            snjato = d.veza.ws is None and d.veza._citac is None
            k["send"].set()
            k["close"].set()
            await dok(lambda: s.zatvorene[0]["zatvorena"] and citac is not None and citac.done())
        finally:
            openai_realtime.websockets.connect = pravi_connect
        proveri("close: a double cancel: the connection is removed at once, the close is finished (the server closed, the reader is cancelled)",
                snjato and s.zatvorene[0]["zatvorena"] and citac is not None and citac.done() and s.veze == 1,
                f"{snjato} {s.zatvorene} {citac is not None and citac.done()} {s.veze}")
        await d.zatvori()
    # 2. the old close ends while the new connection sets up its session: the new one is untouched (the reader of the old one
    # works with its own state), the turn is spoken, the old one is closed
    async with Server(lambda n, z: [CREATED, zvuk(M), tr("Izvolite."), KRAJ], sesija=["ok", "kasni"]) as s:
        p, d = rt_poziv(s.url)
        k, connect = kocnice()
        openai_realtime.websockets.connect = connect
        try:
            await dvojni_otkaz(d, k)
            k["send"].set()
            hod_z = asyncio.create_task(hod(p, d, "Halo?"))
            for _ in range(200):
                if s.veze == 2:
                    break
                await asyncio.sleep(0.005)
            await asyncio.sleep(0.05)  # the new connection waits for session.updated (0.2 s)
            k["close"].set()
            try:
                o = await hod_z
                audio, gr = o.audio, None
            except Exception as e:
                audio, gr = None, f"{type(e).__name__}: {e}"
            await dok(lambda: s.zatvorene[0]["zatvorena"])
        finally:
            openai_realtime.websockets.connect = pravi_connect
        proveri("close: the old connection closed while the new one was being set up: the new one is alive, the turn is spoken",
                gr is None and audio == [M] and s.veze == 2 and s.zatvorene[0]["zatvorena"] and d.veza.ziva(),
                f"{gr} {s.veze} {s.zatvorene} {d.veza.ziva()}")
        await d.zatvori()
    # 3. the call is closed during a turn, then the turn is cancelled: cancelling the response does not fail (it goes to the closed connection
    # of its own response, not to a missing new one)
    async with Server(lambda n, z: [CREATED, "STANI"]) as s:
        p, d = rt_poziv(s.url)
        o = await d.veza.odgovor({"conversation": "none", "input": []})
        for _ in range(100):
            if o.rid is not None:
                break
            await asyncio.sleep(0.005)
        await d.veza.zatvori()
        try:
            await d.veza.otkazi(o)
            gr = None
        except Exception as e:
            gr = f"{type(e).__name__}: {e}"
        s.stani.set()
        proveri("close: the connection is closed during a turn, a response cancel afterwards does not fail",
                o.rid == "resp_0" and gr is None and d.veza.ws is None, f"{o.rid} {gr}")
        await d.zatvori()


async def s2s_session_checks():
    """The same class of failure as in the Gemini adapter: a turn cancelled while response.create is being sent: a response that went out
    is cancelled on response.created; verbatim speech: opening the connection is bounded by its own deadline."""
    # 1. cancelling during the sending of response.create
    async with Server(lambda n, z: [CREATED, "STANI"]) as s:
        p, d = rt_poziv(s.url)
        await d.veza.otvori()
        ws = d.veza.ws
        pravi_send, kocnica, u_slanju = ws.send, asyncio.Event(), asyncio.Event()

        async def send(poruka):
            await pravi_send(poruka)
            if '"response.create"' in poruka and not kocnica.is_set():
                u_slanju.set()
                await kocnica.wait()  # the request went out, the send still "hangs" (drain): the turn is cancelled inside it
        ws.send = send
        t = asyncio.create_task(d.veza.odgovor({"conversation": "none", "input": []}))
        await asyncio.wait_for(u_slanju.wait(), 2)
        t.cancel()
        try:
            await t
            snjat = False
        except asyncio.CancelledError:
            snjat = True
        for _ in range(100):
            if s.otkazani:
                break
            await asyncio.sleep(0.01)
        kocnica.set()
        s.stani.set()
        proveri("a turn cancelled while response.create is being sent: the response that went out is cancelled on response.created",
                len(s.poslati("response.create")) == 1 and s.otkazani == {"resp_0"},
                f"{snjat} {len(s.poslati('response.create'))} {s.otkazani}")
        await d.zatvori()
    # 2. verbatim speech: a connection without session.updated is bounded by the first-sound deadline (engine.IZGOVORI_PRVI_S, the deadline is held by
    # ZadrzanKoda.slusaj), not by SESIJA_ROK_S
    stari = engine.IZGOVORI_PRVI_S
    engine.IZGOVORI_PRVI_S = 0.3
    try:
        async with Server(lambda n, z: [], sesija=["nema"]) as s:
            p, d = rt_poziv(s.url)
            t0 = asyncio.get_running_loop().time()
            zk = engine.ZadrzanKoda(d, "izg", asyncio.Queue(), "sr", "Subota u deset.")
            gr = await zk.slusaj(d.izgovori("Subota u deset.", "sr"))
            trajalo = asyncio.get_running_loop().time() - t0
            await dok(lambda: s.zatvorene and s.zatvorene[0]["zatvorena"])
            proveri("opening a verbatim speech connection is bounded by the first-sound deadline, at the deadline the connection is closed",
                    gr == "rok" and trajalo < 0.7 and s.zatvorene[0]["zatvorena"] and not s.poslati("response.create"),
                    f"{gr} {trajalo:.2f} {s.zatvorene}")
            await d.zatvori()
    finally:
        engine.IZGOVORI_PRVI_S = stari


async def main():
    ulaz_zvuka()
    await poziv_kadrovi()
    await sesija_i_hod()
    await funkcije()
    await otkaz_i_greske()
    await s2s_step3_checks()
    await izgovori_()
    await ponovi_sverku()
    await ishod_posle_potvrde()
    await polu()
    await g2_adapteri()
    await g2_otprema()
    await zatvaranje()
    await s2s_session_checks()
    await sirovo_()


async def sirovo_():
    """The DIAG_SIROVO raw data hook: the exchange with OpenAI goes to a file inside runs/: transcript deltas as they
    arrived (a split inside words is visible), audio and outgoing texts by length; a path outside runs/ makes the adapter
    refuse at creation, before any vendor call."""
    import tempfile
    from receptionist import raw_log
    os.makedirs(raw_log.RUNS, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sirovo_test_", dir=raw_log.RUNS) as dd:
        f = f"{dd}/{raw_log.IME}"
        os.environ["DIAG_SIROVO"] = f
        try:
            async with Server(lambda n, z: [CREATED, zvuk(M), tr("Up"), tr("is"), tr("ujem."), KRAJ]) as s:
                p, d = rt_poziv(s.url)
                await d.pripremi("sr")
                async for _ in d.izgovori("Upisujem.", "sr", seq=2):
                    pass
                await d.zatvori()
            redovi = [json.loads(x) for x in open(f, encoding="utf-8")]
        finally:
            del os.environ["DIAG_SIROVO"]
        ulaz = [r["m"] for r in redovi if r["smer"] == "in"]
        izlaz = [r["m"] for r in redovi if r["smer"] == "out"]
        delte = [m["delta"] for m in ulaz if m.get("type") == "response.output_audio_transcript.delta"]
        zv = [m["delta"] for m in ulaz if m.get("type") == "response.output_audio.delta"]
        rc = [m for m in izlaz if m.get("type") == "response.create"]
        su = [m for m in izlaz if m.get("type") == "session.update"]
        sirov = json.dumps(redovi, ensure_ascii=False)
        proveri("rt raw data: DIAG_SIROVO inside runs/: transcript deltas as received, audio as base64 length, instruction and "
                "request text as length",
                {r["v"] for r in redovi} == {"openai"} and delte == ["Up", "is", "ujem."]
                and zv == [len(base64.b64encode(M).decode())] and rc and isinstance(rc[0]["response"]["instructions"], int)
                and rc[0]["response"]["input"][0]["content"][0]["text"] == len("Upisujem.")
                and "Upisujem." not in sirov.replace('"ujem."', ""), f"{delte} {zv} {rc[:1]}")
        proveri("rt raw data: session.update: the system instruction as a length (a number), functions by name",
                su and all(isinstance(m["session"].get("instructions"), int) for m in su)
                and all(all(isinstance(t, str) for t in m["session"].get("tools", [])) for m in su), str(su[:1])[:300])
    # without DIAG_SIROVO the hook opens no file and writes nothing into runs/ (raw data carries the caller transcript)
    os.environ.pop("DIAG_SIROVO", None)
    otvoreno, pravi_open = [], open

    def lazni_open(*a, **kw):
        otvoreno.append(a[0] if a else kw.get("file"))
        return pravi_open(*a, **kw)

    def stanje_runs():
        return {os.path.join(k, f): os.stat(os.path.join(k, f)).st_mtime_ns for k, _, fs in os.walk(raw_log.RUNS)
                for f in fs}
    pre = stanje_runs()
    raw_log.open = lazni_open
    try:
        async with Server(lambda n, z: [CREATED, zvuk(M), tr("Up"), tr("is"), tr("ujem."), KRAJ]) as s:
            p, d = rt_poziv(s.url)
            await d.pripremi("sr")
            async for _ in d.izgovori("Upisujem.", "sr", seq=2):
                pass
            await d.zatvori()
    finally:
        del raw_log.open
    posle = stanje_runs()
    proveri("rt raw data: without DIAG_SIROVO the hook opens no files, and runs/ has no new or changed file",
            otvoreno == [] and posle == pre and s.poslati("response.create"),
            f"{otvoreno} {sorted(set(posle) ^ set(pre))[:3]}")
    # the path is normalized before the check: "runs/../x" is outside runs/
    os.environ["DIAG_SIROVO"] = str(raw_log.RUNS / ".." / raw_log.IME)  # the name is right: the refusal is only about the place
    try:
        try:
            rt_poziv("ws://127.0.0.1:9/x")
            van2 = "no refusal"
        except ValueError as e:
            van2 = str(e)
    finally:
        del os.environ["DIAG_SIROVO"]
    proveri("rt raw data: DIAG_SIROVO=runs/../x.jsonl: the path is normalized, ValueError, no file made",
            van2.startswith("DIAG_SIROVO: the raw file is only allowed inside") and not (raw_log.RUNS.parent / raw_log.IME).exists(),
            van2)
    os.environ["DIAG_SIROVO"] = os.path.join(tempfile.gettempdir(), "sirovo_van_runs", raw_log.IME)
    try:
        try:
            rt_poziv("ws://127.0.0.1:9/x")
            van = "no refusal"
        except ValueError as e:
            van = str(e)
    finally:
        del os.environ["DIAG_SIROVO"]
    proveri("rt raw data: DIAG_SIROVO outside runs/: ValueError when the adapter is created, no file made",
            van.startswith("DIAG_SIROVO: the raw file is only allowed inside") and not os.path.exists(os.path.join(tempfile.gettempdir(), "sirovo_van_runs")), van)


if __name__ == "__main__":
    asyncio.run(main())
    print("failures:", bad)
    sys.exit(1 if bad else 0)
