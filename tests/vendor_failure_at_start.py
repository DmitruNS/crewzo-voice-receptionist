"""Vendor failure at call start: the real agent.handler and the real Poziv, with fake vendor sockets
(websockets.connect replaced by a counter of opened and closed sockets), no external network.

stt.connect and engine.pripremi run inside handler; a wrong or revoked key, an exhausted quota or a network error
there must not leave the caller in silence, leak the ElevenLabs sockets (recognition and voice) until the process
exits, or skip p.close(). On every engine the expected behaviour is: a start_pao event (step, engine, reason without
the key), the "I will pass you to a colleague" phrase played to the caller (frames of the prepared phrase), a
poruka_kolegi event with razlog=start_pao, the agent hanging up (kraj_agenta, ws.close 1000), caller speech after the
failure not recognized, all opened sockets closed; the bridge records the last call failure in plain words.

Run: SEKRETAR_BEZ_MREZE=1 .venv/bin/python -m tests.vendor_failure_at_start   (exit code 1 on any failure)
"""
import asyncio
import json
import os
import sys
import tempfile

import websockets

from receptionist import agent, call_bridge, phrase_cache, keys, llm

greske: list[str] = []


def proveri(opis: str, uslov: bool, detalj: str = ""):
    print(("ok   " if uslov else "FAIL ") + opis + ("" if uslov or not detalj else f"  [{detalj}]"))
    if not uslov:
        greske.append(opis)


class LazniSoket:
    """A vendor socket that connected: collects what was sent, iteration waits for close, close_code as in websockets."""

    def __init__(self, url: str, otvoreni: list, prvo: dict | None = None):
        self.url, self.close_code, self.poslato = url, None, []
        self._kraj = asyncio.Event()
        # first message of the recognition vendor right after the handshake, as the live ElevenLabs service sends it
        self.prvo = prvo or {"message_type": "session_started", "config": {}}
        otvoreni.append(self)

    async def recv(self):
        if "speech-to-text" in self.url:
            return json.dumps(self.prvo)
        await self._kraj.wait()
        raise websockets.ConnectionClosedOK(None, None)

    async def send(self, x):
        self.poslato.append(x)

    async def close(self, *a, **kw):
        if self.close_code is None:
            self.close_code = 1000
        self._kraj.set()

    def __aiter__(self):
        return self._tok()

    async def _tok(self):
        await self._kraj.wait()
        return
        yield


class Klijent:
    """Call bridge as seen by the agent: start message, then caller speech (a frame and end of speech), then waits for close."""

    def __init__(self, start: dict):
        self.start, self.poslato, self.zatvoren = start, [], None
        self._kraj = asyncio.Event()

    async def recv(self):
        return json.dumps(self.start)

    async def send(self, x):
        self.poslato.append(x)

    async def close(self, code=1000, reason=""):
        if self.zatvoren is None:
            self.zatvoren = (code, reason)
        self._kraj.set()

    def __aiter__(self):
        return self._tok()

    async def _tok(self):
        yield b"\xff" * 160  # the caller speaks after the start failure: recognition is not brought up
        yield json.dumps({"type": "kraj_govora"})
        await self._kraj.wait()

    def dogadjaji(self) -> list[dict]:
        return [json.loads(x) for x in self.poslato if isinstance(x, str)]

    def kadrova(self) -> int:
        return sum(1 for x in self.poslato if isinstance(x, bytes) and x != agent.SILENCE)


TOKEN = "t" * 32
FRAZA_KADROVA = 7


