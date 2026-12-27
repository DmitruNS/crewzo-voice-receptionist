"""Twilio Media Streams bridge (receptionist/twilio_bridge.py) without an external network: request signatures, the
call token of the stream, frames in both directions byte for byte, barge-in -> clear, transfer to the person on duty
after the transfer phrase has played, the agent's hang-up after its last phrase, one call at a time; the on-call
browser page (client:<identity>): its access token against twilio-python, <Dial><Client>, the sign-in. Twilio is a fake
(an aiohttp test client that signs its webhooks and echoes marks the way Twilio does); the agent is a fake (websockets
on 127.0.0.1).

Run: .venv/bin/python -m tests.twilio_bridge   (exit code 1 on any failure)
"""
import asyncio
import base64
import contextlib
import io
import json
import os
import sys
import tempfile
import hashlib
import hmac

import websockets
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from receptionist import audio, twilio_bridge, web_phone

TOKEN = "t" * 32  # the fake account's auth token
JAVNI = "https://bridge.example.test"
DEZURNI = "+12025550143"
KLIJENT = "client:dezurni_osmeh"
DEZURNI_KLJUC = "d" * 32  # the on-call link secret
API = {"TWILIO_ACCOUNT_SID": "AC" + "a" * 32, "TWILIO_API_KEY_SID": "SK" + "b" * 32, "TWILIO_API_KEY_SECRET": "s" * 32,
       "TWILIO_TWIML_APP_SID": "AP" + "c" * 32}
# twilio-python 9.14.1 (PyJWT 2.15.1) with time.time() = 1767225600: AccessToken(API account, key sid, secret,
# identity="dezurni", ttl=600) + VoiceGrant(incoming_allow=True, outgoing_application_sid=API app sid)
TOKEN_VEKTOR = ("eyJhbGciOiJIUzI1NiIsImN0eSI6InR3aWxpby1mcGE7dj0xIiwidHlwIjoiSldUIn0.eyJqdGkiOiJTS2JiYmJiYmJiYmJi"
                "YmJiYmJiYmJiYmJiYmJiYmJiYmJiLTE3NjcyMjU2MDAiLCJncmFudHMiOnsidm9pY2UiOnsiaW5jb21pbmciOnsiYWxsb3ci"
                "OnRydWV9LCJvdXRnb2luZyI6eyJhcHBsaWNhdGlvbl9zaWQiOiJBUGNjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2Nj"
                "In19LCJpZGVudGl0eSI6ImRlenVybmkifSwiaXNzIjoiU0tiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYiIsImV4"
                "cCI6MTc2NzIyNjIwMCwibmJmIjoxNzY3MjI1NjAwLCJzdWIiOiJBQ2FhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh"
                "In0.XLVbrQOUeLbq5DgBidUGrgbkZQAttJfs1YMTL7F-70w")
greske: list[str] = []


def proveri(uslov: bool, opis: str, detalj: str = ""):
    print(("ok   " if uslov else "FAIL ") + opis + ("" if uslov or not detalj else f"  [{detalj}]"))
    if not uslov:
        greske.append(opis)


async def lazni_agent(primljeno: list, start: list, skript: dict):
    """Fake agent: records the start message and the frames, echoes every frame back, and after the n-th frame sends
    the events of skript[n] (a dict event, or "kraj_agenta" to hang up the way the agent does)."""
    async def h(ws):
        start.append(json.loads(await ws.recv()))
        await ws.send(json.dumps({"ev": "spreman", "t": 0}))
        async for m in ws:
            if isinstance(m, bytes):
                primljeno.append(m)
                await ws.send(m)
                for e in skript.get(len(primljeno), []):
                    if e == "kraj_agenta":
                        await ws.send(json.dumps({"ev": "kraj_agenta", "t": 0}))
                        await ws.close(1000, "kraj_agenta")
                        return
                    await ws.send(json.dumps({**e, "t": 0}))
            elif json.loads(m).get("type") == "kraj":
                return
    return await websockets.serve(h, "127.0.0.1", 0)


def potpisi(path: str, params: dict) -> dict:
    return {"X-Twilio-Signature": twilio_bridge.potpis(TOKEN, JAVNI + path, {k: [v] for k, v in params.items()})}


async def most(out: str, agent_port: int, dezurni: str = DEZURNI) -> TestClient:
    app = twilio_bridge.aplikacija(f"ws://127.0.0.1:{agent_port}", JAVNI, "K10P", out, 15.0, dezurni)
    c = TestClient(TestServer(app))
    await c.start_server()
    return c


