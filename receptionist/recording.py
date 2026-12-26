"""Call recording on the product side and the caller's refusal of it.

When the caller refuses, the assistant says (per profile.PRAVILA) that it no longer records; at that moment the agent
sends the SNIMANJE_ISKLJUCENO event (agent.Poziv._snimanje). The bridge that writes the audio (web_phone.py, the test
caller in caller_bot.py) hands every agent event to this module: after a refusal no audio is stored at all (frames
already recorded are dropped, no file is written), and everything is removed from the event log after the refusal
except the calendar action data (name, phone, appointment time).
"""
import json
import os

import numpy as np

from . import audio

SNIMANJE_ISKLJUCENO = "snimanje_iskljuceno"
# after a refusal the log keeps only the time and order of events; a calendar action also keeps its tag and result (the
# booking data)
_POLJA_POSLE = {"ev", "t", "seq", "_t_rx", "_rx_i"}
_POLJA_AKCIJE = {"tag", "rezultat"}


class Snimak:
    """Call audio in one channel (caller and agent mixed frame by frame)."""

    def __init__(self, putanja: str):
        self.putanja = putanja
        self.zvonjac_pcm: list[np.ndarray] = []
        self.agent_pcm: list[np.ndarray] = []
        self.iskljuceno = False

    def zvonjac(self, pcm: np.ndarray):
        if not self.iskljuceno:
            self.zvonjac_pcm.append(pcm)

    def agent(self, pcm: np.ndarray):
        if not self.iskljuceno:
            self.agent_pcm.append(pcm)

    def dogadjaj(self, e: dict):
        if e.get("ev") == SNIMANJE_ISKLJUCENO and not self.iskljuceno:
            self.iskljuceno = True
            self.zvonjac_pcm.clear()
            self.agent_pcm.clear()

    def zapisi(self) -> str | None:
        """The recording file, or None: the caller refused recording or there was no audio."""
        n = max(len(self.zvonjac_pcm), len(self.agent_pcm))
        if self.iskljuceno or not n:
            if os.path.exists(self.putanja):  # a file left by an earlier run must not pass for this call
                os.remove(self.putanja)
            return None
        tisina = [np.zeros(audio.FRAME, np.int16)]
        L = np.concatenate(self.zvonjac_pcm + tisina * (n - len(self.zvonjac_pcm)))
        R = np.concatenate(self.agent_pcm + tisina * (n - len(self.agent_pcm)))
        audio.write_wav(self.putanja, np.clip(L.astype(np.int32) + R.astype(np.int32), -32768, 32767).astype(np.int16))
        return self.putanja


def beleska(ev: list[dict]) -> list[dict]:
    """Event log for storage: after a recording refusal, without the conversation text; a calendar action keeps its tag
    and result."""
    out, posle = [], False
    for e in ev:
        if posle:
            polja = _POLJA_POSLE | (_POLJA_AKCIJE if e.get("ev") == "akcija" else set())
            e = {k: v for k, v in e.items() if k in polja}
        out.append(e)
        posle = posle or e.get("ev") == SNIMANJE_ISKLJUCENO
    return out


def odbijeno(putanja_dogadjaja: str) -> bool:
    """The caller refused recording: the call event log contains SNIMANJE_ISKLJUCENO."""
    if not os.path.exists(putanja_dogadjaja):
        return False
    with open(putanja_dogadjaja, encoding="utf-8") as f:
        return any(json.loads(x).get("ev") == SNIMANJE_ISKLJUCENO for x in f if x.strip())
