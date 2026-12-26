"""Browser phone bridge (receptionist/web_phone.py) without an external network: secret-based access, frames in both
directions, call recording, one call at a time, the maximum call duration. The agent is a fake (websockets on
127.0.0.1).

Run: .venv/bin/python -m tests.web_phone   (exit code 1 on any failure)
"""
import asyncio
import contextlib
import glob
import hmac
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

import numpy as np
import websockets
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from receptionist import audio, call_bridge, settings, web_phone

KLJUC = "k" * 32
VLASNIK = "v" * 32  # the owner settings secret: its own, distinct from the call secret
greske: list[str] = []


def proveri(uslov: bool, opis: str, detalj: str = ""):
    print(("ok   " if uslov else "FAIL ") + opis + ("" if uslov or not detalj else f"  [{detalj}]"))
    if not uslov:
        greske.append(opis)


async def lazni_agent(primljeno: list, start: list, odbija: bool = False, posle_kraja_s: float = 0):
    """Fake agent: start message, "spreman", events for the text, mu-law frame echo. odbija: after the second frame the
    caller declined recording: a snimanje_iskljuceno event, then one more utterance and a calendar action.
    posle_kraja_s: that many seconds after "kraj" the agent appends the turn it heard (akcija, posle_kraja), like the
    agent's close (up to DOVRSI_POSLE_KRAJA_S)."""
    async def h(ws):
        start.append(json.loads(await ws.recv()))
        await ws.send(json.dumps({"ev": "spreman", "t": 0}))
        async for m in ws:
            if isinstance(m, bytes):
                primljeno.append(m)
                await ws.send(m)
                if len(primljeno) == 2:
                    for e in ({"ev": "stt_final", "text": "Koliko košta?"},
                              {"ev": "mozak_kraj", "seq": 1, "text": "Košta [ZAKAZI|x] 1500.", "prva": "Evo cene."},
                              {"ev": "pusten", "seq": 1}, {"ev": "zamena", "seq": 1, "text": "Zamena."},
                              {"ev": "vad_kraj"}):
                        await ws.send(json.dumps({**e, "t": 0}))
                if odbija and len(primljeno) == 2:
                    for e in ({"ev": "snimanje_iskljuceno", "seq": 2},
                              {"ev": "stt_final", "text": "Zovem se Ana, broj 0641112233."},
                              {"ev": "mozak_kraj", "seq": 3, "text": "Zapisala sam, Ana.", "prva": ""},
                              {"ev": "akcija", "seq": 3, "tag": "[ZAKAZI|Ana|0641112233|subota 10:00|dr Marković|x]",
                               "rezultat": "zakazano:dr Marković subota 10:00"}):
                        await ws.send(json.dumps({**e, "t": 0}))
            elif json.loads(m).get("type") == "kraj":
                if posle_kraja_s:
                    await asyncio.sleep(posle_kraja_s)
                    for e in ({"ev": "akcija", "seq": 1, "tag": "[ZAKAZI|Ana|0641112233|subota 10:00|dr Marković|x]",
                               "rezultat": "zakazano:dr Marković subota 10:00"},
                              {"ev": "posle_kraja", "seq": 1, "ishod": "dovrsen"}):
                        await ws.send(json.dumps({**e, "t": 0}))
                break
    return await websockets.serve(h, "127.0.0.1", 0)


async def klijent(out: str, agent_port: int, max_min: float = 15.0, konfig: str | None = "K10P"):
    app = web_phone.aplikacija(f"ws://127.0.0.1:{agent_port}", konfig, out, max_min)
    c = TestClient(TestServer(app))
    await c.start_server()
    return c


async def pristup():
    with tempfile.TemporaryDirectory() as out:
        srv = await lazni_agent([], [])
        c = await klijent(out, srv.sockets[0].getsockname()[1])
        try:
            proveri((await c.get("/")).status == 403, "page without a key: 403")
            proveri((await c.get("/?k=" + KLJUC[:-1] + "x")).status == 403, "page with a wrong key: 403")
            proveri((await c.get("/ws")).status == 403, "ws without a key: 403")
            proveri((await c.get("/README.md?k=" + KLJUC)).status == 404, "another path of the bridge: 404")
            r = await c.get("/?k=" + KLJUC)
            proveri(r.status == 200 and "getUserMedia" in await r.text(), "page with the key: 200")
            # a non-ASCII key gives 403, not 500 (compare_digest on str raised TypeError); a messenger link preview with
            # the correct key gives 403 (a TelegramBot used to receive the page)
            proveri((await c.get("/?k=" + KLJUC[:-1] + "ž")).status == 403, "key with non-ASCII: 403, not 500")
            proveri((await c.get("/?k=" + KLJUC, headers={"User-Agent": "TelegramBot (like TwitterBot)"})).status == 403,
                    "Telegram preview with the correct key: 403")
            zurnal = open(os.path.join(out, "pristup.log"), encoding="utf-8").read()
            proveri(zurnal.count("\n") == 7 and "\t403\t" in zurnal and "\t404\t" in zurnal and KLJUC not in zurnal,
                    "access log: one line per request, the status code, no secret in the log")
        finally:
            await c.close()
            srv.close()