async def zovi(c: TestClient, sid: str, od: str = "+381641112233") -> str:
    """The incoming-call webhook as Twilio sends it; returns the stream token from the TwiML."""
    params = {"CallSid": sid, "From": od, "To": "+12025550100", "AccountSid": "AC" + "0" * 32}
    r = await c.post("/twilio/voice", data=params, headers=potpisi("/twilio/voice", params))
    telo = await r.text()
    return telo.split('name="k" value="', 1)[1].split('"', 1)[0] if 'name="k"' in telo else ""


async def stream(c: TestClient, sid: str, k: str, od: str = "+381641112233"):
    ws = await c.ws_connect("/twilio/media")
    await ws.send_str(json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"}))
    await ws.send_str(json.dumps({"event": "start", "sequenceNumber": "1", "streamSid": "MZ" + sid[2:],
                                  "start": {"streamSid": "MZ" + sid[2:], "callSid": sid, "accountSid": "AC1",
                                            "tracks": ["inbound"], "customParameters": {"k": k, "from": od},
                                            "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000,
                                                            "channels": 1}}}))
    return ws


async def media(ws, data: bytes):
    await ws.send_str(json.dumps({"event": "media", "media": {"track": "inbound", "chunk": "1", "timestamp": "0",
                                                              "payload": base64.b64encode(data).decode()}}))


async def slusaj(ws, primljeno: list, eho_marke: bool = True, rok: float = 5.0):
    """What the bridge sends to Twilio, until it closes the stream. Marks are echoed back (playback finished)."""
    try:
        while True:
            m = await asyncio.wait_for(ws.receive(), rok)
            if m.type != WSMsgType.TEXT:
                return
            d = json.loads(m.data)
            primljeno.append(d)
            if d["event"] == "mark" and eho_marke:
                await ws.send_str(json.dumps({"event": "mark", "streamSid": d["streamSid"], "mark": d["mark"]}))
    except asyncio.TimeoutError:
        primljeno.append({"event": "_timeout"})


async def posle(c: TestClient, sid: str) -> str:
    params = {"CallSid": sid, "CallStatus": "in-progress", "AccountSid": "AC" + "0" * 32}
    r = await c.post("/twilio/posle", data=params, headers=potpisi("/twilio/posle", params))
    return await r.text()


def potpis_vektor():
    # the known vector of the twilio-python request validator test suite: token 12345, a URL with a query
    params = {"CallSid": ["CA1234567890ABCDE"], "Caller": ["+14158675309"], "Digits": ["1234"],
              "From": ["+14158675309"], "To": ["+18005551212"]}
    p = twilio_bridge.potpis("12345", "https://mycompany.com/myapp.php?foo=1&bar=2", params)
    proveri(p == "RSOYDt4T1cUTdK1PDd93/VVr8B8=", "signature: matches the reference vector of the Twilio validator", p)
    # a repeated parameter: twilio-python 9.14.1 RequestValidator.compute_signature over a MultiDict with Digits sent
    # as 5, 1, 5 (values sorted, each once) gives this value
    p = twilio_bridge.potpis("12345", "https://mycompany.com/myapp.php?foo=1&bar=2",
                             {"CallSid": ["CA1234567890ABCDE"], "Digits": ["5", "1", "5"], "From": ["+14158675309"]})
    proveri(p == "Nis+shFFtqlrd6u2A/+XjRTS2KU=", "signature: repeated parameter values as the Twilio validator", p)
    proveri(twilio_bridge.e164("+381 64 111-2233") == "+381641112233", "e164: spaces and dashes removed")
    for los in ("064 111 2233", "+0123456789", "+1", ""):
        try:
            twilio_bridge.e164(los)
            proveri(False, f"e164: {los!r} is refused")
        except ValueError:
            proveri(True, f"e164: {los!r} is refused")


