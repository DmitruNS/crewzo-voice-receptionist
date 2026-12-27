"""A phone number for the receptionist: a bridge between Twilio Media Streams and the agent.

Twilio sends the call audio exactly in the agent's format (G.711 mu-law, 8 kHz, mono), so the bridge only re-frames it
into 20 ms frames and base64-encodes the agent's frames back; there is no transcoding. Three endpoints, all behind one
public https address (`--public-url`, e.g. a cloudflared tunnel):

- POST /twilio/voice: the number's incoming-call webhook. Checks X-Twilio-Signature and answers TwiML
  `<Connect action=".../twilio/posle"><Stream url="wss://.../twilio/media">` with two stream parameters: the caller
  number and a call token (HMAC of the CallSid with a secret that lives only in this process). A second call while one
  is in progress gets `<Reject reason="busy"/>`.
- WS /twilio/media: the bidirectional stream. The `start` message must carry the token of its own CallSid (compared in
  constant time), otherwise the stream is closed before the agent is reached. Caller audio goes to the agent; the
  agent's frames go to Twilio as `media` messages; a barge-in (agent event `prekid`) sends `clear`, so the caller does
  not hear the rest of the interrupted reply that Twilio has already buffered.
- POST /twilio/posle: the `<Connect>` action, requested by Twilio when the bridge closes the stream. If the agent asked
  for a transfer (tag [PREBACI], event `prebacivanje`), the answer is `<Dial>` to the person on duty; otherwise
  `<Hangup/>`.

The person on duty (`--dezurni`) is a phone number (E.164, `<Dial>+1...</Dial>`) or a browser: `client:<identity>`
(`<Dial><Client>`, Twilio Voice JavaScript SDK; the agent's summary of the call rides along as the custom parameter
`sazetak` and the page shows it while ringing and during the call). In the browser mode the bridge also serves the
on-call page, signed in by its own secret link (receptionist/link_login.py, SEKRETAR_DEZURNI_KLJUC):
- GET /dezurni?d=<secret>: sign-in (cookie, hop page); GET /dezurni: the page (assets/duty.html);
- GET /dezurni/token: a Twilio Access Token for the page, valid TOKEN_S seconds, with a Voice grant for incoming calls
  to the identity (the page refreshes it before it expires); signed with an API key (TWILIO_API_KEY_SID and
  TWILIO_API_KEY_SECRET) of TWILIO_ACCOUNT_SID, and carrying TWILIO_TWIML_APP_SID, which Twilio requires in every Voice
  SDK token (the page makes no outgoing calls);
- GET /dezurni/sdk.js: the SDK file shipped in the repository (assets/vendor, version and license next to it).

Ending a call from our side waits for the audio to play out: the bridge sends a `mark` after the last agent frame and
closes the stream only when Twilio echoes it (it echoes a mark once the audio before it has played), at most
POSLE_ZVUKA_S seconds. That is how "I am connecting you with the doctor on duty" and the agent's last phrase before it
hangs up are heard in full.

The Twilio secrets come from the environment or the key file (receptionist/keys.py): TWILIO_AUTH_TOKEN checks webhook
signatures, the API key signs the on-call page tokens; the bridge makes no Twilio API calls. Calls are recorded and
logged by receptionist/call_bridge.py.

Start: `./run_twilio.sh <on duty> [configuration]` (agent, bridge and tunnel), then point the number's voice webhook
to the printed address.
"""
import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from xml.sax.saxutils import quoteattr, escape

import numpy as np
from aiohttp import WSMsgType, web

from . import audio, keys, settings
from .call_bridge import KORAK, AgentCall, start_zvonka, zapisi_sboj, zurnal
from .config import KONFIGI
from .link_login import UlazPoLinku

ASSETS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets")
STRANA_DEZURNOG = os.path.join(ASSETS, "duty.html")
SDK_VERZIJA = "2.19.2"  # @twilio/voice-sdk from npm, dist/twilio.min.js, Apache-2.0 (LICENSE.md in the same folder)
SDK = os.path.join(ASSETS, "vendor", f"twilio-voice-sdk-{SDK_VERZIJA}", "twilio.min.js")
DEZURNI_ULAZ = UlazPoLinku("SEKRETAR_DEZURNI_KLJUC", "d", "__Host-sekretar_dezurni", b"receptionist-dezurni-kolacic",
                           os.path.join(ASSETS, "duty_login.html"))
TOKEN_S = 600  # lifetime of an on-call page token; the page asks for a new one before it expires
KLIJENT = "client:"