async def poziv():
    with tempfile.TemporaryDirectory() as out:
        primljeno, start = [], []
        srv = await lazni_agent(primljeno, start)
        c = await klijent(out, srv.sockets[0].getsockname()[1])
        try:
            ws = await c.ws_connect("/ws?k=" + KLJUC + "&tel=0641112233")
            m = await ws.receive()
            proveri(json.loads(m.data).get("ev") == "spreman", "the browser receives \"spreman\"")
            drugi = await c.get("/ws?k=" + KLJUC)
            proveri(drugi.status == 409, "a second call while busy: 409")
            # 400 speech samples: the agent gets 2 full frames of 160, the remaining 80 wait for the next chunk
            ton = (np.sin(np.arange(400) / 3) * 8000).astype("<i2")
            await ws.send_bytes(ton.tobytes())
            nazad, prikaz = [], []
            while len(nazad) < 2 or len(prikaz) < 4:
                m = await asyncio.wait_for(ws.receive(), 3)
                (nazad if m.type == WSMsgType.BINARY else prikaz).append(m.data)
            proveri(len(primljeno) == 2 and all(len(f) == audio.FRAME for f in primljeno),
                    "the agent received 2 mu-law frames of 160 bytes")
            proveri(start and start[0].get("konfig") == "K10P" and start[0]["telefon"] == "0641112233"
                    and start[0]["token"] == "t" * 32, "start message to the agent: configuration, caller number, run token")
            proveri(all(len(b) == 2 * audio.FRAME for b in nazad), "the browser gets agent frames as 16-bit PCM of 160 samples")
            ok = np.frombuffer(nazad[0], "<i2")
            proveri(np.max(np.abs(ok.astype(int) - ton[:160])) < 600, "audio round trip matches (mu-law)")
            evs = [json.loads(p)["ev"] for p in prikaz]
            proveri(evs == ["stt_final", "mozak_kraj", "pusten", "zamena"], f"the browser gets display events only: {evs}")
            await ws.send_str(json.dumps({"type": "kraj"}))
            await ws.close()
            await asyncio.sleep(0.3)
            d = [os.path.join(out, x) for x in os.listdir(out) if x.startswith("poziv_")]
            proveri(len(d) == 1, "call directory created")
            govor = open(os.path.join(d[0], "govor.tsv"), encoding="utf-8").read()
            proveri(govor == "zvonjac\tKoliko košta?\nagent\tEvo cene. Košta [ZAKAZI|x] 1500.\nagent_zamena\tZamena.\n",
                    "govor.tsv: utterances of both sides, the quick phrase of the turn before the brain text", repr(govor))
            ev = [json.loads(x) for x in open(os.path.join(d[0], "dogadjaji.jsonl"), encoding="utf-8")]
            proveri(len(ev) == 6 and all("_t_rx" in e for e in ev), "dogadjaji.jsonl: all agent events")
            proveri(os.path.getsize(os.path.join(d[0], "razgovor.wav")) > 2 * 2 * audio.FRAME, "razgovor.wav is written")
        finally:
            await c.close()
            srv.close()


async def itog_posle_kraja():
    """After "kraj" the bridge waits for the agent's result for DOVRSI_POSLE_KRAJA_S + 1 s. With a fixed 3 s wait the
    result of the turn that was heard, appended later, never reached dogadjaji.jsonl, the only trace of a booking."""
    from receptionist.config import DOVRSI_POSLE_KRAJA_S
    kasni = 4.5
    proveri(3 < kasni < DOVRSI_POSLE_KRAJA_S + 1, f"probe: the agent appends after {kasni} s (more than 3 s, within the limit)")
    with tempfile.TemporaryDirectory() as out:
        srv = await lazni_agent([], [], posle_kraja_s=kasni)
        c = await klijent(out, srv.sockets[0].getsockname()[1])
        try:
            ws = await c.ws_connect("/ws?k=" + KLJUC + "&tel=0641112233")
            await ws.receive()
            await ws.send_str(json.dumps({"type": "kraj"}))
            await ws.close()
            put, ev = None, []
            for _ in range(int((DOVRSI_POSLE_KRAJA_S + 3) / 0.1)):
                d = [os.path.join(out, x) for x in os.listdir(out) if x.startswith("poziv_")]
                if d and os.path.exists(put := os.path.join(d[0], "dogadjaji.jsonl")):
                    ev = [json.loads(x)["ev"] for x in open(put, encoding="utf-8")]
                    break
                await asyncio.sleep(0.1)
            proveri(ev[-2:] == ["akcija", "posle_kraja"], f"the agent result {kasni} s after \"kraj\" is in the call log: {ev}")
        finally:
            await c.close()
            srv.close()


async def max_trajanje():
    with tempfile.TemporaryDirectory() as out:
        srv = await lazni_agent([], [])
        c = await klijent(out, srv.sockets[0].getsockname()[1], max_min=0.5 / 60)
        try:
            ws = await c.ws_connect("/ws?k=" + KLJUC)
            await ws.receive()
            m = await asyncio.wait_for(ws.receive(), 3)
            proveri(m.type == WSMsgType.CLOSE and m.extra == "max_trajanje", "the call closes itself at the time limit")
            proveri((await c.get("/?k=" + KLJUC)).status == 200, "the bridge still answers after a close at the time limit")
        finally:
            await c.close()
            srv.close()