async def zvonok(konfig: str, pada: str) -> tuple[Klijent, list, dict]:
    """A call with engine konfig; pada says whose connect fails: "eleven" (recognition), "eleven_kljuc" (recognition
    socket accepted, auth_error as the first message), "openai", "gemini", "mozak" (cascade brain warm-up),
    "nema_kljuca" (no Anthropic key at all). -> (bridge, sockets, counters)."""
    otvoreni: list[LazniSoket] = []
    broj = {"mozak_close": 0, "on_frame": 0, "kraj_govora": 0, "kes": []}

    async def connect(url, *a, **kw):
        if (pada == "eleven" and "speech-to-text" in url) or (pada == "openai" and "openai.com" in url):
            raise RuntimeError("server rejected WebSocket connection: HTTP 401 Incorrect API key provided: "
                               "sk-proj-****...0000")
        if pada == "gemini" and "generativelanguage" in url:
            raise RuntimeError("received 1007 (invalid frame payload data) API key not valid. Please pass a valid API key.")
        if pada == "eleven_kljuc" and "speech-to-text" in url:  # live ElevenLabs: socket accepted, refusal as the first message
            return LazniSoket(url, otvoreni, {"message_type": "auth_error",
                                              "error": "You must be authenticated to use this endpoint."})
        return LazniSoket(url, otvoreni)

    async def warm(self):
        raise RuntimeError("Error code: 401 - {'type': 'authentication_error', 'message': 'invalid x-api-key'}")

    async def zatvori_mozak(self):
        broj["mozak_close"] += 1

    async def on_frame(self, ulaw):
        broj["on_frame"] += 1

    async def kraj_govora(self):
        broj["kraj_govora"] += 1

    def kes_get(ime, model="eleven_v4_turbo", jezik="sr", n=0):
        broj["kes"].append(ime)
        return b"\x7f" * 160 * FRAZA_KADROVA

    staro = (websockets.connect, llm.Mozak.warm, llm.Mozak.close, agent.Poziv.on_frame, agent.Poziv.kraj_govora, phrase_cache.get)
    env = {k: os.environ.get(k) for k in (*keys.IMENA, "SEKRETAR_KLJUCEVI", "SEKRETAR_TOKEN")}
    with tempfile.TemporaryDirectory() as d:
        os.environ["SEKRETAR_KLJUCEVI"] = os.path.join(d, "nema")
        os.environ["SEKRETAR_TOKEN"] = TOKEN
        for k in keys.IMENA:
            os.environ[k] = "tajna-vrednost-" + k
        if pada == "nema_kljuca":
            os.environ.pop("ANTHROPIC_API_KEY")
        websockets.connect = connect
        if pada == "mozak":
            llm.Mozak.warm = warm
        llm.Mozak.close = zatvori_mozak
        agent.Poziv.on_frame, agent.Poziv.kraj_govora, phrase_cache.get = on_frame, kraj_govora, kes_get
        k = Klijent({"token": TOKEN, "konfig": konfig, "scenario": "test", "telefon": "+381640000000"})
        try:
            await asyncio.wait_for(agent.handler(k), 10)
        finally:
            (websockets.connect, llm.Mozak.warm, llm.Mozak.close, agent.Poziv.on_frame, agent.Poziv.kraj_govora,
             phrase_cache.get) = staro
            for x, v in env.items():
                if v is None:
                    os.environ.pop(x, None)
                else:
                    os.environ[x] = v
    return k, otvoreni, broj


SLUCAJI = (
    # (configuration, who fails, expected step, how many ElevenLabs sockets get opened, name for the report)
    ("K9P", "mozak", "dvizhok", 2, "cascade: Anthropic 401 on warm-up"),
    ("K9PO", "openai", "dvizhok", 2, "OpenAI Realtime: 401 on connect"),
    ("K9PH", "openai", "dvizhok", 2, "OpenAI half-cascade: 401 on connect"),
    ("K9PG", "gemini", "dvizhok", 2, "Gemini Live: 1007 API key not valid"),
    ("K9PG", "eleven", "stt", 0, "ElevenLabs recognition: 401"),
    ("K9P", "eleven_kljuc", "stt", 1, "ElevenLabs recognition: socket accepted, auth_error as the first message"),
    ("K9P", "nema_kljuca", "dvizhok", 0, "cascade: no Anthropic key on the server"),
)