POSLE_ZVUKA_S = 8.0  # longest wait for Twilio to play the buffered audio before the stream is closed
PREBACI_S = 60.0  # a transfer waits this long for its <Connect> action; a caller who hung up meanwhile never gets one
SAZETAK_MAX = 400  # characters of the agent's summary shown on the on-call page (one sentence fits; the rest is cut)
KRAJEVI = {"kraj_agenta", "agent_zatvorio"}  # agent-side endings: the last phrase must be heard before the hang-up
_E164 = re.compile(r"^\+[1-9]\d{6,14}$")
_IDENTITET = re.compile(r"^[A-Za-z0-9_]{1,121}$")  # what the Voice JavaScript SDK accepts as an identity


def e164(broj: str) -> str:
    """"+381 64 111 2233" -> "+381641112233"; anything that is not an E.164 number raises ValueError."""
    b = re.sub(r"[\s().-]", "", broj or "")
    if not _E164.match(b):
        raise ValueError(f"not an E.164 phone number: {broj!r}")
    return b


def dezurni_cilj(vrednost: str) -> str:
    """--dezurni: an E.164 number ("+1 202 555 0143" -> "+12025550143") or "client:<identity>" (letters, digits and
    underscores, at most 121); anything else raises ValueError."""
    if vrednost.startswith(KLIJENT):
        if not _IDENTITET.match(ime := vrednost[len(KLIJENT):]):
            raise ValueError(f"not a Twilio Client identity (letters, digits, _; at most 121): {ime!r}")
        return vrednost
    return e164(vrednost)


def _skrati(tekst: str, n: int) -> str:
    """At most n characters: a longer text is cut at the last word boundary and ends with an ellipsis."""
    if len(tekst) <= n:
        return tekst
    deo = tekst[:n - 1]
    if tekst[n - 1] != " " and " " in deo:  # the limit falls inside a word: drop that word
        deo = deo.rsplit(" ", 1)[0]
    return deo.rstrip(" ,;:") + "…"


def dial(cilj: str, sazetak: str = "") -> str:
    """The TwiML that rings the person on duty. A browser (client:<identity>) also gets the agent's one-sentence summary
    as the custom parameter "sazetak" (`<Client><Identity>..</Identity><Parameter/></Client>`; the Voice SDK gives it
    to the page as call.customParameters), at most SAZETAK_MAX characters (cut at a word, with an ellipsis). A phone
    number has no screen: the summary stays in the call log."""
    if cilj.startswith(KLIJENT):
        ime = escape(cilj[len(KLIJENT):])
        if not (sazetak := _skrati(" ".join(sazetak.split()), SAZETAK_MAX)):
            return f"<Dial><Client>{ime}</Client></Dial>"
        return (f"<Dial><Client><Identity>{ime}</Identity>"
                f"<Parameter name=\"sazetak\" value={quoteattr(sazetak)}/></Client></Dial>")
    return f"<Dial>{escape(cilj)}</Dial>"


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def pristupni_token(account_sid: str, kljuc_sid: str, kljuc_tajna: str, app_sid: str, identitet: str,
                    ttl: int = TOKEN_S, sada: int | None = None) -> str:
    """A Twilio Access Token (JWT, HS256, signed with the API key secret) with a Voice grant that lets `identitet`
    receive calls; the fields are the ones twilio-python AccessToken with VoiceGrant(incoming_allow=True,
    outgoing_application_sid=app_sid) writes."""
    t = int(time.time()) if sada is None else sada
    zaglavlje = {"alg": "HS256", "cty": "twilio-fpa;v=1", "typ": "JWT"}  # PyJWT writes it sorted
    telo = {"jti": f"{kljuc_sid}-{t}",
            "grants": {"voice": {"incoming": {"allow": True}, "outgoing": {"application_sid": app_sid}},
                       "identity": identitet},
            "iss": kljuc_sid, "exp": t + ttl, "nbf": t, "sub": account_sid}
    deo = ".".join(_b64url(json.dumps(x, separators=(",", ":")).encode()) for x in (zaglavlje, telo))
    return deo + "." + _b64url(hmac.new(kljuc_tajna.encode(), deo.encode(), hashlib.sha256).digest())


def potpis(auth_token: str, url: str, params: dict[str, list[str]]) -> str:
    """Twilio request signature: base64 of HMAC-SHA1 over the full URL followed by every POST parameter name and value,
    sorted by name; the values of a repeated name are sorted and taken once each, the way the twilio-python
    RequestValidator.compute_signature does (sorted(set(params)), then sorted(set(values)))."""
    data = url + "".join(k + v for k in sorted(params) for v in sorted(set(params[k])))
    return base64.b64encode(hmac.new(auth_token.encode(), data.encode(), hashlib.sha1).digest()).decode()


