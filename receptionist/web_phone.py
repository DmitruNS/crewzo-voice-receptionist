"""Live human call to the bench agent: a page with a microphone (mobile Chrome/Safari and desktop browsers).

A bridge between the browser and the agent. The browser sends speech as PCM 16 bit 8 kHz (the page does the
downsampling), the bridge cuts it into 20 ms G.711 mu-law frames and hands them to the agent the same way as the test
caller (`zvonjac`); the agent frames go back to the browser as PCM 16 bit 8 kHz. The vendor keys and the agent run token
stay on the bench machine.

Access: the caller link with a secret `?k=<SEKRETAR_TELEFON_KLJUC>` (at least 128 bits, constant-time comparison);
without it the page and the ws answer 403. Settings use a separate owner link `/nastavke?n=<SEKRETAR_NASTAVKE_KLJUC>`
(its own secret, its own key file): the call secret does not open them (403), and a caller can neither see nor change
the settings (the bridge is exposed through a tunnel, and the caller receives the call link). The owner link is only a
sign-in: the bridge sets the cookie `__Host-sekretar_vlasnik` (HMAC of the secret, HttpOnly, Secure, SameSite=Strict)
and answers 200 with the page `assets/settings_login.html`, which itself navigates to /nastavke without the parameter
(not a 303: in a redirect chain started by a click on a foreign site the browser does not send a Strict cookie); after
that the page and /nastavke/stanje check only the cookie (the secret travels in one sign-in request and never in request
addresses, tab history or Referer). The bridge has no other paths (404). One call at a time, at most `--max-min` minutes
long. Every request is logged as a line in `<out>/pristup.log` (time, path, code, address, browser; the secret is not
logged). Through an https tunnel the page opens from a phone (getUserMedia requires https or localhost).

Call engine: an explicit `--konfig` (a bench configuration) or, without it, the deployment setting from
`receptionist/settings.py`, read at the start of each call (an edit in the middle of a call does not change the running
call). The owner settings page (`assets/settings.html`): GET /nastavke/stanje returns the current setting, the actual
engine when --konfig is given and what can be chosen by keys (cache settings.KES_S, `osvezi=1` forces a re-check), POST
/nastavke/stanje {"dvizhok", "model"} saves through the same module as the command (only `Content-Type:
application/json` and an Origin of its own host: a cross-site "simple" request does not change the setting); a refusal
is 400 with the reason in words. A caller whose setting cannot be read gets a generic phrase without the file path and
the vendors, and the reason goes to the bridge log.

Every call is written to `<out>/poziv_<time>/`: `dogadjaji.jsonl` (all agent events; `_t_rx` is the arrival time at the
bridge), `razgovor.wav` (caller and agent in one channel, frame by frame; no file if the caller refused recording, see
receptionist/recording.py), `govor.tsv` (what was recognized and the replies: the fast phrase of the turn and the brain
text with tags).

Start: `./run_web_phone.sh [configuration]` (starts the agent and the bridge on 127.0.0.1 and prints the links).
"""
import argparse
import asyncio
import datetime as dt
import hmac
import json
import os
import time
from urllib.parse import urlsplit

import numpy as np
import websockets
from aiohttp import WSMsgType, web

from . import audio, keys, settings
from .config import DOVRSI_POSLE_KRAJA_S, KONFIGI
from .recording import Snimak, beleska

STRANA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "web_phone.html")
STRANA_NASTAVKI = os.path.join(os.path.dirname(STRANA), "settings.html")
STRANA_ULAZA = os.path.join(os.path.dirname(STRANA), "settings_login.html")
# shown to a caller when the setting cannot be read: no file path, no engine or vendor names; the reason goes to the
# bridge log
NEDOSTUPNO = "The call is unavailable right now: the server is not configured. Please try again later."
# agent events that the page shows as a conversation line
# (pusten: the reply was released to the caller, the turn text is shown only when it was heard; zamena: a ready phrase
# instead of the turn speech, a policy refusal or a vendor failure, which the caller hears)
PRIKAZ = {"spreman", "stt_final", "mozak_kraj", "pusten", "zamena", "start_pao"}
SBOJ = "poslednji_sboj.json"  # the last call failure in the bridge log directory, shown on the owner page
KORAK = {"stt": "connecting speech recognition (ElevenLabs)", "dvizhok": "connecting the engine",
         "hod": "a reply in the middle of a call", "raspoznavanje": "recognition in the middle of a call",
         "nastavke": "reading the setting"}