async def kraj_agenta():
    """The agent hangs up by itself (agent._zavrsi_poziv: "passing to a colleague" after a vendor or recognition
    failure): the bridge closes the browser call with a reason and writes the call log with the colleague handoff.
    Otherwise the browser would stay open and the caller would hang in silence (_od_agenta ending quietly)."""
    async def h(ws):
        await ws.recv()
        for e in ({"ev": "spreman"}, {"ev": "zamena", "seq": 3, "fraza": "greska", "text": "Izvinite..."},
                  {"ev": "poruka_kolegi", "seq": 3, "razlog": "vendor", "broj_iz_govora": "0642223344", "replike": ["x"]},
                  {"ev": "kraj_agenta", "razlog": "vendor"}):
            await ws.send(json.dumps({**e, "t": 0}))
        await ws.close(1000, "kraj_agenta")

    with tempfile.TemporaryDirectory() as out:
        srv = await websockets.serve(h, "127.0.0.1", 0)
        c = await klijent(out, srv.sockets[0].getsockname()[1])
        try:
            ws = await c.ws_connect("/ws?k=" + KLJUC)
            m = None
            for _ in range(10):
                m = await asyncio.wait_for(ws.receive(), 3)
                if m.type in (WSMsgType.CLOSE, WSMsgType.CLOSED):
                    break
            await asyncio.sleep(0.2)
            dog = glob.glob(os.path.join(out, "poziv_*", "dogadjaji.jsonl"))
            ev = [json.loads(x)["ev"] for x in open(dog[0], encoding="utf-8")] if dog else []
            proveri(m is not None and m.type == WSMsgType.CLOSE and m.extra == "kraj_agenta"
                    and "poruka_kolegi" in ev and "kraj_agenta" in ev,
                    "agent hung up: the browser call is closed with reason kraj_agenta, the log holds the colleague handoff",
                    f"{m and (m.type, m.extra)} {ev}")
        finally:
            await c.close()
            srv.close()


async def stt_pao_kljuc():
    """The ElevenLabs key is revoked mid-call and recognition cannot come up (stt_pao). The bridge drops the key-check
    cache (the owner page re-checks instead of showing the key as valid for 10 minutes), and the banner names a key
    refusal rather than "the vendor closed the connection". Control: a call without a failure leaves the cache alone."""
    import time as _time
    otkaz = ({"ev": "spreman"}, {"ev": "stt_pokusaj", "pokusaj": 3,
                                 "greska": "ScribeOdbijen: auth_error: You must be authenticated to use this endpoint."},
             {"ev": "stt_pao", "pokusaja": 3}, {"ev": "poruka_kolegi", "seq": None, "razlog": "stt_pao", "replike": []},
             {"ev": "kraj_agenta", "razlog": "stt_pao"})
    for dogadjaji, sbros in ((otkaz, True), (({"ev": "spreman"}, {"ev": "kraj_agenta", "razlog": "zbogom"}), False)):
        async def h(ws, dogadjaji=dogadjaji):
            await ws.recv()
            for e in dogadjaji:
                await ws.send(json.dumps({**e, "t": 0}))
            await ws.close(1000, "kraj_agenta")

        with tempfile.TemporaryDirectory() as out:
            srv = await websockets.serve(h, "127.0.0.1", 0)
            c = await klijent(out, srv.sockets[0].getsockname()[1])
            settings._kes["t"] = _time.monotonic()
            try:
                ws = await c.ws_connect("/ws?k=" + KLJUC)
                for _ in range(10):
                    m = await asyncio.wait_for(ws.receive(), 3)
                    if m.type in (WSMsgType.CLOSE, WSMsgType.CLOSED):
                        break
                await asyncio.sleep(0.2)
                s = call_bridge.procitaj_sboj(out)
                if sbros:
                    proveri(settings._kes["t"] is None and s is not None and s["razlog"].startswith("the vendor does not accept the key")
                            and s["korak"] == call_bridge.KORAK["raspoznavanje"],
                            "recognition did not come up (stt_pao, auth_error): the key-check cache is dropped, the banner is a key refusal",
                            f"{settings._kes['t']} {s}")
                else:
                    proveri(settings._kes["t"] is not None and s is None, "call without a failure: the key-check cache is kept",
                            f"{settings._kes['t']} {s}")
            finally:
                settings._kes["t"] = None
                await c.close()
                srv.close()