async def pristup():
    with tempfile.TemporaryDirectory() as out:
        primljeno, start = [], []
        srv = await lazni_agent(primljeno, start, {})
        c = await most(out, srv.sockets[0].getsockname()[1])
        try:
            params = {"CallSid": "CA" + "1" * 32, "From": "+381641112233"}
            r = await c.post("/twilio/voice", data=params)
            proveri(r.status == 403, "voice webhook without a signature: 403")
            r = await c.post("/twilio/voice", data={**params, "From": "+381600000000"},
                             headers=potpisi("/twilio/voice", params))
            proveri(r.status == 403, "voice webhook with a parameter changed after signing: 403")
            r = await c.post("/twilio/voice", data=params, headers=potpisi("/twilio/voice", params))
            telo = await r.text()
            proveri(r.status == 200 and r.content_type == "text/xml"
                    and f'<Connect action="{JAVNI}/twilio/posle">' in telo
                    and '<Stream url="wss://bridge.example.test/twilio/media">' in telo
                    and '<Parameter name="from" value="+381641112233"/>' in telo,
                    "signed webhook: Connect/Stream TwiML",
                    telo)
            r = await c.post("/twilio/posle", data={"CallSid": "CA1"})
            proveri(r.status == 403, "connect action without a signature: 403")
            k = await zovi(c, "CA" + "2" * 32)
            ws = await stream(c, "CA" + "2" * 32, k[:-1] + ("0" if k[-1] != "0" else "1"))
            m = await asyncio.wait_for(ws.receive(), 5)
            proveri(m.type in (WSMsgType.CLOSE, WSMsgType.CLOSED) and not start,
                    "stream with a wrong call token: closed, the agent is not reached", str(m.type))
            k_drugi = await zovi(c, "CA" + "3" * 32)
            ws = await stream(c, "CA" + "4" * 32, k_drugi)
            m = await asyncio.wait_for(ws.receive(), 5)
            proveri(m.type in (WSMsgType.CLOSE, WSMsgType.CLOSED) and not start,
                    "stream with the token of another call: closed, the agent is not reached", str(m.type))
            zurnal = open(os.path.join(out, "pristup.log"), encoding="utf-8").read()
            proveri("\t403\t" in zurnal and k not in zurnal, "access log: codes written, the call token is not")
        finally:
            await c.close()
            srv.close()


async def poziv():
    """A whole call: frames both ways, barge-in, transfer after the transfer phrase played."""
    with tempfile.TemporaryDirectory() as out:
        primljeno, start = [], []
        skript = {2: [{"ev": "stt_final", "text": "Hitno, boli me zub."}, {"ev": "prekid", "seq": 1}],
                  3: [{"ev": "prebacivanje", "seq": 2, "dezurni": "+381 64 111 2233", "sazetak": "Hitan slučaj."}],
                  4: [{"ev": "odgovor_odsviran", "seq": 2}]}
        srv = await lazni_agent(primljeno, start, skript)
        c = await most(out, srv.sockets[0].getsockname()[1])
        sid = "CA" + "5" * 32
        try:
            k = await zovi(c, sid)
            ws = await stream(c, sid, k)
            nazad: list = []
            slusalac = asyncio.ensure_future(slusaj(ws, nazad))
            ton = bytes(i % 256 for i in range(4 * audio.FRAME))  # 640 bytes = 4 frames
            await media(ws, ton[:100])  # Twilio chunks need not be 20 ms: the bridge re-frames them
            await media(ws, ton[100:400])
            await asyncio.sleep(0.05)
            proveri(await zovi(c, "CA" + "6" * 32) == "", "a second call while one is in progress: no stream token")
            params = {"CallSid": "CA" + "6" * 32, "From": "+1"}
            r = await c.post("/twilio/voice", data=params, headers=potpisi("/twilio/voice", params))
            proveri('<Reject reason="busy"/>' in await r.text(), "a second call while one is in progress: Reject busy")
            await media(ws, ton[400:])
            await asyncio.wait_for(slusalac, 10)
            proveri(len(primljeno) == 4 and b"".join(primljeno) == ton,
                    "the agent gets 160-byte frames, byte for byte what the caller sent",
                    str([len(f) for f in primljeno]))
            proveri(start and start[0]["telefon"] == "+381641112233" and start[0].get("konfig") == "K10P",
                    "the agent start carries the caller number and the configuration", str(start))
            mediji = [base64.b64decode(d["media"]["payload"]) for d in nazad if d["event"] == "media"]
            proveri(b"".join(mediji) == ton and all(d.get("streamSid") == "MZ" + sid[2:] for d in nazad),
                    "Twilio gets the agent frames byte for byte, on its stream", str(len(mediji)))
            redom = [d["event"] for d in nazad]
            proveri("clear" in redom and redom.index("clear") == 2,
                    "barge-in (prekid): clear right after the frame during which it came", str(redom))
            proveri(redom[-1] == "mark" and redom.count("mark") == 1, "transfer: one mark after the last frame",
                    str(redom))
            proveri(ws.closed, "transfer: the bridge closed the stream after Twilio echoed the mark")
            proveri(await posle(c, sid) == '<?xml version="1.0" encoding="UTF-8"?><Response><Dial>' + DEZURNI
                    + "</Dial></Response>", "connect action after a transfer: Dial to the number on duty (--dezurni)")
            proveri("<Hangup/>" in await posle(c, sid), "connect action again: Hangup (the transfer is used once)")
            d = [x for x in os.listdir(out) if x.startswith("poziv_")]
            for _ in range(400):  # the log is written once the agent has closed after "kraj" (call_bridge.run)
                if os.path.exists(os.path.join(out, d[0], "dogadjaji.jsonl")):
                    break
                await asyncio.sleep(0.05)
            ev = [json.loads(x)["ev"] for x in open(os.path.join(out, d[0], "dogadjaji.jsonl"), encoding="utf-8")]
            proveri(ev[-1] == "twilio_prebaci" and "prebacivanje" in ev, "call log: the transfer is recorded", str(ev))
            proveri(os.path.exists(os.path.join(out, d[0], "razgovor.wav")), "call audio recorded")
        finally:
            await c.close()
            srv.close()


