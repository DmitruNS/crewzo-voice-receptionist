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

Every call is recorded and logged by receptionist/call_bridge.py (the agent side shared with the Twilio bridge).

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
from aiohttp import WSMsgType, web

from . import audio, settings
from .call_bridge import KORAK, AgentCall, procitaj_sboj, start_zvonka, zapisi_sboj, zurnal
from .config import KONFIGI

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


class Poziv(AgentCall):
    """One call from the browser page: PCM 16 bit 8 kHz in both directions over the page websocket."""

    def __init__(self, bws: web.WebSocketResponse, agent_url: str, start: dict, out: str, tel: str | None,
                 max_s: float):
        super().__init__(agent_url, start, out, tel, max_s)
        self.bws = bws
        self.buf = np.zeros(0, dtype=np.int16)  # browser speech that has not yet filled a frame

    async def read_caller(self, aws):
        async for m in self.bws:
            if m.type == WSMsgType.BINARY:
                self.buf = np.concatenate([self.buf, np.frombuffer(m.data, dtype="<i2")])
                while len(self.buf) >= audio.FRAME:
                    fr, self.buf = self.buf[:audio.FRAME], self.buf[audio.FRAME:]
                    await self.caller_frame(aws, audio.lin2ulaw(fr), fr.copy())
            elif m.type == WSMsgType.TEXT and json.loads(m.data).get("type") == "kraj":
                break
            elif m.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                break

    async def play_to_caller(self, ulaw: bytes, pcm: np.ndarray):
        await self.bws.send_bytes(pcm.astype("<i2").tobytes())

    async def on_agent_event(self, e: dict):
        if e["ev"] in PRIKAZ:
            await self.bws.send_str(json.dumps({k: e[k] for k in ("ev", "seq", "text", "prva") if k in e},
                                               ensure_ascii=False))

    def caller_closed(self) -> bool:
        return self.bws.closed

    async def close_caller(self, razlog: str):
        await self.bws.close(message=razlog.encode())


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
                start = start_zvonka(konfig)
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