def token_poziva(tajna: bytes, call_sid: str) -> str:
    return hmac.new(tajna, call_sid.encode(), hashlib.sha256).hexdigest()


def log(poruka: str):
    print(f"twilio_bridge: {poruka}", flush=True)


def poruka_toka(m) -> dict | None:
    """A Media Streams text message as a dict, or None (logged) when it is not a JSON object: one malformed message
    does not end the call."""
    try:
        d = json.loads(m.data)
    except ValueError:
        log(f"preskocena poruka: nije JSON ({len(m.data)} znakova)")
        return None
    if not isinstance(d, dict):
        log("preskocena poruka: nije JSON objekat")
        return None
    return d


def twiml(telo: str) -> web.Response:
    return web.Response(text=f'<?xml version="1.0" encoding="UTF-8"?><Response>{telo}</Response>',
                        content_type="text/xml")


def _zapisi_ishod(t: asyncio.Task):
    """Done callback of the transfer task: its exception would otherwise be lost (nobody awaits the task)."""
    if not t.cancelled() and (e := t.exception()) is not None:
        log(f"prebacivanje nije uspelo: {type(e).__name__}: {e}")


class TwilioPoziv(AgentCall):
    """One phone call through a Twilio bidirectional Media Stream."""

    def __init__(self, tws: web.WebSocketResponse, stream_sid: str, call_sid: str, agent_url: str, start: dict,
                 out: str, tel: str | None, max_s: float, dezurni: str, prebacivanja: dict[str, tuple[str, str]]):
        super().__init__(agent_url, start, out, tel, max_s)
        self.tws = tws
        self.stream_sid = stream_sid
        self.call_sid = call_sid
        self.dezurni = dezurni  # --dezurni of the bridge (dezurni_cilj): who [PREBACI] rings
        self.prebacivanja = prebacivanja  # CallSid -> (who to ring, summary), read by /twilio/posle
        self.buf = b""  # caller audio that has not yet filled a frame
        self.marke: dict[str, asyncio.Event] = {}
        self.n_marke = 0
        # (seq of the transfer turn, who to ring, summary) until the turn has played
        self.prebaci: tuple[int, str, str] | None = None
        self.odsviran_seq = -1  # the last turn whose audio left the agent (event odgovor_odsviran)
        self.zatvaranje: asyncio.Task | None = None
        self.mi_zatvaramo = False  # the bridge itself is closing the stream (transfer): read_caller must not cancel it

    async def read_caller(self, aws):
        async for m in self.tws:
            if m.type != WSMsgType.TEXT:
                break
            if (d := poruka_toka(m)) is None:
                continue
            ev = d.get("event")
            if ev == "media":
                try:
                    self.buf += base64.b64decode(d["media"]["payload"], validate=True)
                except (KeyError, TypeError, ValueError):
                    log("preskocen media bez ispravnog payload")
                    continue
                while len(self.buf) >= audio.FRAME:
                    fr, self.buf = self.buf[:audio.FRAME], self.buf[audio.FRAME:]
                    await self.caller_frame(aws, fr, audio.ulaw2lin(fr))
            elif ev == "mark":
                if (e := self.marke.get(d.get("mark", {}).get("name", ""))) is not None:
                    e.set()
            elif ev == "stop":
                break
        if self.zatvaranje is not None and not self.zatvaranje.done() and not self.mi_zatvaramo:
            self.zatvaranje.cancel()  # the caller hung up while the transfer phrase was playing: nobody to transfer

    async def _posalji(self, poruka: dict):
        await self.tws.send_str(json.dumps({**poruka, "streamSid": self.stream_sid}))

    async def play_to_caller(self, ulaw: bytes, pcm: np.ndarray):
        await self._posalji({"event": "media", "media": {"payload": base64.b64encode(ulaw).decode()}})

    async def _odsviraj(self) -> bool:
        """Mark the end of the audio sent so far and wait until Twilio has played it (True) or POSLE_ZVUKA_S passed."""
        self.n_marke += 1
        ime = f"m{self.n_marke}"
        e = self.marke[ime] = asyncio.Event()
        await self._posalji({"event": "mark", "mark": {"name": ime}})
        try:
            await asyncio.wait_for(e.wait(), POSLE_ZVUKA_S)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            del self.marke[ime]

    async def _prebaci_kad_odsvira(self):
        _, broj, sazetak = self.prebaci
        odsviralo = await self._odsviraj()
        self.prebacivanja[self.call_sid] = (broj, sazetak)
        # Twilio asks for the <Connect> action only while the call is still up: an entry it never collects is dropped
        asyncio.get_running_loop().call_later(PREBACI_S, self.prebacivanja.pop, self.call_sid, None)
        self.snimak.dogadjaj(dogadjaj := {"ev": "twilio_prebaci", "broj": broj, "odsviralo": odsviralo,
                                          "_t_rx": time.monotonic()})
        self.ev.append(dogadjaj)
        self.mi_zatvaramo = True
        await self.tws.close()

    async def on_agent_event(self, e: dict):
        if e["ev"] == "prekid":
            await self._posalji({"event": "clear"})
        elif e["ev"] == "prebacivanje" and self.prebaci is None:
            # the number in the event is the demo profile's fictional one (profile.DEZURNI): a phone call dials the
            # number the bridge was started with; the summary goes to the on-call page (dial)
            self.prebaci = (e.get("seq", -1), self.dezurni, str(e.get("sazetak") or ""))
        elif e["ev"] == "odgovor_odsviran":
            self.odsviran_seq = max(self.odsviran_seq, e.get("seq", -1))
        # the transfer turn has left the agent (its odgovor_odsviran may come before or after prebacivanje)
        if self.prebaci is not None and self.zatvaranje is None and self.odsviran_seq >= self.prebaci[0]:
            self.zatvaranje = asyncio.ensure_future(self._prebaci_kad_odsvira())
            self.zatvaranje.add_done_callback(_zapisi_ishod)

    def caller_closed(self) -> bool:
        return self.tws.closed

    async def close_caller(self, razlog: str):
        if self.zatvaranje is not None or self.tws.closed:
            return
        if razlog in KRAJEVI:
            await self._odsviraj()
        await self.tws.close(message=razlog.encode())