async def kraj_agenta():
    """The agent hangs up after its last phrase: the bridge waits until Twilio played it, then ends the stream."""
    with tempfile.TemporaryDirectory() as out:
        primljeno, start = [], []
        srv = await lazni_agent(primljeno, start, {1: ["kraj_agenta"]})
        c = await most(out, srv.sockets[0].getsockname()[1])
        sid = "CA" + "7" * 32
        try:
            ws = await stream(c, sid, await zovi(c, sid))
            nazad: list = []
            slusalac = asyncio.ensure_future(slusaj(ws, nazad))
            await media(ws, b"\x7f" * audio.FRAME)
            await asyncio.wait_for(slusalac, 10)
            redom = [d["event"] for d in nazad]
            proveri(redom == ["media", "mark"] and ws.closed, "agent hang-up: last frame, mark, then the stream closes",
                    str(redom))
            proveri("<Hangup/>" in await posle(c, sid), "connect action after the agent hung up: Hangup")
        finally:
            await c.close()
            srv.close()


async def kraj_agenta_dok_stize_zvuk():
    """Twilio keeps streaming the caller every 20 ms after the agent hung up (live call 26.12.2026: the agent failed to
    start, said its failure phrase and closed): the bridge must not forward those frames into the closed agent socket,
    the stream still ends after the last phrase, and /twilio/media does not answer 500. The mark is not echoed, so the
    phrase "plays" until POSLE_ZVUKA_S while frames keep coming, as on the live call."""
    stari = twilio_bridge.POSLE_ZVUKA_S
    twilio_bridge.POSLE_ZVUKA_S = 0.5
    with tempfile.TemporaryDirectory() as out:
        primljeno, start = [], []
        srv = await lazni_agent(primljeno, start, {1: ["kraj_agenta"]})
        c = await most(out, srv.sockets[0].getsockname()[1])
        sid = "CA" + "6" * 32
        try:
            ws = await stream(c, sid, await zovi(c, sid))
            nazad: list = []
            slusalac = asyncio.ensure_future(slusaj(ws, nazad, eho_marke=False))
            await media(ws, b"\x7f" * audio.FRAME)
            for _ in range(40):
                await asyncio.sleep(0.02)
                if ws.closed:
                    break
                await media(ws, b"\x7f" * audio.FRAME)
            await asyncio.wait_for(slusalac, 10)
            redom = [d["event"] for d in nazad]
            proveri(redom == ["media", "mark"] and ws.closed,
                    "agent hang-up while the caller still streams: last frame, mark, then the stream closes",
                    str(redom))
            await asyncio.sleep(0.2)  # the handler returns after the log is written
            with open(os.path.join(out, "pristup.log"), encoding="utf-8") as f:
                stream_redovi = [r.split("\t") for r in f if "\t/twilio/media\t" in r]
            proveri(len(stream_redovi) == 1 and stream_redovi[0][3] != "500",
                    "agent hang-up while the caller still streams: /twilio/media does not answer 500",
                    str([r[3] for r in stream_redovi]))
            proveri(len(primljeno) == 1, "agent hang-up: no caller frame is forwarded after it",
                    f"{len(primljeno)} frames")
        finally:
            twilio_bridge.POSLE_ZVUKA_S = stari
            await c.close()
            srv.close()