@web.middleware
async def zurnal(req: web.Request, handler):
    """Access log: one line per request, with the response or exception code; the query string (the secret) is not
    written."""
    kod = 500
    try:
        resp = await handler(req)
        kod = resp.status
        return resp
    except web.HTTPException as e:
        kod = e.status
        raise
    finally:
        adr = req.headers.get("CF-Connecting-IP") or req.remote or "-"
        with open(req.app["pristup"], "a", encoding="utf-8") as f:
            f.write(f"{dt.datetime.now().isoformat(timespec='seconds')}\t{req.method}\t{req.path}\t{kod}\t{adr}\t"
                    f"{req.headers.get('User-Agent', '-')}\n")


# link previews of messengers and social networks: a link with a secret is opened by the messenger server, not by the
# caller (a TelegramBot request used to get the page with 200). Such a request gets 403 and a log line, no page
_PREVJU = ("telegrambot", "whatsapp", "facebookexternalhit", "slackbot", "twitterbot", "discordbot", "skypeuripreview",
           "viber", "linkedinbot", "vkshare", "googlebot", "bingbot")


def kljuc_ok(req: web.Request) -> bool:
    """The link secret is right and the request is not a messenger preview. Compared as bytes: compare_digest on strings
    with non-ASCII characters raises TypeError, and a Telegram preview with a malformed query used to get 500 instead of
    403."""
    if any(b in req.headers.get("User-Agent", "").lower() for b in _PREVJU):
        return False
    return hmac.compare_digest(req.query.get("k", "").encode(), os.environ["SEKRETAR_TELEFON_KLJUC"].encode())


KOLACIC = "__Host-sekretar_vlasnik"  # __Host-: this host only, Path=/, Secure; a neighbouring subdomain cannot set it


def _vlasnik_token() -> bytes | None:
    """Owner cookie value: an HMAC of the settings secret (the cookie does not hold the link secret itself). No secret
    gives None."""
    tajna = os.environ.get("SEKRETAR_NASTAVKE_KLJUC", "")
    return hmac.new(tajna.encode(), b"receptionist-nastavke-kolacic", "sha256").hexdigest().encode() if tajna else None


def vlasnik_ulaz(req: web.Request) -> bool:
    """The owner link `?n=` is right and the request is not a messenger preview. It is its own secret, not the call
    secret: the caller receives the call link. Without an owner secret in the environment the settings are closed to
    everyone."""
    tajna = os.environ.get("SEKRETAR_NASTAVKE_KLJUC", "")
    if not tajna or any(b in req.headers.get("User-Agent", "").lower() for b in _PREVJU):
        return False
    return hmac.compare_digest(req.query.get("n", "").encode(), tajna.encode())


def vlasnik_ok(req: web.Request) -> bool:
    """The owner cookie set by the link sign-in is right (constant-time comparison). The `?n=` parameter has no effect
    here: the secret must not travel in request addresses."""
    t = _vlasnik_token()
    return t is not None and hmac.compare_digest(req.cookies.get(KOLACIC, "").encode(), t)


def svoj_origin(req: web.Request) -> bool:
    """Settings may be written only from the bridge's own page: an Origin is present, and its scheme and host are the
    scheme and host by which the browser reached the bridge. Behind a cloudflared tunnel Host is the tunnel name and the
    scheme is X-Forwarded-Proto: https (the bridge behind the tunnel sees http; Cloudflare overwrites a header forged by
    the client); directly, the scheme of the request. A browser sends Origin on every fetch POST; without Origin the
    request does not come from a browser on its own page."""
    o = req.headers.get("Origin")
    if not o:
        return False
    u = urlsplit(o)
    return u.scheme == req.headers.get("X-Forwarded-Proto", req.scheme) and u.netloc == req.host