async def odbija_snimanje():
    """The caller declined recording mid-call: there is no razgovor.wav (what was recorded before the refusal is not
    kept either), the log and the utterances after the refusal hold no conversation text, and the appointment data
    stays."""
    with tempfile.TemporaryDirectory() as out:
        primljeno, start = [], []
        srv = await lazni_agent(primljeno, start, odbija=True)
        c = await klijent(out, srv.sockets[0].getsockname()[1])
        try:
            ws = await c.ws_connect("/ws?k=" + KLJUC + "&tel=0641112233")
            await ws.receive()
            ton = (np.sin(np.arange(400) / 3) * 8000).astype("<i2")
            await ws.send_bytes(ton.tobytes())
            prikaz = []
            while len(prikaz) < 6:
                m = await asyncio.wait_for(ws.receive(), 3)
                if m.type != WSMsgType.BINARY:
                    prikaz.append(m.data)
            await ws.send_bytes(ton.tobytes())  # speech after the refusal
            await asyncio.sleep(0.2)
            await ws.send_str(json.dumps({"type": "kraj"}))
            await ws.close()
            await asyncio.sleep(0.3)
            d = [os.path.join(out, x) for x in os.listdir(out) if x.startswith("poziv_")][0]
            proveri(not os.path.exists(os.path.join(d, "razgovor.wav")), "recording declined: no razgovor.wav")
            ev = [json.loads(x) for x in open(os.path.join(d, "dogadjaji.jsonl"), encoding="utf-8")]
            i = next(i for i, e in enumerate(ev) if e["ev"] == "snimanje_iskljuceno")
            posle = ev[i + 1:]
            proveri(posle and not any("text" in e for e in posle), f"recording declined: no text in the log after the refusal: {posle}")
            proveri(any(e.get("rezultat") == "zakazano:dr Marković subota 10:00" and "0641112233" in e.get("tag", "")
                        for e in posle), "recording declined: the appointment data stays in the log")
            govor = open(os.path.join(d, "govor.tsv"), encoding="utf-8").read()
            proveri("Ana" not in govor and "Koliko košta?" in govor, f"recording declined: govor.tsv has no utterances after the refusal: {govor!r}")
        finally:
            await c.close()
            srv.close()


async def _lazna_provera(ime, model, sesija):
    """Key check without a network: Gemini has no key, the others are accepted (the decision and the texts belong to nastavke)."""
    if ime == "GEMINI_API_KEY":
        return {"kljuc": ime, "model": model, "ok": False, "kod": "nema_kljuca", "poruka": "No Google Gemini key on the server."}
    return {"kljuc": ime, "model": model, "ok": True, "kod": "ok", "poruka": ""}