async def main():
    for konfig, pada, korak, eleven, ime in SLUCAJI:
        k, otvoreni, broj = await zvonok(konfig, pada)
        ev = k.dogadjaji()
        imena = [e["ev"] for e in ev]
        sp = next((e for e in ev if e["ev"] == "start_pao"), {})
        pk = next((e for e in ev if e["ev"] == "poruka_kolegi"), {})
        proveri(f"{ime}: start_pao event (step {korak}, engine, reason), no spreman and no greeting",
                sp.get("korak") == korak and sp.get("dvizhok") == agent.KONFIGI[konfig].dvizhok and sp.get("err")
                and "spreman" not in imena and "pozdrav" not in imena, json.dumps(sp, ensure_ascii=False) + str(imena))
        proveri(f"{ime}: caller hears the \"passing to a colleague\" phrase (frames of the prepared phrase greska), phrase text in the event",
                broj["kes"] == ["greska"] and k.kadrova() >= FRAZA_KADROVA and sp.get("text") == phrase_cache.tekst("greska", "sr", 0),
                f"{broj['kes']} frames {k.kadrova()} {sp.get('text')}")
        proveri(f"{ime}: poruka_kolegi razlog=start_pao with the caller number, the agent hangs up after the phrase",
                pk.get("razlog") == "start_pao" and pk.get("tel_poziva") == "+381640000000"
                and k.zatvoren == (1000, "kraj_agenta") and imena.index("kraj_agenta") > imena.index("start_pao"),
                f"{pk} {k.zatvoren} {imena}")
        proveri(f"{ime}: caller speech after the failure is not recognized (frame and end of speech do not reach STT)",
                broj["on_frame"] == 0 and broj["kraj_govora"] == 0, str(broj))
        el = [s for s in otvoreni if "elevenlabs" in s.url]
        proveri(f"{ime}: all opened sockets closed ({len(otvoreni)} opened, ElevenLabs {len(el)}), call close ran",
                len(el) == eleven and all(s.close_code is not None for s in otvoreni) and "tts_chars" in imena,
                f"{[(s.url[:40], s.close_code) for s in otvoreni]} {imena}")
        if pada == "mozak":
            proveri(f"{ime}: brain client closed with the call", broj["mozak_close"] == 1, str(broj))
        tekst = json.dumps(ev, ensure_ascii=False)
        proveri(f"{ime}: no key and no key mask in the events", "sk-proj" not in tekst and "****" not in tekst and "...0000" not in tekst
                and "tajna-vrednost" not in tekst, sp.get("err", ""))
        s = call_bridge.sboj_zvonka(ev, None)
        ocek = ("vendor key is not set on the server" if pada == "nema_kljuca" else "the vendor does not accept the key")
        proveri(f"{ime}: bridge: last call failure for the owner: step and reason in words, no key",
                s is not None and s["razlog"].startswith(ocek) and s["korak"] == call_bridge.KORAK[korak]
                and "sk-proj" not in s["detalj"] and "then sent" not in s["detalj"], json.dumps(s, ensure_ascii=False))

    # a failure in the middle of a call (the agent hung up after vendor failures) is also the last failure; a successful call is not
    ev = [{"ev": "greska", "seq": 3, "err": "TimeoutError: tišina vendora 5.0 s"},
          {"ev": "poruka_kolegi", "razlog": "vendor", "seq": 3}]
    s = call_bridge.sboj_zvonka(ev, "kaskada")
    proveri("bridge: vendor failure mid-call is the last failure (step: reply mid-call, reason: no connection to the vendor)",
            s is not None and s["korak"] == call_bridge.KORAK["hod"] and s["razlog"] == "no connection to the vendor"
            and s["dvizhok"].startswith("Cascade"), json.dumps(s, ensure_ascii=False))
    d = call_bridge._detalj("ConnectionClosedError: received 1007 (x) API key not valid; "
                            "then sent 1007 (x) API key not valid")
    proveri("bridge: failure detail without the repeated \"then sent\" part", d == "ConnectionClosedError: received 1007 (x) API key not valid", d)
    d = call_bridge._detalj("slovo " * 60)
    proveri("bridge: a long detail is cut at a word boundary with an ellipsis", d.endswith("slovo…") and len(d) <= 201, d)
    proveri("bridge: a call without a failure has no last failure",
            call_bridge.sboj_zvonka([{"ev": "spreman"}, {"ev": "kraj_agenta", "razlog": "zbogom"}], "kaskada") is None)
    with tempfile.TemporaryDirectory() as d:
        proveri("bridge: no failure recorded yet gives None", call_bridge.procitaj_sboj(d) is None)
        call_bridge.zapisi_sboj(d, {"vreme": 1.0, "razlog": "x"})
        proveri("bridge: last failure is written and readable",
                call_bridge.procitaj_sboj(d) == {"vreme": 1.0, "razlog": "x"} and os.listdir(d) == [call_bridge.SBOJ],
                str(os.listdir(d)))
        call_bridge.zapisi_sboj(d, {"vreme": 2.0, "razlog": "Settings file /x cannot be read: save the setting again."})
        r = call_bridge.procitaj_sboj(d)["razlog"]
        proveri("bridge: failure reason is stored without a trailing period (the page adds one)",
                r == "Settings file /x cannot be read: save the setting again", r)

    print(f"\nfailures: {len(greske)}")
    sys.exit(1 if greske else 0)


if __name__ == "__main__":
    asyncio.run(main())
