"""Voice: ElevenLabs WebSocket text-to-dialogue/multi-stream-input, one warm socket per call, one context per reply.

Why dialogue: the plain text-to-speech/stream-input endpoint answers HTTP 400 unsupported_model for eleven_v4_turbo,
eleven_v3_conversational and eleven_v3 ("Use the text-to-dialogue websocket endpoint instead"), measured.

Format ulaw_8000: already telephone format, no transcoding. The brain text is fed in chunks as it arrives.
Saving the free-tier quota: the `stedi` mode sends only the first sentence of a reply to the voice, no longer than
config.stedi_znakova (the first words determine the latency of the first sound); the rest of the text is written to
the log but not spoken. A measured run without a cap synthesized 867 characters for 14 replies.
"""
import asyncio
import base64
import json
import time
from urllib.parse import urlencode

import websockets

from . import keys

VOICE = "IKne3meq5aSn9XLyUdCD"  # voice used for the latency measurements


class Glas:
    def __init__(self, model="eleven_v4_turbo", voice=VOICE, language="sr", stability=0.5, output_format="ulaw_8000"):
        # output_format: ulaw_8000 for the receptionist phone line; a PCM format such as pcm_24000 can be requested
        # instead
        q = {"model_id": model, "output_format": output_format, "language_code": language}
        self.url = f"wss://api.elevenlabs.io/v1/text-to-dialogue/multi-stream-input?{urlencode(q)}"
        self.model = model
        self.voice = voice
        self.stability = stability
        self.opened: set[str] = set()
        self.zatvoreni: set[str] = set()  # contexts that have already been sent close_context
        self.ws = None
        self.queues: dict[str, asyncio.Queue] = {}
        self.chars = 0
        self._reader = None
        self._ka = None

    async def connect(self):
        self.ws = await websockets.connect(self.url, additional_headers={"xi-api-key": keys.get("ELEVENLABS_API_KEY")},
                                          max_size=2**23, ping_interval=10)
        self._reader = asyncio.create_task(self._read())
        # the socket is closed after 20 s without messages (measured: 1008 "No message received within 20s");
        # keep a service context open and send keep_alive every 8 s
        await self.ws.send(json.dumps({"context_id": "ka", "voices": [self.voice], "inputs": []}))
        self._ka = asyncio.create_task(self._keepalive())

    async def _keepalive(self):
        while True:
            await asyncio.sleep(8)
            try:
                await self.ws.send(json.dumps({"context_id": "ka", "keep_alive": True}))
            except Exception:
                return

    async def _read(self):
        async for raw in self.ws:
            t = time.monotonic()
            m = json.loads(raw)
            cid = m.get("context_id") or m.get("contextId")
            q = self.queues.get(cid)
            if q is None:
                continue
            if m.get("audio"):
                await q.put(("audio", base64.b64decode(m["audio"]), t))
            # end of the audio of a part sent with flush (the first phrase of a turn): measured to arrive after its last
            # audio and before the audio of the next part, even if the next part was sent before the first one finished
            if m.get("is_final_audio_for_turn"):
                await q.put(("kraj_dela", None, t))
            if m.get("isFinal") or m.get("is_final"):
                await q.put(("final", None, t))
            if m.get("error") or (m.get("message") and not m.get("audio")):
                await q.put(("error", str(m)[:300], t))

    async def open_ctx(self, cid: str) -> asyncio.Queue:
        """Register the queue; the context itself is created by the first text (the voices field in the first
        message)."""
        q = asyncio.Queue()
        self.queues[cid] = q
        return q

    async def send(self, cid: str, text: str, flush: bool = False):
        if not text or cid in self.zatvoreni:
            return  # the vendor does not accept a closed context and drops the whole socket with 1008
        self.chars += len(text)
        msg = {"context_id": cid, "inputs": [{"text": text, "voice_id": self.voice}]}
        if cid not in self.opened:
            self.opened.add(cid)
            msg["voices"] = [self.voice]
            msg["voice_settings"] = {"stability": self.stability}
        if flush:
            msg["flush"] = True
        await self.ws.send(json.dumps(msg))

    async def flush(self, cid: str):
        await self.ws.send(json.dumps({"context_id": cid, "flush": True}))

    async def close_ctx(self, cid: str, odbaci: bool = False):
        """odbaci: the guard refused the reply (engine.Izlaz contract); the voice closes the context the same way.

        The context is closed only if text was sent into it. For a context that was never opened the vendor treats
        close_context as a first message without voices and closes the WHOLE socket with 1008 (a draft cancelled before
        its first text left the call without a voice).

        A repeated close_context for the same context also makes the vendor close the whole socket with 1008 "Context
        ... is closing and cannot accept more messages" (stedi closed the context, a barge-in cancel closed it again,
        and every later reply of the call ended in greska): so the context is closed once."""
        if cid not in self.opened:
            self.queues.pop(cid, None)
            return
        if cid in self.zatvoreni:
            return
        self.zatvoreni.add(cid)
        try:
            await self.ws.send(json.dumps({"context_id": cid, "close_context": True}))
        except Exception:
            pass

    async def close(self):
        try:
            await self.ws.send(json.dumps({"close_socket": True}))
            await self.ws.close()
        except Exception:
            pass
        for t in (self._reader, self._ka):
            if t:
                t.cancel()