async def bez_eha():
    """Twilio never echoes the mark (a lost message): the stream still closes after POSLE_ZVUKA_S."""
    stari = twilio_bridge.POSLE_ZVUKA_S
    twilio_bridge.POSLE_ZVUKA_S = 0.3
    with tempfile.TemporaryDirectory() as out:
        primljeno, start = [], []
        srv = await lazni_agent(primljeno, start, {1: ["kraj_agenta"]})
        c = await most(out, srv.sockets[0].getsockname()[1])
        sid = "CA" + "8" * 32
        try:
            ws = await stream(c, sid, await zovi(c, sid))
            nazad: list = []
            slusalac = asyncio.ensure_future(slusaj(ws, nazad, eho_marke=False))
            t0 = asyncio.get_running_loop().time()
            await media(ws, b"\x7f" * audio.FRAME)
            await asyncio.wait_for(slusalac, 10)
            dt = asyncio.get_running_loop().time() - t0
            proveri(ws.closed and 0.25 < dt < 3, f"no mark echo: the stream closes after the ceiling ({dt:.2f} s)")
        finally:
            twilio_bridge.POSLE_ZVUKA_S = stari
            await c.close()
            srv.close()


async def lose_poruke():
    """Malformed stream messages are skipped with a log line; the call goes on. A start without a usable body is
    refused before the agent."""
    with tempfile.TemporaryDirectory() as out:
        primljeno, start = [], []
        srv = await lazni_agent(primljeno, start, {1: ["kraj_agenta"]})
        c = await most(out, srv.sockets[0].getsockname()[1])
        try:
            ws = await c.ws_connect("/twilio/media")
            await ws.send_str("{not json")
            await ws.send_str(json.dumps({"event": "start", "start": "x"}))
            m = await asyncio.wait_for(ws.receive(), 5)
            proveri(m.type == WSMsgType.CLOSE and m.extra == "token" and not start,
                    "a start without a usable body: refused like a wrong token (no handler error), the agent is not "
                    "reached", f"{m.type} {m.data} {m.extra}")
            sid = "CA" + "9" * 32
            ws = await stream(c, sid, await zovi(c, sid))
            nazad: list = []
            slusalac = asyncio.ensure_future(slusaj(ws, nazad))
            izlaz = io.StringIO()
            with contextlib.redirect_stdout(izlaz):
                for losa in ("{not json", "[1, 2]", json.dumps({"event": "media", "media": {}}),
                             json.dumps({"event": "media", "media": {"payload": "%%%"}}),
                             json.dumps({"event": "media"})):
                    await ws.send_str(losa)
                await media(ws, b"\x7f" * audio.FRAME)
                await asyncio.wait_for(slusalac, 10)
            redom = [d["event"] for d in nazad]
            proveri(primljeno == [b"\x7f" * audio.FRAME] and redom == ["media", "mark"] and ws.closed,
                    "malformed messages are skipped: the next frame reaches the agent, the call ends normally",
                    f"{[len(f) for f in primljeno]} {redom}")
            log = izlaz.getvalue()
            proveri(log.count("preskocena poruka") == 2 and log.count("preskocen media") == 3,
                    "malformed messages: one log line each", log)
        finally:
            await c.close()
            srv.close()


async def prebacivanje_istice():
    """A transfer whose <Connect> action never comes (the caller hung up) is dropped after PREBACI_S."""
    stari = twilio_bridge.PREBACI_S
    twilio_bridge.PREBACI_S = 0.2
    with tempfile.TemporaryDirectory() as out:
        primljeno, start = [], []
        skript = {1: [{"ev": "prebacivanje", "seq": 1, "dezurni": "+381 64 111 2233", "sazetak": "Hitno."},
                      {"ev": "odgovor_odsviran", "seq": 1}]}
        srv = await lazni_agent(primljeno, start, skript)
        c = await most(out, srv.sockets[0].getsockname()[1])
        sid = "CA" + "a" * 32
        try:
            ws = await stream(c, sid, await zovi(c, sid))
            nazad: list = []
            slusalac = asyncio.ensure_future(slusaj(ws, nazad))
            await media(ws, b"\x7f" * audio.FRAME)
            await asyncio.wait_for(slusalac, 10)
            proveri(ws.closed and [d["event"] for d in nazad][-1] == "mark", "transfer: stream closed after the mark")
            await asyncio.sleep(0.4)
            proveri("<Hangup/>" in await posle(c, sid),
                    "a transfer not collected within PREBACI_S is dropped: the late action gets Hangup")
        finally:
            twilio_bridge.PREBACI_S = stari
            await c.close()
            srv.close()