def aplikacija(agent_url: str, public_url: str, konfig: str | None, out: str, max_min: float,
               dezurni: str) -> web.Application:
    javni = public_url.rstrip("/")
    wss = "wss://" + javni.split("://", 1)[1]
    tajna = secrets.token_bytes(32)  # call tokens are valid only for the lifetime of this process
    zauzeto = asyncio.Lock()
    prebacivanja: dict[str, tuple[str, str]] = {}

    async def potpisano(req: web.Request) -> dict[str, list[str]] | None:
        """POST parameters of a request signed by Twilio, or None. The URL is the public one Twilio called (the bridge
        sits behind a tunnel and sees its own local address)."""
        forma = await req.post()
        params: dict[str, list[str]] = {}
        for k, v in forma.items():
            params.setdefault(k, []).append(str(v))
        ocekivano = potpis(keys.get("TWILIO_AUTH_TOKEN"), javni + req.path_qs, params)
        dobijeno = req.headers.get("X-Twilio-Signature", "")
        return params if hmac.compare_digest(dobijeno.encode(), ocekivano.encode()) else None

    async def voice(req: web.Request):
        p = await potpisano(req)
        if p is None:
            raise web.HTTPForbidden()
        if zauzeto.locked():
            return twiml('<Reject reason="busy"/>')
        sid, od = p.get("CallSid", [""])[0], p.get("From", [""])[0]
        return twiml(f"<Connect action={quoteattr(javni + '/twilio/posle')}>"
                     f"<Stream url={quoteattr(wss + '/twilio/media')}>"
                     f'<Parameter name="k" value={quoteattr(token_poziva(tajna, sid))}/>'
                     f'<Parameter name="from" value={quoteattr(od)}/></Stream></Connect>')

    async def posle(req: web.Request):
        p = await potpisano(req)
        if p is None:
            raise web.HTTPForbidden()
        cilj = prebacivanja.pop(p.get("CallSid", [""])[0], None)
        return twiml(dial(*cilj) if cilj else "<Hangup/>")

    async def media(req: web.Request):
        tws = web.WebSocketResponse(max_msg_size=2**20)
        await tws.prepare(req)
        start = None
        async for m in tws:  # "connected", then "start" with the stream and call identifiers
            if m.type != WSMsgType.TEXT:
                break
            if (d := poruka_toka(m)) is not None and d.get("event") == "start":
                start = d
                break
        if start is None:
            await tws.close()
            return tws
        s = start.get("start")
        s = s if isinstance(s, dict) else {}
        par = s.get("customParameters")
        par = par if isinstance(par, dict) else {}
        sid = str(s.get("callSid") or "")
        if not sid or not hmac.compare_digest(str(par.get("k", "")).encode(), token_poziva(tajna, sid).encode()):
            await tws.close(message=b"token")
            return tws
        if zauzeto.locked():
            await tws.close(message=b"zauzeto")
            return tws
        async with zauzeto:
            try:
                start_agenta = start_zvonka(konfig)
            except settings.Greska as e:
                log(f"greska_nastavki {e.kod}: {e.poruka}")
                zapisi_sboj(out, {"vreme": time.time(), "dvizhok": "", "korak": KORAK["nastavke"], "razlog": e.poruka,
                                  "detalj": ""})
                await tws.close(message=b"nastavke")
                return tws
            await TwilioPoziv(tws, start.get("streamSid", s.get("streamSid", "")), sid, agent_url, start_agenta, out,
                              par.get("from") or None, max_min * 60, dezurni, prebacivanja).run()
        return tws

    app = web.Application(middlewares=[zurnal], client_max_size=16384)
    app["pristup"] = os.path.join(out, "pristup.log")
    app.router.add_post("/twilio/voice", voice)
    app.router.add_post("/twilio/posle", posle)
    app.router.add_get("/twilio/media", media)
    if dezurni.startswith(KLIJENT):
        identitet = dezurni[len(KLIJENT):]
        bez_kesa = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

        async def dezurni_strana(req: web.Request):
            if "d" in req.query:
                if not DEZURNI_ULAZ.ulaz(req):
                    raise web.HTTPForbidden()
                return DEZURNI_ULAZ.odgovor_ulaza()
            if not DEZURNI_ULAZ.ok(req):
                raise web.HTTPForbidden()
            return web.FileResponse(STRANA_DEZURNOG, headers=bez_kesa)

        async def dezurni_token(req: web.Request):
            if not DEZURNI_ULAZ.ok(req):
                raise web.HTTPForbidden()
            try:  # read on every request: a rotated API key needs no bridge restart
                token = pristupni_token(keys.get("TWILIO_ACCOUNT_SID"), keys.get("TWILIO_API_KEY_SID"),
                                        keys.get("TWILIO_API_KEY_SECRET"), keys.get("TWILIO_TWIML_APP_SID"), identitet)
            except keys.NemaKljuca as e:
                log(f"token dezurnog: {e}")
                return web.json_response({"greska": "The bridge has no Twilio API key: see README, Twilio Client."},
                                         status=503, headers=bez_kesa)
            return web.json_response({"token": token, "identitet": identitet, "vazi_s": TOKEN_S}, headers=bez_kesa)

        async def sdk(req: web.Request):
            return web.FileResponse(SDK, headers={"Cache-Control": "public, max-age=86400",
                                                  "Content-Type": "text/javascript; charset=utf-8"})

        app.router.add_get("/dezurni", dezurni_strana)
        app.router.add_get("/dezurni/token", dezurni_token)
        app.router.add_get("/dezurni/sdk.js", sdk)
    return app


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18782)
    ap.add_argument("--agent", default="ws://127.0.0.1:18781")
    ap.add_argument("--public-url", required=True, help="the https address Twilio reaches the bridge at")
    ap.add_argument("--konfig", default=None)
    ap.add_argument("--dezurni", required=True,
                    help="who [PREBACI] rings: an E.164 number, or client:<identity> for the on-call browser page")
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-min", type=float, default=15.0)
    a = ap.parse_args()
    if not os.environ.get("SEKRETAR_TOKEN"):
        raise SystemExit("SEKRETAR_TOKEN missing: run_twilio.sh starts the bridge")
    if not a.public_url.startswith("https://"):
        raise SystemExit("--public-url must be an https address: Twilio streams only to wss")
    keys.get("TWILIO_AUTH_TOKEN")  # refuse to start without it: every webhook would answer 403
    try:
        dezurni = dezurni_cilj(a.dezurni)
    except ValueError as greska:
        raise SystemExit(str(greska))
    if dezurni.startswith(KLIJENT):
        if len(os.environ.get("SEKRETAR_DEZURNI_KLJUC", "")) < 22:
            raise SystemExit("SEKRETAR_DEZURNI_KLJUC missing or shorter than 128 bits: run_twilio.sh starts the bridge")
        for k in ("TWILIO_ACCOUNT_SID", "TWILIO_API_KEY_SID", "TWILIO_API_KEY_SECRET", "TWILIO_TWIML_APP_SID"):
            keys.get(k)  # refuse to start without them: the on-call page could not receive the transfer
    if a.konfig and a.konfig not in KONFIGI:
        raise SystemExit(f"unknown configuration {a.konfig}")
    os.makedirs(a.out, exist_ok=True)
    web.run_app(aplikacija(a.agent, a.public_url, a.konfig, a.out, a.max_min, dezurni), host="127.0.0.1", port=a.port,
                print=None)


if __name__ == "__main__":
    main()