def razlog_recima(err: str) -> str:
    """The failure reason in words for the owner, from the vendor error text (already without keys, keys.skrij). The key
    check comes before the connection check: Gemini refuses a key by closing the socket with 1007 "API key not
    valid"."""
    e = err.lower()
    if "nemakljuca" in e or "losaprava" in e or "key file" in e or "is not set" in e:
        return "vendor key is not set on the server or the key file is unreadable"
    if any(x in e for x in ("401", "403", "invalid_api_key", "api key not valid", "incorrect api key",
                            "authenticationerror", "permissiondeniederror", "unauthorized", "auth_error")):
        return "the vendor does not accept the key: it is invalid or revoked"
    if any(x in e for x in ("429", "quota", "insufficient", "rate limit", "ratelimit", "exceeded")):
        return "the vendor refused: limit or quota exhausted"
    if "connectionclosed" in e:
        return "the vendor closed the connection"
    if any(x in e for x in ("timeout", "gaierror", "name resolution", "refused", "oserror", "connecterror", "unreachable")):
        return "no connection to the vendor"
    return "the vendor returned an error"


def sboj_zvonka(ev: list[dict], dvizhok: str | None) -> dict | None:
    """A call failure from its events: a start refusal (start_pao) or the agent ending the call after a vendor or
    recognition failure (poruka_kolegi razlog vendor / stt_pao). No failure gives None. Contains no keys: the agent
    masks the error texts."""
    def zadnji(*imena):
        return next((e for e in reversed(ev) if e.get("ev") in imena), None)
    if (sp := zadnji("start_pao")) is not None:
        korak, err, dvizhok = sp.get("korak", "dvizhok"), str(sp.get("err", "")), sp.get("dvizhok") or dvizhok
    elif (pk := zadnji("poruka_kolegi")) is not None and pk.get("razlog") in ("vendor", "stt_pao"):
        if pk["razlog"] == "vendor":
            korak, g = "hod", zadnji("greska", "tts_greska")
            err = str((g or {}).get("err", ""))
        else:
            korak, g = "raspoznavanje", zadnji("stt_pokusaj")
            err = str((g or {}).get("greska", ""))
    else:
        return None
    v = settings.VARIJANTE.get(dvizhok or "")
    return {"vreme": time.time(), "dvizhok": v.naziv if v else (dvizhok or ""), "korak": KORAK.get(korak, korak),
            "razlog": razlog_recima(err), "detalj": _detalj(err)}


def _detalj(err: str, n: int = 200) -> str:
    """Vendor detail for the owner: without the key, without the websockets repeat "; then sent <the same>", cut at a
    word boundary."""
    t = keys.skrij(err).split("; then sent ")[0].strip()
    return t if len(t) <= n else t[:n].rsplit(" ", 1)[0] + "…"


def zapisi_sboj(out: str, sboj: dict):
    """Write atomically: the owner page must never read half a file. The reason is stored without a final period: the
    page adds the period itself, while a reason from settings.Greska already ends with one and would show a double
    period."""
    sboj = {**sboj, **({"razlog": sboj["razlog"].rstrip(" .")} if isinstance(sboj.get("razlog"), str) else {})}
    p = os.path.join(out, SBOJ)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(sboj, f, ensure_ascii=False)
    os.replace(p + ".tmp", p)