async def ishod_zadatka():
    """The transfer task runs unawaited: its exception goes to the log, a cancellation is silent."""
    async def pada():
        raise RuntimeError("zatvaranje")

    async def visi():
        await asyncio.sleep(10)

    izlaz = io.StringIO()
    with contextlib.redirect_stdout(izlaz):
        t = asyncio.ensure_future(pada())
        t.add_done_callback(twilio_bridge._zapisi_ishod)
        await asyncio.sleep(0.05)
        u = asyncio.ensure_future(visi())
        u.add_done_callback(twilio_bridge._zapisi_ishod)
        await asyncio.sleep(0)
        u.cancel()
        await asyncio.sleep(0.05)
    log = izlaz.getvalue()
    proveri("prebacivanje nije uspelo: RuntimeError: zatvaranje" in log and log.count("\n") == 1,
            "transfer task: an exception is logged once, a cancellation is not", log)


def jwt_delovi(t: str) -> tuple[dict, dict]:
    z, telo, _ = t.split(".")
    return tuple(json.loads(base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))) for x in (z, telo))


def token_i_cilj():
    t = twilio_bridge.pristupni_token(API["TWILIO_ACCOUNT_SID"], API["TWILIO_API_KEY_SID"],
                                      API["TWILIO_API_KEY_SECRET"], API["TWILIO_TWIML_APP_SID"], "dezurni", 600,
                                      1767225600)
    proveri(t == TOKEN_VEKTOR, "access token: byte for byte the token of twilio-python AccessToken + VoiceGrant", t)
    proveri(twilio_bridge.dezurni_cilj(KLIJENT) == KLIJENT and twilio_bridge.dezurni_cilj("+1 202 555 0143") == DEZURNI,
            "--dezurni: client:<identity> kept, a number normalized to E.164")
    for los in ("client:", "client:dr-ana", "client:" + "a" * 122, "client:ana marija", "dezurni"):
        try:
            twilio_bridge.dezurni_cilj(los)
            proveri(False, f"--dezurni {los[:20]!r}... is refused")
        except ValueError:
            proveri(True, f"--dezurni {los[:20]!r}... is refused")
    os.environ["SEKRETAR_NASTAVKE_KLJUC"] = DEZURNI_KLJUC  # the same secret value for both pages
    proveri(twilio_bridge.DEZURNI_ULAZ.vrednost() != web_phone.VLASNIK.vrednost()
            and twilio_bridge.DEZURNI_ULAZ.kolacic != web_phone.VLASNIK.kolacic,
            "on-call cookie: its own name and value, never the owner-settings cookie even for the same secret")
    del os.environ["SEKRETAR_NASTAVKE_KLJUC"]
    proveri(twilio_bridge.dial(KLIJENT) == "<Dial><Client>dezurni_osmeh</Client></Dial>"
            and twilio_bridge.dial(DEZURNI) == f"<Dial>{DEZURNI}</Dial>",
            "Dial: <Client> for a browser, a number as is")
    proveri(twilio_bridge.dial(KLIJENT, 'Bol u zubu "od jutros" & otok <obraza>.')
            == "<Dial><Client><Identity>dezurni_osmeh</Identity><Parameter name=\"sazetak\" "
               "value='Bol u zubu \"od jutros\" &amp; otok &lt;obraza&gt;.'/></Client></Dial>"
            and twilio_bridge.dial(DEZURNI, "Hitno.") == f"<Dial>{DEZURNI}</Dial>"
            and twilio_bridge.dial(KLIJENT, " \n ") == "<Dial><Client>dezurni_osmeh</Client></Dial>",
            "Dial with a summary: escaped custom parameter for a browser; none for a number or an empty summary")
    rec = "otok obraza, "
    dugo = "Bol\n  u zubu; " + rec * 60
    vrednost = twilio_bridge.dial(KLIJENT, dugo).split('value="')[1].split('"/>')[0]
    proveri(len(vrednost) <= twilio_bridge.SAZETAK_MAX and vrednost.startswith("Bol u zubu; otok obraza")
            and vrednost.endswith("…") and (ceo := " ".join(dugo.split())).startswith(vrednost[:-1])
            and ceo[len(vrednost) - 1] in " ,",
            f"Dial with a summary: whitespace collapsed, cut at a word with an ellipsis: {vrednost[-30:]!r}")
    proveri(twilio_bridge._skrati("aaaa bbbb cccc", 10) == "aaaa bbbb…",
            "summary cut: a word that ends right at the limit is kept (the cut falls on the space after it)")
    proveri(twilio_bridge._skrati("x" * 500, 10) == "x" * 9 + "…" and twilio_bridge._skrati("kratko", 10) == "kratko",
            "summary cut: a word longer than the limit is cut hard, a short text stays as is")


