"""The agent side of one live call, shared by the caller channels: the browser phone (web_phone.py) and the phone line
through Twilio Media Streams (twilio_bridge.py).

A channel subclass reads the caller and plays the agent; this module connects to the agent, hands it the caller frames
(G.711 mu-law, 8 kHz, 20 ms), records the call and writes its log. Every call is written to `<out>/poziv_<time>/`:
`dogadjaji.jsonl` (all agent events; `_t_rx` is the arrival time at the bridge), `razgovor.wav` (caller and agent in one
channel, frame by frame; no file if the caller refused recording, see receptionist/recording.py), `govor.tsv` (what was
recognized and the replies: the fast phrase of the turn and the brain text with tags). A call failure (a start refusal
or a vendor failure in the middle of a call) becomes `<out>/poslednji_sboj.json`, which the owner settings page shows.
"""
import asyncio
import datetime as dt
import json
import os
import time

import numpy as np
import websockets
from aiohttp import web

from . import audio, keys, settings
from .config import DOVRSI_POSLE_KRAJA_S
from .recording import Snimak, beleska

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
    if any(x in e for x in ("timeout", "gaierror", "name resolution", "refused", "oserror", "connecterror",
                            "unreachable")):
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


def start_zvonka(konfig: str | None) -> dict:
    """How a call tells the agent which engine to use: an explicit bench configuration, or the deployment setting read
    right now (at the start of the call). A setting file that cannot be parsed raises settings.Greska: the call does not
    start."""
    if konfig:
        return {"konfig": konfig}
    n, izvor = settings.procitaj()
    return {"nastavke": {"vrednost": n, **izvor}}


class AgentCall:
    """One call: a caller channel <-> the agent, recorded to disk.

    A subclass implements the channel: read_caller (hands caller audio to caller_frame until the caller hangs up),
    play_to_caller (one agent frame), on_agent_event (optional), caller_closed and close_caller."""

    def __init__(self, agent_url: str, start: dict, out: str, tel: str | None, max_s: float):
        self.max_s = max_s
        self.agent_url = agent_url
        self.start = start  # {"konfig": name} or {"nastavke": {"vrednost", "put", "sha256", ...}} (start_zvonka)
        self.tel = tel
        self.out = out
        self.dir = os.path.join(out, "poziv_" + dt.datetime.now().strftime("%Y%m%d_%H%M%S"))
        os.makedirs(self.dir, exist_ok=True)
        # audio; not stored if the caller refused recording
        self.snimak = Snimak(os.path.join(self.dir, "razgovor.wav"))
        self.ev: list[dict] = []
        # the caller ended the call (hang-up, close, deadline): the bridge does not close the caller channel itself
        self.kraj_zvonjaca = False

    # ---------- the channel (subclass) ----------
    async def read_caller(self, aws):
        """Read the caller until the call ends on their side; every 20 ms of audio goes through caller_frame."""
        raise NotImplementedError

    async def play_to_caller(self, ulaw: bytes, pcm: np.ndarray):
        """One 20 ms agent frame to the caller (both forms: the channel takes the one it needs)."""
        raise NotImplementedError

    async def on_agent_event(self, e: dict):
        """An agent event (already logged and recorded): what the channel shows or does with it."""

    def caller_closed(self) -> bool:
        raise NotImplementedError

    async def close_caller(self, razlog: str):
        """The bridge ends the call on the caller side (the agent hung up, crashed, or the duration ceiling passed)."""
        raise NotImplementedError

    # ---------- the agent side ----------
    async def run(self):
        """The whole call. aiohttp cancels a websocket handler once the transport of the caller channel is gone (the
        bridge closed the stream for a transfer, the caller hung up): the call itself is shielded from that, so it
        still tells the agent "kraj", waits for its last result and writes the log, and the handler returns after it."""
        poziv = asyncio.ensure_future(self._run())
        try:
            await asyncio.shield(poziv)
        except asyncio.CancelledError:
            await poziv
            raise

    async def _run(self):
        async with websockets.connect(self.agent_url, max_size=2**22) as aws:
            await aws.send(json.dumps({"scenario": "ziv", **self.start, "telefon": self.tel,
                                       "datum": dt.date.today().isoformat(),
                                       "token": os.environ["SEKRETAR_TOKEN"]}))
            od_agenta = asyncio.create_task(self._od_agenta(aws))
            # duration ceiling: on expiry the caller channel is closed, and read_caller ends by itself
            rok = asyncio.get_running_loop().call_later(
                self.max_s, lambda: asyncio.ensure_future(self.close_caller("max_trajanje")))
            try:
                await self.read_caller(aws)
            finally:
                self.kraj_zvonjaca = True
                rok.cancel()
                try:
                    await aws.send(json.dumps({"type": "kraj"}))
                    await asyncio.wait_for(od_agenta, DOVRSI_POSLE_KRAJA_S + 1)
                except Exception:
                    od_agenta.cancel()
                self._zapisi()

    async def caller_frame(self, aws, ulaw: bytes, pcm: np.ndarray):
        """One 20 ms caller frame: recorded and handed to the agent. Once the agent has hung up, the caller channel
        still delivers frames until its last phrase has played and _od_agenta closes it: those have nowhere to go."""
        self.snimak.zvonjac(pcm)
        try:
            await aws.send(ulaw)
        except websockets.ConnectionClosed:
            pass

    async def _od_agenta(self, aws):
        try:
            await self._od_agenta_tok(aws)
        finally:
            # the agent ended the call by itself ("I will pass this to a colleague" after a vendor or recognition
            # failure, agent._zavrsi_poziv) or crashed: the caller must not be left in silence, so the caller channel is
            # closed, read_caller ends and the log is written
            if not self.kraj_zvonjaca and not self.caller_closed():
                await self.close_caller("kraj_agenta" if aws.close_reason == "kraj_agenta" else "agent_zatvorio")

    async def _od_agenta_tok(self, aws):
        async for m in aws:
            if isinstance(m, bytes):
                pcm = audio.ulaw2lin(m)
                self.snimak.agent(pcm)
                if not self.caller_closed():
                    await self.play_to_caller(m, pcm)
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
            if not self.caller_closed():
                await self.on_agent_event(e)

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