async def nastavke_most():
    """Owner settings: variants by keys, saving through the same module with refusals in words; without --konfig the
    call engine is the setting read at the start of EVERY call; a broken setting means the call does not start; an
    explicit --konfig wins over the setting. Who is allowed to change it: nastavke_pristup."""
    stara = settings.proveri_kljuc
    settings.proveri_kljuc = _lazna_provera
    settings._kes.update(t=None, kada=None, rez=None)
    try:
        with tempfile.TemporaryDirectory() as out:
            put = os.path.join(out, "cfg", "settings.json")
            os.environ["SEKRETAR_NASTAVKE"] = put
            start = []
            srv = await lazni_agent([], start)
            c = await klijent(out, srv.sockets[0].getsockname()[1], konfig=None)
            try:
                h = await vlasnik(c)
                d = await (await c.get("/nastavke/stanje", headers=h)).json()
                t, v = d["trenutno"], {x["dvizhok"]: x for x in d["varijante"]}
                proveri(t["vrednost"] == settings.PODRAZUMEVANO and t["podrazumevano"] and t["fiksno"] is None
                        and t["opis"].startswith("Cascade"), "GET: the current one is the default, no explicit configuration", str(t))
                proveri(list(v) == ["kaskada", "openai_rt", "openai_polu", "gemini_live"]
                        and not v["gemini_live"]["modeli"][0]["ok"] and v["openai_rt"]["modeli"][1]["ok"]
                        and v["gemini_live"]["modeli"][0]["poruka"] == "No Google Gemini key on the server.",
                        "GET: variants with availability by keys and the reason in words")
                r = await c.post("/nastavke/stanje", headers=h, json={"dvizhok": "gemini_live"})
                j = await r.json()
                proveri(r.status == 400 and not j["ok"] and j["poruka"] == "Not saved: No Google Gemini key on the server."
                        and not os.path.exists(put), "POST of an engine without a key: 400, reason in words, no file", str(j))
                r = await c.post("/nastavke/stanje", headers=h, json={"dvizhok": "openai_rt", "model": "gpt-4"})
                proveri(r.status == 400 and (await r.json())["kod"] == "nepoznat_model", "POST of a model not in the catalog: 400")
                r = await c.post("/nastavke/stanje", data="ne json", headers={**h, "Content-Type": "application/json"})
                proveri(r.status == 400 and (await r.json())["kod"] == "nije_json", "POST that is not JSON: 400")
                r = await c.post("/nastavke/stanje", data="x" * 5000, headers={**h, "Content-Type": "application/json"})
                proveri(r.status == 413 and not os.path.exists(put), "POST over 4 KB: 413")
                r = await c.post("/nastavke/stanje", headers=h, json={"dvizhok": "openai_rt", "model": "gpt-realtime-2.1"})
                j = await r.json()
                proveri(r.status == 200 and j["ok"] and j["trenutno"]["vrednost"] == {"dvizhok": "openai_rt",
                                                                                    "model": "gpt-realtime-2.1"}
                        and not j["trenutno"]["podrazumevano"], "POST of a valid value: 200, the current one is the saved one", str(j))
                sha1 = settings.procitaj(put)[1]["sha256"]

                async def zvoni():
                    ws = await c.ws_connect("/ws?k=" + KLJUC)
                    m = json.loads((await ws.receive()).data)
                    await ws.send_str(json.dumps({"type": "kraj"}))
                    await ws.close()
                    await asyncio.sleep(0.2)
                    return m
                await zvoni()
                n1 = start[-1].get("nastavke")
                proveri("konfig" not in start[-1] and n1 and n1["vrednost"] == {"dvizhok": "openai_rt",
                                                                                "model": "gpt-realtime-2.1"}
                        and n1["sha256"] == sha1 and n1["put"] == put,
                        "call without --konfig: the agent gets the setting and its source (path, file sha256)", str(start[-1])[:200])
                await c.post("/nastavke/stanje", headers=h, json={"dvizhok": "openai_polu"})
                await zvoni()
                n2 = start[-1]["nastavke"]
                proveri(n2["vrednost"] == {"dvizhok": "openai_polu", "model": "gpt-realtime-2.1-mini"} and n2["sha256"] != sha1,
                        "setting changed between calls: the next call uses the new engine (the file is read per call)")
                open(put, "w").write('{"dvizhok": "kaskada"')
                pre = len(start)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    ws = await c.ws_connect("/ws?k=" + KLJUC)
                    x = await ws.receive()
                    await ws.close()
                m = json.loads(x.data) if x.type == WSMsgType.TEXT else {"tip": str(x.type)}
                proveri(m.get("ev") == "greska_nastavki" and m.get("text") == web_phone.NEDOSTUPNO and len(start) == pre
                        and "is not readable (JSONDecodeError)" in buf.getvalue(),
                        "broken setting JSON: the call does not start (no silent default), the reason is in the bridge log", str(m))
                d = await (await c.get("/nastavke/stanje", headers=h)).json()
                proveri(d["trenutno"]["vrednost"] is None and "save the setting again" in d["trenutno"]["greska"].lower(),
                        "GET with a broken setting: the owner gets the reason in words instead of the current value")
            finally:
                await c.close()
                srv.close()
            start = []
            srv = await lazni_agent([], start)
            c = await klijent(out, srv.sockets[0].getsockname()[1], konfig="K9PG")
            try:
                settings.proveri_kljuc = _lazna_provera
                h = await vlasnik(c)
                await c.post("/nastavke/stanje", headers=h, json={"dvizhok": "kaskada"})
                d = await (await c.get("/nastavke/stanje", headers=h)).json()
                proveri(d["trenutno"]["fiksno"] == "K9PG", "explicit --konfig: the page sees that the setting has no effect")
                ws = await c.ws_connect("/ws?k=" + KLJUC)
                await ws.receive()
                await ws.send_str(json.dumps({"type": "kraj"}))
                await ws.close()
                await asyncio.sleep(0.2)
                proveri(bool(start) and start[-1].get("konfig") == "K9PG" and "nastavke" not in start[-1],
                        "explicit --konfig wins over the setting: the agent gets the configuration name")
            finally:
                await c.close()
                srv.close()
    finally:
        settings.proveri_kljuc = stara
        os.environ.pop("SEKRETAR_NASTAVKE", None)


async def vlasnik(c) -> dict:
    """Owner login by their link: 200, a cookie and a page that itself moves on to /nastavke without the secret (not a
    303: a cross-site 303 would not carry the Strict cookie); returns the request headers for the settings page (the
    cookie and an Origin of the own host). The client cookie jar is cleared so every request carries exactly what is
    set explicitly."""
    r = await c.get("/nastavke?n=" + VLASNIK, allow_redirects=False)
    kol = r.cookies.get(web_phone.KOLACIC)
    telo = await r.text()
    proveri(r.status == 200 and "Location" not in r.headers and kol is not None
            and 'location.replace("/nastavke")' in telo and VLASNIK not in telo,
            "owner login: 200, the cookie is set, the page itself moves on to /nastavke without the secret",
            f"{r.status} {r.headers.get('Location')}")
    c.session.cookie_jar.clear()
    return {"Cookie": f"{web_phone.KOLACIC}={kol.value}", "Origin": str(c.make_url("")).rstrip("/")}