async def prebacivanje_na(c: TestClient, sid: str, skript_srv) -> list:
    ws = await stream(c, sid, await zovi(c, sid))
    nazad: list = []
    slusalac = asyncio.ensure_future(slusaj(ws, nazad))
    await media(ws, b"\x7f" * audio.FRAME)
    await asyncio.wait_for(slusalac, 10)
    return nazad


PREBACI = {1: [{"ev": "prebacivanje", "seq": 1, "dezurni": "+381 64 111 2233", "sazetak": "Hitno."},
               {"ev": "odgovor_odsviran", "seq": 1}]}


async def klijent():
    """--dezurni client:<identity>: the transfer rings the on-call page, which signs in by its own link."""
    with tempfile.TemporaryDirectory() as out:
        primljeno, start = [], []
        srv = await lazni_agent(primljeno, start, PREBACI)
        c = await most(out, srv.sockets[0].getsockname()[1], KLIJENT)
        sid = "CA" + "b" * 32
        try:
            await prebacivanje_na(c, sid, srv)
            r = await c.post("/twilio/posle", data={"CallSid": sid})
            proveri(r.status == 403, "client mode: connect action without a signature 403")
            proveri(await posle(c, sid) == '<?xml version="1.0" encoding="UTF-8"?><Response><Dial><Client>'
                    '<Identity>dezurni_osmeh</Identity><Parameter name="sazetak" value="Hitno."/></Client></Dial>'
                    "</Response>", "client mode: the transfer is <Dial><Client> to the identity with the summary")
            kol = twilio_bridge.DEZURNI_ULAZ.kolacic
            tudja = f"__Host-sekretar_vlasnik={twilio_bridge.DEZURNI_ULAZ.vrednost().decode()}"
            for opis, put, zag in (("without the cookie", "/dezurni", {}),
                                   ("token without the cookie", "/dezurni/token", {}),
                                   ("wrong link secret", "/dezurni?d=" + "x" * 32, {}),
                                   ("messenger preview of the right link", "/dezurni?d=" + DEZURNI_KLJUC,
                                    {"User-Agent": "TelegramBot (like TwitterBot)"}),
                                   ("token with a forged cookie", "/dezurni/token", {"Cookie": f"{kol}={'0' * 64}"}),
                                   ("token with the owner-settings cookie name", "/dezurni/token",
                                    {"Cookie": tudja})):
                r = await c.get(put, headers=zag, allow_redirects=False)
                proveri(r.status == 403, f"on-call page, {opis}: 403", str(r.status))
            r = await c.get("/dezurni?d=" + DEZURNI_KLJUC, allow_redirects=False)
            telo = await r.text()
            k = r.cookies.get(kol)
            proveri(r.status == 200 and k is not None and k["httponly"] and k["secure"] and k["samesite"] == "Strict"
                    and 'location.replace("/dezurni")' in telo and DEZURNI_KLJUC not in telo
                    and DEZURNI_KLJUC not in k.value,
                    "on-call sign-in: 200, a Strict HttpOnly cookie that is not the secret, the page moves on "
                    "without it",
                    str(r.status))
            c.session.cookie_jar.clear()
            zag = {"Cookie": f"{kol}={k.value}"}
            r = await c.get("/dezurni", headers=zag)
            telo = await r.text()
            proveri(r.status == 200 and '<script src="/dezurni/sdk.js"></script>' in telo and "Twilio.Device" in telo
                    and r.headers.get("Cache-Control") == "no-store", "on-call page with the cookie: the SDK page")
            r = await c.get("/dezurni/token", headers=zag)
            d = await r.json()
            z, telo_t = jwt_delovi(d["token"])
            deo, potpis_t = d["token"].rsplit(".", 1)
            ocekivan = base64.urlsafe_b64encode(hmac.new(API["TWILIO_API_KEY_SECRET"].encode(), deo.encode(),
                                                         hashlib.sha256).digest()).rstrip(b"=").decode()
            proveri(r.headers.get("Cache-Control") == "no-store" and z["cty"] == "twilio-fpa;v=1"
                    and telo_t["grants"] == {"voice": {"incoming": {"allow": True},
                                                       "outgoing": {"application_sid": API["TWILIO_TWIML_APP_SID"]}},
                                             "identity": "dezurni_osmeh"}
                    and telo_t["iss"] == API["TWILIO_API_KEY_SID"] and telo_t["sub"] == API["TWILIO_ACCOUNT_SID"]
                    and telo_t["exp"] - telo_t["nbf"] == twilio_bridge.TOKEN_S == 600 and potpis_t == ocekivan,
                    "on-call token: identity of --dezurni, incoming allowed, 10 minutes, signed with the API key "
                    "secret",
                    json.dumps(telo_t))
            r = await c.get("/dezurni/sdk.js")
            proveri(r.status == 200 and await r.read() == open(twilio_bridge.SDK, "rb").read()
                    and r.content_type == "text/javascript", "the SDK file is served unchanged")
            stari = os.environ.pop("TWILIO_API_KEY_SECRET")
            putanja = os.environ.get("SEKRETAR_KLJUCEVI")
            os.environ["SEKRETAR_KLJUCEVI"] = os.path.join(out, "nema")
            izlaz = io.StringIO()
            with contextlib.redirect_stdout(izlaz):
                r = await c.get("/dezurni/token", headers=zag)
            proveri(r.status == 503 and "API key" in (await r.json())["greska"] and "token dezurnog" in izlaz.getvalue()
                    and API["TWILIO_API_KEY_SID"] not in izlaz.getvalue(),
                    "on-call token without the API key secret: 503 with the reason, a log line", str(r.status))
            os.environ["TWILIO_API_KEY_SECRET"] = stari
            if putanja is None:
                os.environ.pop("SEKRETAR_KLJUCEVI")
            else:
                os.environ["SEKRETAR_KLJUCEVI"] = putanja
            zurnal = open(os.path.join(out, "pristup.log"), encoding="utf-8").read()
            proveri(DEZURNI_KLJUC not in zurnal and k.value not in zurnal and "/dezurni\t200" in zurnal,
                    "access log: the on-call requests are written, the link secret and the cookie are not")
        finally:
            await c.close()
            srv.close()
    with tempfile.TemporaryDirectory() as out:
        c = await most(out, 9)
        try:
            r = await c.get("/dezurni?d=" + DEZURNI_KLJUC)
            proveri(r.status == 404, "number mode: there is no on-call page (404)", str(r.status))
        finally:
            await c.close()