def procitaj_sboj(out: str) -> dict | None:
    try:
        with open(os.path.join(out, SBOJ), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


class Poziv:
    """One call: browser <-> agent, recorded to disk."""

    def __init__(self, bws: web.WebSocketResponse, agent_url: str, start: dict, out: str, tel: str | None,
                 max_s: float):
        self.bws = bws
        self.max_s = max_s
        self.agent_url = agent_url
        self.start = start  # {"konfig": name} or {"nastavke": {"vrednost", "put", "sha256", ...}} (_start_zvonka)
        self.tel = tel
        self.out = out
        self.dir = os.path.join(out, "poziv_" + dt.datetime.now().strftime("%Y%m%d_%H%M%S"))
        os.makedirs(self.dir, exist_ok=True)
        self.buf = np.zeros(0, dtype=np.int16)  # browser speech that has not yet filled a frame
        # audio; not stored if the caller refused recording
        self.snimak = Snimak(os.path.join(self.dir, "razgovor.wav"))
        self.ev: list[dict] = []
        # the browser ended the call (kraj, close, deadline): the bridge does not close the browser itself
        self.kraj_zvonjaca = False

    async def run(self):
        async with websockets.connect(self.agent_url, max_size=2**22) as aws:
            await aws.send(json.dumps({"scenario": "ziv", **self.start, "telefon": self.tel,
                                       "datum": dt.date.today().isoformat(),
                                       "token": os.environ["SEKRETAR_TOKEN"]}))
            od_agenta = asyncio.create_task(self._od_agenta(aws))
            # duration ceiling: on expiry the browser ws is closed, and the loop below ends by itself
            rok = asyncio.get_running_loop().call_later(
                self.max_s, lambda: asyncio.ensure_future(self.bws.close(message=b"max_trajanje")))
            try:
                async for m in self.bws:
                    if m.type == WSMsgType.BINARY:
                        await self._od_zvonjaca(aws, m.data)
                    elif m.type == WSMsgType.TEXT and json.loads(m.data).get("type") == "kraj":
                        break
                    elif m.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                        break
            finally:
                self.kraj_zvonjaca = True
                rok.cancel()
                try:
                    await aws.send(json.dumps({"type": "kraj"}))
                    await asyncio.wait_for(od_agenta, DOVRSI_POSLE_KRAJA_S + 1)
                except Exception:
                    od_agenta.cancel()
                self._zapisi()

    async def _od_zvonjaca(self, aws, data: bytes):
        self.buf = np.concatenate([self.buf, np.frombuffer(data, dtype="<i2")])
        while len(self.buf) >= audio.FRAME:
            fr, self.buf = self.buf[:audio.FRAME], self.buf[audio.FRAME:]
            self.snimak.zvonjac(fr.copy())
            await aws.send(audio.lin2ulaw(fr))

    async def _od_agenta(self, aws):
        try:
            await self._od_agenta_tok(aws)
        finally:
            # the agent ended the call by itself ("I will pass this to a colleague" after a vendor or recognition
            # failure, agent._zavrsi_poziv) or crashed: the caller must not be left in silence, so the browser call is
            # closed, the run loop ends and the log is written
            if not self.kraj_zvonjaca and not self.bws.closed:
                razlog = "kraj_agenta" if aws.close_reason == "kraj_agenta" else "agent_zatvorio"
                await self.bws.close(message=razlog.encode())

    async def _od_agenta_tok(self, aws):
        async for m in aws:
            if isinstance(m, bytes):
                pcm = audio.ulaw2lin(m)
                self.snimak.agent(pcm)
                if not self.bws.closed:
                    await self.bws.send_bytes(pcm.astype("<i2").tobytes())
                continue
            e = json.loads(m)
            e["_t_rx"] = time.monotonic()
            self.ev.append(e)
            if e["ev"] in ("start_pao", "stt_pao"):
                # the start failed or recognition did not come up (key, quota, network): key availability on the owner
                # page is re-checked on the next open and not served from the KES_S cache in which the key is still
                # "accepted" (stt_pao covers, for example, an ElevenLabs key revoked in the middle of a call)
                settings.ponisti_proveru()
            self.snimak.dogadjaj(e)
            if not self.bws.closed and e["ev"] in PRIKAZ:
                await self.bws.send_str(json.dumps({k: e[k] for k in ("ev", "seq", "text", "prva") if k in e},
                                                   ensure_ascii=False))

    def _zapisi(self):
        """The log, the utterances and the audio of the call; after a recording refusal there is neither conversation
        text nor audio (snimak). A call failure becomes the last failure shown on the owner page."""
        dvizhok = ((self.start.get("nastavke") or {}).get("vrednost") or {}).get("dvizhok")
        if (sboj := sboj_zvonka(self.ev, dvizhok)) is not None:
            zapisi_sboj(self.out, {**sboj, "poziv": os.path.basename(self.dir)})
            print(f"{dt.datetime.now().isoformat(timespec='seconds')} sboj_zvonka {sboj['korak']}: {sboj['razlog']} "
                  f"({sboj['detalj']})", flush=True)
        ev = beleska(self.ev)
        with open(os.path.join(self.dir, "dogadjaji.jsonl"), "w", encoding="utf-8") as f:
            for e in ev:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        with open(os.path.join(self.dir, "govor.tsv"), "w", encoding="utf-8") as f:
            for e in ev:
                if e["ev"] == "stt_final" and e.get("text"):
                    f.write("zvonjac\t" + e["text"].replace("\t", " ") + "\n")
                elif e["ev"] == "zamena":
                    f.write("agent_zamena\t" + e.get("text", "") + "\n")
                elif e["ev"] == "mozak_kraj" and (e.get("text") or e.get("prva")):
                    # the fast phrase of the turn (K10P, the default setting) is spoken first and comes in a separate
                    # field prva, as on the call page; leaving it out would lose, for example, "Pregled, gledam slobodne
                    # termine."
                    t = " ".join(x for x in (e.get("prva"), e.get("text")) if x)
                    f.write("agent\t" + t.replace("\t", " ").replace("\n", " ") + "\n")
        self.snimak.zapisi()


def _start_zvonka(konfig: str | None) -> dict:
    """How a call tells the agent which engine to use: an explicit bench configuration, or the deployment setting read
    right now (at the start of the call). A setting file that cannot be parsed raises settings.Greska: the call does not
    start."""
    if konfig:
        return {"konfig": konfig}
    n, izvor = settings.procitaj()
    return {"nastavke": {"vrednost": n, **izvor}}


def aplikacija(agent_url: str, konfig: str | None, out: str, max_min: float) -> web.Application:
    """konfig is an explicit bench configuration for all calls (test rig, debugging); None means the deployment setting
    is used per call."""
    zauzeto = asyncio.Lock()

    async def strana(req: web.Request):
        if not kljuc_ok(req):
            raise web.HTTPForbidden()
        return web.FileResponse(STRANA, headers={"Cache-Control": "no-store"})

    async def ws(req: web.Request):
        if not kljuc_ok(req):
            raise web.HTTPForbidden()
        if zauzeto.locked():
            raise web.HTTPConflict(text="zauzeto")
        async with zauzeto:
            bws = web.WebSocketResponse(max_msg_size=2**20)
            await bws.prepare(req)
            tel = req.query.get("tel") or None
            try:
                start = _start_zvonka(konfig)
            except settings.Greska as e:
                # the setting cannot be read: the call does not start (no silent degradation); the caller gets a generic
                # phrase, and the reason with the file path goes to the bridge log and the owner page
                print(f"{dt.datetime.now().isoformat(timespec='seconds')} greska_nastavki {e.kod}: {e.poruka}", flush=True)
                zapisi_sboj(out, {"vreme": time.time(), "dvizhok": "", "korak": KORAK["nastavke"], "razlog": e.poruka,
                                  "detalj": ""})
                await bws.send_str(json.dumps({"ev": "greska_nastavki", "text": NEDOSTUPNO}, ensure_ascii=False))
                await bws.close(message=b"nastavke")
                return bws
            await Poziv(bws, agent_url, start, out, tel, max_min * 60).run()
            return bws

    def _trenutno() -> dict:
        try:
            n, izvor = settings.procitaj()
            t = {"vrednost": n, "opis": settings.opis(n), "podrazumevano": izvor["podrazumevano"]}
        except settings.Greska as e:
            t = {"vrednost": None, "greska": e.poruka}
        # an explicit --konfig of the bridge wins over the file: the owner sees what really runs and that the saved
        # setting has no effect until the restart
        return {**t, "fiksno": konfig, "fiksno_opis": settings.opis_konfiga(KONFIGI[konfig]) if konfig else None}

    async def nastavke_strana(req: web.Request):
        if "n" in req.query:
            # sign-in by the owner link: the cookie comes with this 200 response, plus a page that itself navigates to
            # the address without the secret. Not a 303: a redirect chain started by a click on a foreign site (mail,
            # Telegram Web) is treated by the browser as cross-site and does not carry a SameSite=Strict cookie, so
            # /nastavke would answer 403
            if not vlasnik_ulaz(req):
                raise web.HTTPForbidden()
            r = web.FileResponse(STRANA_ULAZA, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
            r.set_cookie(KOLACIC, _vlasnik_token().decode(), path="/", secure=True, httponly=True, samesite="Strict")
            return r
        if not vlasnik_ok(req):
            raise web.HTTPForbidden()
        return web.FileResponse(STRANA_NASTAVKI, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    async def nastavke_get(req: web.Request):
        if not vlasnik_ok(req):
            raise web.HTTPForbidden()
        var = await settings.dostupnost(osvezi=req.query.get("osvezi") == "1")
        return web.json_response({"trenutno": _trenutno(), "varijante": var, "provereno": settings.provereno(),
                                  "sboj": procitaj_sboj(out)},
                                 headers={"Cache-Control": "no-store"})

    async def nastavke_post(req: web.Request):
        if not vlasnik_ok(req):
            raise web.HTTPForbidden()
        if req.content_type != "application/json":
            return web.json_response({"ok": False, "kod": "nije_json", "poruka": "The request must be JSON."},
                                     status=415)
        if not svoj_origin(req):
            return web.json_response({"ok": False, "kod": "tudji_origin", "poruka": "Settings can be saved only from "
                                      "the settings page of this server."}, status=403)
        try:
            d = await req.json()
        except ValueError:
            return web.json_response({"ok": False, "kod": "nije_json", "poruka": "The request is not JSON."},
                                     status=400)
        try:
            await settings.sacuvaj(d)
        except settings.Greska as e:
            return web.json_response({"ok": False, "kod": e.kod, "poruka": e.poruka}, status=400)
        return web.json_response({"ok": True, "trenutno": _trenutno()})

    app = web.Application(middlewares=[zurnal], client_max_size=4096)
    app["pristup"] = os.path.join(out, "pristup.log")
    app.router.add_get("/", strana)
    app.router.add_get("/ws", ws)
    app.router.add_get("/nastavke", nastavke_strana)
    app.router.add_get("/nastavke/stanje", nastavke_get)
    app.router.add_post("/nastavke/stanje", nastavke_post)
    return app


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18780)
    ap.add_argument("--agent", default="ws://127.0.0.1:18781")
    # without --konfig the call engine is the deployment setting (receptionist/settings.py), read at the start of every
    # call
    ap.add_argument("--konfig", default=None)
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-min", type=float, default=15.0)
    a = ap.parse_args()
    for k in ("SEKRETAR_TOKEN", "SEKRETAR_TELEFON_KLJUC", "SEKRETAR_NASTAVKE_KLJUC"):
        if not os.environ.get(k):
            raise SystemExit(f"{k} missing: run_web_phone.sh starts the bridge")
    for k in ("SEKRETAR_TELEFON_KLJUC", "SEKRETAR_NASTAVKE_KLJUC"):
        if len(os.environ[k]) < 22:
            raise SystemExit(f"{k} is shorter than 128 bits (22 token_urlsafe characters)")
    if os.environ["SEKRETAR_TELEFON_KLJUC"] == os.environ["SEKRETAR_NASTAVKE_KLJUC"]:
        raise SystemExit("the settings secret equals the call secret: the caller would get the settings")
    if a.konfig and a.konfig not in KONFIGI:
        raise SystemExit(f"unknown configuration {a.konfig}")
    os.makedirs(a.out, exist_ok=True)
    web.run_app(aplikacija(a.agent, a.konfig, a.out, a.max_min), host="127.0.0.1", port=a.port, print=None)


if __name__ == "__main__":
    main()