async def nastavke_pristup():
    """Who may change the setting: a caller with the call link neither sees nor changes settings; the owner logs in with
    their own link and then uses a cookie (the secret never stays in URLs); writes accept only JSON with the own
    Origin; a caller facing a broken setting gets a generic phrase without a path or vendor names."""
    stara = settings.proveri_kljuc
    settings.proveri_kljuc = _lazna_provera
    settings._kes.update(t=None, kada=None, rez=None)
    try:
        with tempfile.TemporaryDirectory() as out:
            put = os.path.join(out, "cfg", "settings.json")
            os.environ["SEKRETAR_NASTAVKE"] = put
            start = []
            srv = await lazni_agent([], start)
            c = await klijent(out, srv.sockets[0].getsockname()[1], konfig=None)
            try:
                svoj = str(c.make_url("")).rstrip("/")
                html = await (await c.get("/?k=" + KLJUC)).text()
                proveri("/nastavke" not in html and "Call settings" not in html and "getUserMedia" in html,
                        "phone page: no settings block and no requests to /nastavke")
                telo = {"dvizhok": "openai_rt", "model": "gpt-realtime-2.1"}
                for opis, r in (
                    ("call secret: settings page ?k=", await c.get("/nastavke?k=" + KLJUC, allow_redirects=False)),
                    ("call secret used as the owner secret ?n=", await c.get("/nastavke?n=" + KLJUC, allow_redirects=False)),
                    ("call secret: settings data", await c.get("/nastavke/stanje?k=" + KLJUC)),
                    ("call secret: save (JSON, own Origin)",
                     await c.post("/nastavke/stanje?k=" + KLJUC, json=telo, headers={"Origin": svoj})),
                    ("no secret: settings page", await c.get("/nastavke")),
                    ("wrong owner secret", await c.get("/nastavke?n=" + VLASNIK[:-1] + "x", allow_redirects=False)),
                    ("owner secret with non-ASCII", await c.get("/nastavke?n=" + VLASNIK[:-1] + "ž", allow_redirects=False)),
                    ("Telegram preview of the owner link", await c.get("/nastavke?n=" + VLASNIK, allow_redirects=False,
                                                                        headers={"User-Agent": "TelegramBot"})),
                    ("owner secret in the data URL (no cookie)", await c.get("/nastavke/stanje?n=" + VLASNIK)),
                    ("owner secret in the save URL (no cookie)",
                     await c.post("/nastavke/stanje?n=" + VLASNIK, json=telo, headers={"Origin": svoj})),
                    ("cookie with a foreign value", await c.get("/nastavke/stanje",
                                                             headers={"Cookie": f"{web_phone.KOLACIC}={'0' * 64}"})),
                    # the caller knows their own secret: a cookie derived from it must not open the settings
                    ("cookie derived from the call secret", await c.get("/nastavke/stanje", headers={"Cookie": f"{web_phone.KOLACIC}="
                     + hmac.new(KLJUC.encode(), b"receptionist-nastavke-kolacic", "sha256").hexdigest()})),
                ):
                    proveri(r.status == 403, f"{opis}: 403", str(r.status))
                c.session.cookie_jar.clear()
                proveri(not os.path.exists(put), "no settings file after the refusals")

                # a click on the owner link on a foreign site (mail, Telegram Web): the login is still 200 with a hop page, and
                # the hop to /nastavke is a navigation of the own page, so the browser sends the Strict cookie
                r = await c.get("/nastavke?n=" + VLASNIK, allow_redirects=False,
                                headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                                         "Referer": "https://mail.example/inbox"})
                proveri(r.status == 200 and r.cookies.get(web_phone.KOLACIC) is not None
                        and 'location.replace("/nastavke")' in await r.text(),
                        "click from a foreign site: login 200 with a hop page and the cookie, not 303", str(r.status))
                c.session.cookie_jar.clear()
                r = await c.get("/nastavke?n=" + VLASNIK, allow_redirects=False)
                sc = r.headers.get("Set-Cookie", "")
                atr = {a.strip().split("=")[0].lower() for a in sc.split(";")[1:]}
                proveri({"httponly", "secure", "samesite", "path"} <= atr and "SameSite=Strict" in sc and "Path=/" in sc
                        and "Domain" not in sc and VLASNIK not in sc and r.headers.get("Referrer-Policy") == "no-referrer"
                        and r.headers.get("Cache-Control") == "no-store",
                        "owner cookie: HttpOnly, Secure, SameSite=Strict, Path=/, no Domain, not the secret itself; "
                        "Referrer-Policy no-referrer, Cache-Control no-store (a login response with the secret in the URL is not cached)",
                        sc + " | Cache-Control: " + str(r.headers.get("Cache-Control")))
                h = await vlasnik(c)
                r = await c.get("/nastavke", headers=h)
                stranica = await r.text()
                proveri(r.status == 200 and "Call settings" in stranica and r.headers.get("Referrer-Policy") == "no-referrer"
                        and r.headers.get("Cache-Control") == "no-store",
                        "settings page by cookie: 200, Referer and cache closed")
                d = await (await c.get("/nastavke/stanje", headers=h)).json()
                proveri(d["trenutno"]["vrednost"] == settings.PODRAZUMEVANO and isinstance(d["provereno"], float),
                        "settings data by cookie: the current value and the key check time", str(d)[:200])

                for opis, zag, kod, poruka in (
                    ("POST without Origin", {"Cookie": h["Cookie"]}, 403, "tudji_origin"),
                    ("POST with a foreign Origin", {**h, "Origin": "https://evil.example"}, 403, "tudji_origin"),
                    ("POST with an Origin of a neighbouring port", {**h, "Origin": svoj.rsplit(":", 1)[0] + ":1"}, 403, "tudji_origin"),
                ):
                    r = await c.post("/nastavke/stanje", json=telo, headers=zag)
                    j = await r.json()
                    proveri(r.status == kod and j["kod"] == poruka and not os.path.exists(put), f"{opis}: {kod}, no file",
                            str(j))
                for ct in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x"):
                    r = await c.post("/nastavke/stanje", data=json.dumps(telo), headers={**h, "Content-Type": ct})
                    proveri(r.status == 415 and (await r.json())["kod"] == "nije_json" and not os.path.exists(put),
                            f"POST {ct.split(';')[0]} (a simple cross-site request): 415, no file")
                # Origin scheme: behind a tunnel the browser is on https, the bridge sees http and X-Forwarded-Proto: https
                host = svoj.split("://", 1)[1]
                for opis, zag in (("Origin https on a direct http connection", {**h, "Origin": "https://" + host}),
                                  ("behind a tunnel: Origin http with X-Forwarded-Proto https",
                                   {**h, "Origin": "http://" + host, "X-Forwarded-Proto": "https"})):
                    r = await c.post("/nastavke/stanje", json=telo, headers=zag)
                    proveri(r.status == 403 and (await r.json())["kod"] == "tudji_origin" and not os.path.exists(put),
                            f"{opis}: the scheme is not the own one: 403, no file")
                r = await c.post("/nastavke/stanje", json={"dvizhok": ["kaskada"]}, headers=h)
                j = await r.json() if r.content_type == "application/json" else {"kod": None, "status": r.status}
                proveri(r.status == 400 and j["kod"] == "nije_tekst" and not os.path.exists(put),
                        "POST of an engine as a list: 400 in words, not 500", str(j))
                r = await c.post("/nastavke/stanje", json=telo, headers={**h, "Origin": "https://" + host,
                                                                          "X-Forwarded-Proto": "https"})
                proveri(r.status == 200 and (await r.json())["ok"] and settings.procitaj(put)[0] == telo,
                        "behind a tunnel: Origin https with X-Forwarded-Proto https is saved")
                os.remove(put)
                r = await c.post("/nastavke/stanje", json=telo, headers=h)
                proveri(r.status == 200 and (await r.json())["ok"] and settings.procitaj(put)[0] == telo,
                        "owner: POST of JSON with the own Origin by cookie is saved")

                open(put, "w").write('{"dvizhok": "grok"}')
                pre = len(start)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    ws = await c.ws_connect("/ws?k=" + KLJUC)
                    x = await ws.receive()
                    await ws.close()
                m = json.loads(x.data) if x.type == WSMsgType.TEXT else {"tip": str(x.type)}
                proveri(m.get("ev") == "greska_nastavki" and m.get("text") == web_phone.NEDOSTUPNO and len(start) == pre
                        and put not in m["text"] and not any(s in m["text"] for s in ("grok", "kaskada", "Gemini", "OpenAI")),
                        "broken setting: the caller gets a generic phrase without the file path and vendor names", str(m))
                proveri("greska_nastavki fajl_neispravan" in buf.getvalue() and "grok" in buf.getvalue(),
                        "broken setting: the reason is in the bridge log", buf.getvalue()[-200:])
                d = await (await c.get("/nastavke/stanje", headers=h)).json()
                proveri(d["trenutno"]["vrednost"] is None and put in d["trenutno"]["greska"],
                        "the owner sees the reason of the broken setting with the file path")
            finally:
                await c.close()
                srv.close()
            c = await klijent(out, 1, konfig="K9PG")
            try:
                os.remove(put)
                d = await (await c.get("/nastavke/stanje", headers=await vlasnik(c))).json()
                t = d["trenutno"]
                proveri(t["fiksno"] == "K9PG" and t["fiksno_opis"] == "Gemini Live: speech to speech, model "
                        + web_phone.KONFIGI["K9PG"].gem_model and t["opis"].startswith("Cascade"),
                        "with --konfig: the actual call engine is shown apart from the saved setting", str(t))
            finally:
                await c.close()
    finally:
        settings.proveri_kljuc = stara
        os.environ.pop("SEKRETAR_NASTAVKE", None)