async def pad_prebacivanja():
    """The transfer task fails inside the bridge (a real call path): the exception reaches the bridge log."""
    stari = twilio_bridge.TwilioPoziv._odsviraj

    async def pada(self):
        raise RuntimeError("tok je pukao")

    with tempfile.TemporaryDirectory() as out:
        primljeno, start = [], []
        srv = await lazni_agent(primljeno, start, PREBACI)
        c = await most(out, srv.sockets[0].getsockname()[1])
        twilio_bridge.TwilioPoziv._odsviraj = pada
        izlaz = io.StringIO()
        try:
            with contextlib.redirect_stdout(izlaz):
                ws = await stream(c, "CA" + "c" * 32, await zovi(c, "CA" + "c" * 32))
                await media(ws, b"\x7f" * audio.FRAME)
                for _ in range(100):
                    if "prebacivanje nije uspelo" in izlaz.getvalue():
                        break
                    await asyncio.sleep(0.05)
                await ws.close()
            proveri("prebacivanje nije uspelo: RuntimeError: tok je pukao" in izlaz.getvalue(),
                    "a failing transfer task in a call: the exception is in the bridge log", izlaz.getvalue()[-300:])
        finally:
            twilio_bridge.TwilioPoziv._odsviraj = stari
            await c.close()
            srv.close()


async def main():
    os.environ["SEKRETAR_TOKEN"] = "r" * 32
    os.environ["TWILIO_AUTH_TOKEN"] = TOKEN
    os.environ["SEKRETAR_DEZURNI_KLJUC"] = DEZURNI_KLJUC
    os.environ.update(API)
    token_i_cilj()
    potpis_vektor()
    await pristup()
    await poziv()
    await kraj_agenta()
    await kraj_agenta_dok_stize_zvuk()
    await bez_eha()
    await lose_poruke()
    await prebacivanje_istice()
    await ishod_zadatka()
    await klijent()
    await pad_prebacivanja()
    print(f"failures: {len(greske)}")
    sys.exit(1 if greske else 0)


if __name__ == "__main__":
    asyncio.run(main())
