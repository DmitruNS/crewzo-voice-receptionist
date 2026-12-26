"""ElevenLabs Scribe Realtime: WebSocket wss://api.elevenlabs.io/v1/speech-to-text/realtime.

Audio is sent as it comes from the line: ulaw_8000, 20 ms frames (the receptionist phone line). Another format, for
example pcm_16000, is selected by `audio_format`, and the sample rate in the chunk message is derived from it. Commit
is either manual (decided by the bench turn control) or by the vendor VAD (commit_strategy=vad), for comparing
configurations.
"""
import asyncio
import base64
import json
import time
from urllib.parse import urlencode

import websockets

from . import keys

URL = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
# the socket closed without our close(): vendor or network drop. Without this event _read would end silently and the
# call would be left with no recognition and no replies; on this event the agent reconnects (agent.Poziv._stt_obnovi)
ZATVOREN = "zatvoren"
# the vendor sends its first message right after the handshake: session_started for an accepted key, auth_error for a
# wrong one (measured live: 0 ms after the handshake, 5/5 and 3/3). Waiting for it in connect adds no start delay; the
# timeout covers a silent vendor
PRVA_PORUKA_S = 5.0


class ScribeOdbijen(ConnectionError):
    """The vendor accepted the socket but refused the session in its first message (auth_error, quota exhausted, etc.):
    there will be no recognition. Without this check connect would succeed and the refusal would arrive later as a close
    with code 1000, so the owner would read "vendor closed the connection" instead of "does not accept the key"."""


class ScribeRT:
    def __init__(self, on_event, language="sr", model="scribe_v2_realtime", commit_strategy="manual",
                 vad_silence_secs: float | None = None, keyterms: list[str] | None = None,
                 audio_format: str = "ulaw_8000"):
        self.on_event = on_event  # callback(kind, text, t_mono)
        self.sample_rate = int(audio_format.rsplit("_", 1)[1])  # ulaw_8000 -> 8000, pcm_16000 -> 16000
        q = {"model_id": model, "audio_format": audio_format, "commit_strategy": commit_strategy}
        if language:
            q["language_code"] = language
        if vad_silence_secs is not None:
            q["vad_silence_threshold_secs"] = str(vad_silence_secs)
        self.url = f"{URL}?{urlencode(q)}"
        self.keyterms = keyterms
        self.ws = None
        self.config = None
        self._reader = None
        self._zatvaram = False

    async def connect(self):
        """The connection is ready when the vendor has opened the session (session_started); a refusal in the first
        message raises ScribeOdbijen, silence longer than PRVA_PORUKA_S raises TimeoutError; in both cases the socket is
        closed."""
        self.ws = await websockets.connect(self.url, additional_headers={"xi-api-key": keys.get("ELEVENLABS_API_KEY")},
                                          max_size=2**22, ping_interval=10)
        try:
            prvo = json.loads(await asyncio.wait_for(self.ws.recv(), PRVA_PORUKA_S))
            vrsta = prvo.get("message_type", "?")
            if vrsta != "session_started":
                tekst = prvo.get("error") or prvo.get("message") or prvo.get("text") or ""
                raise ScribeOdbijen(keys.skrij(f"{vrsta}: {tekst}")[:300])
        except BaseException:
            await self.ws.close()
            raise
        self.config = prvo.get("config")
        self._reader = asyncio.create_task(self._read())

    async def _read(self):
        razlog = "kraj"
        try:
            async for raw in self.ws:
                t = time.monotonic()
                msg = json.loads(raw)
                kind = msg.get("message_type", "?")
                if kind == "session_started":
                    self.config = msg.get("config")
                self.on_event(kind, msg.get("text") or msg.get("error") or msg.get("warning") or "", t)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            razlog = keys.skrij(f"{type(e).__name__}: {e}")[:200]
        if not self._zatvaram:
            self.on_event(ZATVOREN, razlog, time.monotonic())

    async def send(self, zvuk: bytes, commit: bool = False):
        await self.ws.send(json.dumps({"message_type": "input_audio_chunk",
                                       "audio_base_64": base64.b64encode(zvuk).decode(),
                                       "commit": commit, "sample_rate": self.sample_rate}))

    async def close(self):
        self._zatvaram = True
        if self.ws:
            await self.ws.close()
        if self._reader:
            self._reader.cancel()