async def strana_nastavke():
    """Owner settings page: requests to /nastavke/stanje without a secret in the URL, server data only via textContent;
    the "Now" line with --konfig shows the actual engine. The phone page only shows the setting refusal as worded by
    the server."""
    html = open(web_phone.STRANA_NASTAVKI, encoding="utf-8").read()
    proveri('const nUrl = "/nastavke/stanje";' in html and 'method: "POST"' in html and '"?osvezi=1"' in html
            and "location.search" not in html and "?n=" not in html,
            "settings page: GET/POST /nastavke/stanje, re-check, no secret in the URLs")
    proveri('"Calls currently run on: " + t.fiksno_opis' in html, "settings page: the \"Now\" line with --konfig shows the actual engine")
    proveri("innerHTML" not in html, "settings page: server strings are not inserted as HTML")
    zv = open(web_phone.STRANA, encoding="utf-8").read()
    proveri('m.ev === "greska_nastavki"' in zv and "/nastavke" not in zv,
            "phone page: shows the setting refusal as worded by the server, does not call the settings")
    # the page scripts parse (a duplicate const/let declaration is a SyntaxError that left the settings page stuck on
    # its "checking keys" text); node is required, without it the check fails rather than being skipped
    ulaz = open(web_phone.STRANA_ULAZA, encoding="utf-8").read()
    proveri('location.replace("/nastavke")' in ulaz and 'href="/nastavke"' in ulaz and "location.search" not in ulaz,
            "login page: moves on to /nastavke by itself (and has a link), does not read the secret URL")
    for ime, tekst in (("settings", html), ("phone", zv), ("login", ulaz)):
        js = tekst.split("<script>", 1)[1].rsplit("</script>", 1)[0]
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
            f.write(js)
        try:
            r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True) if shutil.which("node") else None
        finally:
            os.unlink(f.name)
        proveri(r is not None and r.returncode == 0, f"the {ime} page script parses (node --check)",
                "node not found" if r is None else r.stderr[-300:])


async def prazan_sekret_vlasnika():
    """The owner secret is missing from the environment or empty: login and cookie are closed to everyone, including an
    empty ?n= and an empty cookie (defence in depth: main never starts such a bridge)."""
    staro = os.environ.get("SEKRETAR_NASTAVKE_KLJUC")
    with tempfile.TemporaryDirectory() as out:
        c = await klijent(out, 1, konfig=None)
        try:
            for vrednost in ("", None):
                if vrednost is None:
                    os.environ.pop("SEKRETAR_NASTAVKE_KLJUC", None)
                else:
                    os.environ["SEKRETAR_NASTAVKE_KLJUC"] = vrednost
                ime = "empty" if vrednost == "" else "missing"
                # a cookie anyone can compute: HMAC with an empty key (no secret means an empty key)
                prazan = hmac.new(b"", b"receptionist-nastavke-kolacic", "sha256").hexdigest()
                for put, zag in (("/nastavke?n=", {}), ("/nastavke?n=x", {}), ("/nastavke", {"Cookie": f"{web_phone.KOLACIC}="}),
                                 ("/nastavke/stanje", {"Cookie": f"{web_phone.KOLACIC}="}),
                                 ("/nastavke", {"Cookie": f"{web_phone.KOLACIC}={prazan}"}),
                                 ("/nastavke/stanje", {"Cookie": f"{web_phone.KOLACIC}={prazan}"})):
                    r = await c.get(put, headers=zag, allow_redirects=False)
                    proveri(r.status == 403 and web_phone.KOLACIC not in r.headers.get("Set-Cookie", ""),
                            f"owner secret {ime}: {put} {'with an empty cookie ' if zag else ''}gives 403", str(r.status))
                    c.session.cookie_jar.clear()
        finally:
            await c.close()
            os.environ["SEKRETAR_NASTAVKE_KLJUC"] = staro


def pokretanje():
    """The bridge main does not start without an owner secret, with a short secret or one equal to the call secret, or
    with an unknown configuration: the process exits with a reason before listening on the port."""
    koren = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    dobar = {"SEKRETAR_TOKEN": "t" * 32, "SEKRETAR_TELEFON_KLJUC": "k" * 32, "SEKRETAR_NASTAVKE_KLJUC": "v" * 32}
    with tempfile.TemporaryDirectory() as out:
        for opis, izmena, argv, ocekuje in (
            ("no owner secret", {"SEKRETAR_NASTAVKE_KLJUC": None}, [], "SEKRETAR_NASTAVKE_KLJUC missing"),
            ("empty owner secret", {"SEKRETAR_NASTAVKE_KLJUC": ""}, [], "SEKRETAR_NASTAVKE_KLJUC missing"),
            ("owner secret shorter than 22", {"SEKRETAR_NASTAVKE_KLJUC": "v" * 21}, [], "SEKRETAR_NASTAVKE_KLJUC is shorter than 128 bits"),
            ("call secret shorter than 22", {"SEKRETAR_TELEFON_KLJUC": "k" * 21}, [], "SEKRETAR_TELEFON_KLJUC is shorter than 128 bits"),
            ("equal secrets", {"SEKRETAR_NASTAVKE_KLJUC": "k" * 32}, [], "equals the call secret"),
            ("unknown configuration", {}, ["--konfig", "K99"], "unknown configuration K99"),
        ):
            env = {k: v for k, v in os.environ.items() if k not in dobar} | dobar
            for k, v in izmena.items():
                if v is None:
                    env.pop(k)
                else:
                    env[k] = v
            r = subprocess.run([sys.executable, "-m", "receptionist.web_phone", "--port", "1", "--agent", "ws://127.0.0.1:1",
                                "--out", out, *argv], cwd=koren, env=env, capture_output=True, text=True, timeout=60)
            proveri(r.returncode != 0 and ocekuje in r.stderr, f"bridge start: {opis}: refusal with a reason",
                    f"rc={r.returncode} {r.stderr[-200:]}")


async def main():
    os.environ["SEKRETAR_TELEFON_KLJUC"] = KLJUC
    os.environ["SEKRETAR_NASTAVKE_KLJUC"] = VLASNIK
    os.environ["SEKRETAR_TOKEN"] = "t" * 32
    await pristup()
    await poziv()
    await odbija_snimanje()
    await itog_posle_kraja()
    await max_trajanje()
    await kraj_agenta()
    await stt_pao_kljuc()
    await nastavke_most()
    await nastavke_pristup()
    await prazan_sekret_vlasnika()
    pokretanje()
    await strana_nastavke()
    print(f"\nfailures: {len(greske)}")
    sys.exit(1 if greske else 0)


if __name__ == "__main__":
    asyncio.run(main())
