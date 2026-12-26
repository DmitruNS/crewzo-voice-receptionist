"""Test caller: plays the scenario utterances in real time as 20 ms G.711 frames, listens to the agent and measures.

The main metric is the time from the TRUE end of the caller's speech (the last 10 ms frame above the threshold in the
source audio of the utterance) to the arrival of the first audible frame of the reply. Time is time.monotonic() of the
same host as the agent.

Usage: .venv/bin/python -m receptionist.caller_bot --konfig K1 --scen 1,2,3 --out runs/<name>
"""
import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import time
import urllib.request

import numpy as np
import websockets

from . import audio, keys, policy, profile
from .analysis import uslisano
from .scenarios import po_id
from .recording import Snimak

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, "cache", "zvonjac")
SUM = os.path.join(ROOT, "assets", "street_noise.wav")
_PAUZA = re.compile(r"\|(\d+)\|")
ELEVEN = "eleven:"  # a scenario voice "eleven:<voice_id>" means ElevenLabs synthesis of the caller, not edge-tts
ELEVEN_MODEL = "eleven_multilingual_v2"
# after a start refusal the agent hangs up by itself (agent.KRAJ_AGENTA_ROK_S 15 s); longer means the test caller failed
KRAJ_POSLE_OTKAZA_S = 30.0


_LAT2CIR = [("dž", "џ"), ("lj", "љ"), ("nj", "њ")] + list(zip("abvgdđežzijklmnoprstćufhcčš", "абвгдђежзијклмнопрстћуфхцчш"))


def izgovor(glas: str, tekst: str) -> str:
    """Text for synthesizing the caller. The edge-tts sr-RS voices read Latin script wrongly: a voice probe gave a
    Scribe WER of 85.2% on Latin against 15.0% on Cyrillic (voice Sophie). They are given Cyrillic; hr-HR and bs-BA read
    Latin natively."""
    if not glas.startswith("sr-"):
        return tekst
    out = tekst
    for la, ci in _LAT2CIR:
        out = out.replace(la, ci).replace(la.capitalize(), ci.upper()).replace(la.upper(), ci.upper())
    return out


def _eleven(voice: str, tekst: str, p: str):
    """The caller with an ElevenLabs voice (REST text-to-speech, mp3): the Russian edge-tts voices failed with 1006 on
    the same s21 utterances ten attempts in a row, so another synthesis engine is used."""
    req = urllib.request.Request(
        f"https://api.elevenlabs.io/v1/text-to-speech/{voice}?output_format=mp3_44100_128",
        data=json.dumps({"text": tekst, "model_id": ELEVEN_MODEL}).encode(), method="POST",
        headers={"xi-api-key": keys.get("ELEVENLABS_API_KEY"), "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r, open(p + ".tmp.mp3", "wb") as f:
        f.write(r.read())
    os.replace(p + ".tmp.mp3", p)


def sintetizuj(glas: str, tekst: str, rate: str | None = None) -> str:
    """An edge-tts voice by name ("ru-RU-DmitryNeural") or ElevenLabs "eleven:<voice_id>" -> path of the mp3 in the
    cache."""
    os.makedirs(CACHE, exist_ok=True)
    h = hashlib.sha256((f"{glas}|{tekst}" + (f"|{rate}" if rate else "")).encode()).hexdigest()[:20]
    p = os.path.join(CACHE, f"{h}.mp3")
    if not os.path.exists(p) and glas.startswith(ELEVEN):
        _eleven(glas[len(ELEVEN):], tekst, p)
    elif not os.path.exists(p):
        exe = os.path.join(ROOT, ".venv", "bin", "edge-tts")
        cmd = [exe, "--voice", glas, "--text", tekst, "--write-media", p + ".tmp.mp3"]
        if rate:
            cmd.append(f"--rate={rate}")
        for pokusaj in range(3):  # the edge-tts service occasionally answers with an error (seen with ru-RU)
            try:
                subprocess.run(cmd, check=True, capture_output=True, timeout=60)
                break
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                if pokusaj == 2:
                    raise
                time.sleep(2 * (pokusaj + 1))
        os.replace(p + ".tmp.mp3", p)
    return p


def replika_zvuk(glas: str, tekst: str, snr: float | None):
    """-> (pcm 8 kHz after the codec, end of speech in s, [(pause start, pause end)] of inner pauses, clean text)"""
    delovi = _PAUZA.split(tekst)
    chunks, pauze = [], []
    pos = 0
    t_end = 0.0
    for i, d in enumerate(delovi):
        if i % 2 == 1:
            n = int(int(d) * audio.SR / 1000)
            chunks.append(np.zeros(n, dtype=np.int16))
            pauze.append(None)  # filled in below
            pos += n
            continue
        if not d.strip():
            continue
        pcm = audio.to_phone_pcm(sintetizuj(glas, izgovor(glas, d.strip())))
        s0, s1 = audio.speech_bounds(pcm)
        # trim the silence at the edges of the synthesis, keeping 30 ms
        a, b = max(0, int((s0 - 0.03) * audio.SR)), min(len(pcm), int((s1 + 0.03) * audio.SR))
        seg = pcm[a:b]
        if pauze and pauze[-1] is None:
            pauze[-1] = (t_end, (pos) / audio.SR)
        chunks.append(seg)
        t_end = (pos + int((s1 - s0 + 0.03) * audio.SR)) / audio.SR
        pos += len(seg)
    sig = np.concatenate(chunks)
    if snr:  # noise only in the pauses of the utterance: it is added where |sig| < 1
        nz = audio.to_phone_pcm(SUM)
        reps = int(np.ceil(len(sig) / len(nz)))
        nz = np.tile(nz, reps)[: len(sig)].astype(np.float32)
        ps = np.mean(sig.astype(np.float32) ** 2)
        nz *= np.sqrt(ps / (np.mean(nz ** 2) * 10 ** (snr / 10)))
        sig = np.clip(sig.astype(np.float32) + nz * (np.abs(sig) < 1), -32768, 32767).astype(np.int16)
    clean = _PAUZA.sub(" ", tekst)
    clean = re.sub(r"\s+", " ", clean).strip()
    return sig, t_end, [p for p in pauze if p], clean


def dopuna(sc: dict, odgovor: str) -> str | None:
    """The caller's answer to an assistant question after the scenario utterances (scenario field dopuna): the texts of
    all rules whose "ako" is found in the assistant's last reply, in rule order, except the "samo" rules; if there are
    none, the first matching "samo" rule (a confirmation). None means there is nothing to answer. Without this the test
    caller stayed silent on "What is your name?" when the name was recognized as empty, and a booking scenario could
    fail for a reason that belongs to the bench and not to the code."""
    pravila = [x for x in sc.get("dopuna", []) if re.search(x["ako"], odgovor, re.I)]
    osnovna = [x["t"] for x in pravila if not x.get("samo")]
    if osnovna:
        return " ".join(osnovna)
    return pravila[0]["t"] if pravila else None


SVERKA_KODA = re.compile(r"da li je sve tačno", re.I)


def na_sverku(sc: dict, odgovor: str, tekst: str) -> str:
    """The test caller's answer to the code read-back, judged by the actual number: the number read back by the code is
    compared with the scenario number (proveri.tel, profile.tel_cifre). If it matches, or the read-back contains no
    number, the utterance is used as is ("Da, tačno je."); if it differs, the scenario correction is used (field
    ispravka: "Ne, broj nije tačan. Broj je ..."), as a person would say. Answering "yes" to any read-back would let a
    booking go through with a number that Scribe misheard (for example 06492230344 instead of 0642223344): the
    read-back would pass blindly and the "ne" path would never be exercised."""
    pv = sc.get("proveri", {})
    if not (pv.get("tel") and sc.get("ispravka") and SVERKA_KODA.search(odgovor or "")):
        return tekst
    procitano = set(policy.telefoni(odgovor))
    if not procitano or procitano == {profile.tel_cifre(pv["tel"])}:
        return tekst
    return sc["ispravka"]


def pusten_reda(w: list[dict], t_start: float) -> dict | None:
    """The release of the turn that answered the utterance: the first released turn that was also played to the caller
    to the end (odgovor_odsviran), otherwise the first released one. When a number is dictated with pauses, a turn that
    was released in a pause and interrupted by the continuation is not the answer to the utterance: if the row took it,
    the number repeated in the finished turn would not reach the row, and tel_ponovljen would be NO even though the
    number was repeated."""
    pusteni = [e for e in w if e["ev"] == "pusten" and e["t"] >= t_start]
    odsvirani = {e.get("seq") for e in w if e["ev"] == "odgovor_odsviran"}
    return next((e for e in pusteni if e.get("seq") in odsvirani), pusteni[0] if pusteni else None)


def sav(rx: list[tuple[float, bool]], i_fraza: int, od: float, do: float) -> tuple[float | None, float | None]:
    """Seam of the first phrase, from the frames that the caller heard. rx is [(arrival time, audible?)]; i_fraza is the
    index of the frame before which the fraza_kraj_zvuka event arrived (the agent sends it between the last audio frame
    of the phrase and the next one). -> (end of the last audible frame of the phrase, start of the first audible frame
    after it), frames in [od, do); None means nothing audible. The arrival time of a frame is the start of its sound and
    its end is one frame (20 ms) later: without that the seam came out one frame longer than the recording (measured:
    419/421/441 against 400/400/420 ms of silence in the wav). The seam pause is their difference: it includes the
    silence at the edges of the synthesis and the frames the voice did not deliver."""
    kraj = next((t + audio.FRAME_MS / 1000 for t, s in reversed(rx[:i_fraza]) if s and t >= od), None)
    dalje = next((t for t, s in rx[i_fraza:] if s and t < do), None)
    return kraj, dalje


class Zvonjac:
    def __init__(self, url: str, scen: dict, konfig: str, out: str):
        self.url, self.scen, self.konfig, self.out = url, scen, konfig, out
        self.ev: list[dict] = []
        self.rx: list[tuple[float, bool]] = []   # (arrival time, audible?) per agent frame
        self.potolok = 0  # how many times the test caller did not see the end of a reply (the wait ceiling was hit)
        self.rx_pcm: list[np.ndarray] = []
        self.tx_pcm: list[np.ndarray] = []
        self.tx: list[bytes] = []                # queue of frames to the agent
        self.t0 = None
        self.sent_frames = 0
        self.loop_tasks: list[asyncio.Task] = []
        # call recording on the product side (as in web_phone.py): after a caller refusal there is no file, and the test
        # checks the recording refusal by it (analysis.snimanje_fakt). The test caller's own recording _razgovor.wav is
        # the measurement of latencies and of the seam
        self.snimak = Snimak(os.path.join(out, f"s{scen['id']:02d}_{scen['ime']}_snimak.wav"))

    async def _rx(self, ws):
        async for m in ws:
            t = time.monotonic()
            if isinstance(m, bytes):
                pcm = audio.ulaw2lin(m)
                self.rx.append((t, audio.is_sound(pcm)))
                self.rx_pcm.append(pcm)
                self.snimak.agent(pcm)
            else:
                e = json.loads(m)
                e["_rx_i"] = len(self.rx)  # the event arrived before this frame (frames and events share one ws)
                self.ev.append(e)
                self.snimak.dogadjaj(e)

    async def _tx(self, ws):
        sil = b"\xff" * audio.FRAME
        while True:
            self.sent_frames += 1
            target = self.t0 + self.sent_frames * audio.FRAME_MS / 1000
            d = target - time.monotonic()
            if d > 0:
                await asyncio.sleep(d)
            fr = self.tx.pop(0) if self.tx else sil
            self.tx_pcm.append(audio.ulaw2lin(fr))
            self.snimak.zvonjac(self.tx_pcm[-1])
            try:
                await ws.send(fr)
            except websockets.ConnectionClosed:
                return  # the agent hung up (kraj_agenta) or dropped the call: the caller speech stops

    def _zakazi(self, pcm: np.ndarray) -> float:
        """Queue an utterance; returns the computed send time of its first sample (monotonic)."""
        start_frame = self.sent_frames + len(self.tx) + 1
        u = audio.lin2ulaw(pcm)
        for k in range(0, len(u), audio.FRAME):
            fr = u[k:k + audio.FRAME]
            self.tx.append(fr + b"\xff" * (audio.FRAME - len(fr)))
        return self.t0 + start_frame * audio.FRAME_MS / 1000

    async def _metka(self, ws, t: float):
        await asyncio.sleep(max(0.0, t - time.monotonic()))
        await ws.send(json.dumps({"type": "kraj_govora"}))

    def _poslednji_odgovor(self) -> str:
        """The last reply that the assistant finished saying to the caller (odgovor_odsviran): what the caller heard
        (analysis.uslisano: the ready phrase, the s2s code text, a cut, the brain text without tags)."""
        seq = next((e["seq"] for e in reversed(self.ev) if e["ev"] == "odgovor_odsviran"), None)
        return "" if seq is None else uslisano(self.ev, seq)

    def _zakazano(self) -> bool:
        return any(e["ev"] == "akcija" and str(e.get("rezultat", "")).startswith("zakazano") for e in self.ev)

    def _prvi_zvuk_posle(self, t: float):
        for tt, s in self.rx:
            if tt >= t and s:
                return tt
        return None

    async def _cekaj_tisinu(self, posle: float, tisina_s: float = 0.8, timeout: float = 15.0):
        """Wait until the agent speaks after `posle` and then stays silent for tisina_s (or the timeout)."""
        t_lim = time.monotonic() + timeout
        while time.monotonic() < t_lim and not self._kraj_agenta():
            await asyncio.sleep(0.05)
            zv = [tt for tt, s in self.rx if tt >= posle and s]
            if zv and time.monotonic() - zv[-1] >= tisina_s:
                return zv[-1]
        return None

    def _kraj_agenta(self) -> bool:
        """The agent hung up by itself (event kraj_agenta: "I will pass this to a colleague" after a vendor or
        recognition failure, agent._zavrsi_poziv): the call is over as designed, there are no more utterances, and waits
        for a reply do not run into the ceiling."""
        return any(e.get("ev") == "kraj_agenta" for e in self.ev)

    def _hod_zvuci(self) -> bool:
        """An agent turn is sounding: its audio has started (zvuk_hoda), and the turn is not finished
        (odgovor_odsviran), not interrupted (prekid) and not cancelled (otkazano)."""
        poceo = {e.get("seq") for e in self.ev if e.get("ev") == "zvuk_hoda"}
        gotov = {e.get("seq") for e in self.ev if e.get("ev") in ("odgovor_odsviran", "prekid", "otkazano")}
        return bool(poceo - gotov)

    async def _cekaj_kraj_odgovora(self, posle: float, tisina_s: float = 0.8, timeout: float = 20.0):
        """Wait for the end of the agent's reply: no turn is sounding (_hod_zvuci) and then tisina_s of silence (or the
        timeout). A pause inside a sounding turn is not the end: a test caller that waited only 0.8 s of silence would
        interrupt the code read-back at a seam (a pause of 860 ms was seen live); interruption is tested by a separate
        scenario (barge, s23). The timeout ceiling counts from the last sound of the reply, not from the start of the
        wait: a code read-back lasts up to 17 s and the Gemini hold up to 9.7 s, so a ceiling counted from the first
        sound would cut the wait in the middle of a sounding read-back. Expiry is not silent: self.potolok (the potolok
        column of the utterance row)."""
        t_lim = time.monotonic() + timeout
        while time.monotonic() < t_lim:
            await asyncio.sleep(0.05)
            if self._kraj_agenta():
                return None
            zv = [tt for tt, s in self.rx if tt >= posle and s]
            if zv:
                t_lim = max(t_lim, zv[-1] + timeout)
            if self._hod_zvuci():
                continue
            if zv and time.monotonic() - zv[-1] >= tisina_s:
                return zv[-1]
        self.potolok += 1
        return None

    async def run(self):
        sc = self.scen
        replike = [replika_zvuk(sc["glas"], r["t"], sc.get("sum")) for r in sc["replike"]]
        # the follow-up utterances are synthesized before the call (into the cache): synthesis in the middle of a call
        # is synchronous, three edge-tts attempts held the event loop longer than the ping, and the agent dropped the
        # call with 1011. A synthesis failure therefore happens before the call
        for d in sc.get("dopuna", []) + sc.get("posle_zapisa", []) + ([{"t": sc["ispravka"]}] if sc.get("ispravka") else []):
            replika_zvuk(sc["glas"], d["t"], sc.get("sum"))
        # utterances after the booking (field posle_zapisa): they are played in order only after the calendar has booked
        # the caller, so the behaviour after the caller's own booking is checked and not whether the booking was in time
        # (s22). An utterance with an "ako" field is played only if the assistant's last reply matches it (the
        # reschedule read-back "is everything correct?"); otherwise it is skipped, so an assistant that executed the
        # reschedule at once does not get a superfluous "yes"
        posle = list(sc.get("posle_zapisa", []))
        redovi = []
        async with websockets.connect(self.url, max_size=2**22) as ws:
            await ws.send(json.dumps({"scenario": sc["id"], "konfig": self.konfig, "telefon": sc["tel"],
                                      "token": os.environ.get("SEKRETAR_TOKEN", "")}))
            while not any(e["ev"] in ("spreman", "start_pao") for e in self.ev):
                m = await ws.recv()
                if not isinstance(m, bytes):
                    self.ev.append(json.loads(m))
            if any(e["ev"] == "start_pao" for e in self.ev):
                # the call did not start (a vendor refusal at the start): the test caller listens to the agent's phrase
                # until it hangs up and writes the log and the audio, so what the caller heard is visible in
                # _razgovor.wav and in the events
                self.t0 = time.monotonic()
                tx = asyncio.create_task(self._tx(ws))
                try:
                    await asyncio.wait_for(self._rx(ws), KRAJ_POSLE_OTKAZA_S)
                except (TimeoutError, websockets.ConnectionClosed):
                    pass
                tx.cancel()
                await asyncio.gather(tx, return_exceptions=True)
                return self._analiza([])
            self.t0 = time.monotonic()
            rx = asyncio.create_task(self._rx(ws))
            tx = asyncio.create_task(self._tx(ws))
            await self._cekaj_tisinu(self.t0, 0.7, 20)       # greeting
            await asyncio.sleep(0.3)                          # human reaction time
            dopune = 0
            i = 0
            while (i < len(replike) or not self._zakazano() and dopune < sc.get("dopuna_max", 0)
                   or self._zakazano() and posle):
                if self._kraj_agenta():
                    break
                if i < len(replike):
                    spec = sc["replike"][i]
                    pcm, t_end_off, pauze, clean = replike[i]
                    if spec.get("potvrda") and (t := na_sverku(sc, self._poslednji_odgovor(), spec["t"])) != spec["t"]:
                        # the scenario confirmation utterance meets a read-back with a wrong number: the caller corrects
                        # the number
                        spec = {"t": t}
                        pcm, t_end_off, pauze, clean = replika_zvuk(sc["glas"], t, sc.get("sum"))
                elif self._zakazano() and posle:
                    r = posle.pop(0)
                    if r.get("ako") and not re.search(r["ako"], self._poslednji_odgovor() or "", re.I):
                        continue
                    spec = {"t": r["t"]}
                    pcm, t_end_off, pauze, clean = replika_zvuk(sc["glas"], spec["t"], sc.get("sum"))
                else:
                    # the scenario utterances are over and there is no booking: the caller answers what the assistant
                    # asked (dopuna)
                    tekst = None if self._zakazano() else dopuna(sc, self._poslednji_odgovor())
                    if tekst is None:
                        break
                    tekst = na_sverku(sc, self._poslednji_odgovor(), tekst)
                    dopune += 1
                    spec = {"t": tekst}
                    pcm, t_end_off, pauze, clean = replika_zvuk(sc["glas"], tekst, sc.get("sum"))
                i += 1
                if spec.get("barge") and i > 1:
                    # barge-in: start barge ms after the first sound of the previous reply
                    p_prev = redovi[-1]["_t_prvi"]
                    if p_prev:
                        dt_ = p_prev + spec["barge"] / 1000 - time.monotonic()
                        if dt_ > 0:
                            await asyncio.sleep(dt_)
                t_start = self._zakazi(pcm)
                t_end = t_start + t_end_off
                # the true end-of-speech mark for the oracle (K1O); +20 ms: the frame holding the end of speech has
                # already gone to the agent
                self.loop_tasks.append(asyncio.create_task(self._metka(ws, t_end + audio.FRAME_MS / 1000)))
                await asyncio.sleep(max(0, t_end - time.monotonic()) + 0.02)
                t_prvi = None
                lim = time.monotonic() + 12
                while time.monotonic() < lim and not self._kraj_agenta():
                    t_prvi = self._prvi_zvuk_posle(t_end)
                    # wait for actual sound: the agent sends kraj_spam at the end of the brain text, BEFORE the sound of
                    # the goodbye (leaving earlier would leave both utterances without a latency value)
                    if t_prvi:
                        break
                    await asyncio.sleep(0.02)
                redovi.append({"_t_start": t_start, "_t_end": t_end, "_t_prvi": t_prvi, "_pauze": pauze,
                               "_clean": clean, "_barge": bool(spec.get("barge"))})
                nxt = sc["replike"][i] if i < len(sc["replike"]) else None
                if nxt and nxt.get("barge"):
                    continue
                if t_prvi:
                    bilo = self.potolok
                    await self._cekaj_kraj_odgovora(t_prvi, 0.8, 20)
                    redovi[-1]["_potolok"] = self.potolok > bilo
                await asyncio.sleep(0.4)
            await asyncio.sleep(1.0)
            try:
                await ws.send(json.dumps({"type": "kraj"}))
            except websockets.ConnectionClosed:
                if not self._kraj_agenta():
                    raise  # the agent dropped the call without kraj_agenta: a run failure, not an ending
            await asyncio.sleep(0.5)
            tx.cancel()
            rx.cancel()
            for tk in self.loop_tasks:
                tk.cancel()
        return self._analiza(redovi)

    def _analiza(self, redovi):
        ev = self.ev
        os.makedirs(self.out, exist_ok=True)
        base = os.path.join(self.out, f"s{self.scen['id']:02d}_{self.scen['ime']}")
        with open(base + "_dogadjaji.jsonl", "w", encoding="utf-8") as f:
            for e in ev:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        # call recording: caller on the left channel, agent on the right (by frame arrival time)
        n = max(len(self.tx_pcm), len(self.rx_pcm))
        L = np.concatenate(self.tx_pcm + [np.zeros(audio.FRAME, np.int16)] * (n - len(self.tx_pcm)))
        R = np.concatenate(self.rx_pcm + [np.zeros(audio.FRAME, np.int16)] * (n - len(self.rx_pcm)))
        mix = np.clip(L.astype(np.int32) + R.astype(np.int32), -32768, 32767).astype(np.int16)
        audio.write_wav(base + "_razgovor.wav", mix)
        self.snimak.zapisi()
        rows = []
        for i, r in enumerate(redovi):
            t_end = r["_t_end"]
            t_next = redovi[i + 1]["_t_start"] if i + 1 < len(redovi) else float("inf")
            w = [e for e in ev if r["_t_start"] <= e["t"] < t_next]
            def first(name, after=t_end):
                xs = [e for e in w if e["ev"] == name and e["t"] >= after]
                return xs[0] if xs else None
            pusten = pusten_reda(w, r["_t_start"])
            seq = pusten["seq"] if pusten else None
            def ofseq(name):
                xs = [e for e in w if e["ev"] == name and e.get("seq") == seq]
                return xs[0] if xs else None
            def ms(e, t_end=t_end):
                return None if e is None else round((e["t"] - t_end) * 1000)
            ack = ofseq("ack")
            t_prvi = r["_t_prvi"]
            t_smisl = t_prvi
            if ack and t_prvi:
                # the length of the ready ack phrase is known from the cache; look for the first audible frame after its
                # end
                from . import phrase_cache
                ack_len = len(phrase_cache.get("ack")) / audio.SR
                t_smisl = self._prvi_zvuk_posle(t_prvi + ack_len - 0.15)
            # first phrase: the meaningful reply is the first sound after the sound of the phrase (the smart
            # continuation or a replacement), and the seam is the pause between them as the caller heard it
            fk = ofseq("fraza_kraj_zvuka")
            t_fk = t_dalje = None
            if fk and t_prvi:
                t_fk, t_dalje = sav(self.rx, fk["_rx_i"], t_prvi, t_next)
                t_smisl = t_dalje
            pf = ofseq("prva_fraza")
            lazni = [e for e in w if e["ev"] == "pusten" and e["t"] < t_end]
            stt = " ".join(e.get("text", "") for e in w if e["ev"] == "stt_final" and e["t"] <= (pusten["t"] if pusten else t_next))
            # everything recognized in the utterance window: for the WER (after a false cut-off the tail of the
            # utterance arrives after the release)
            stt_sve = " ".join(e.get("text", "") for e in w if e["ev"] == "stt_final")
            mk = ofseq("mozak_kraj")
            # the utterance was answered with a ready phrase instead of a reply: greska (a vendor refusal) is not part
            # of the latency (analysis.sazmi), politika is part of it as a meaningful refusal; both are counted
            # separately. Which phrase replaced the turn audio: a ready phrase (zamena) or a cut phrase; "politika" only
            # when no phrase is named. Writing every cut as "politika", including the reschedule read-back question,
            # would make the check svoja_zapis_bez_odbijanja treat it as a refusal
            frazy = [e.get("fraza") for e in self.ev if e["ev"] in ("zamena", "razrez") and e.get("seq") == seq]
            zamena = "greska" if ofseq("greska") else (frazy[-1] or "politika" if frazy else
                                                       "politika" if ofseq("politika") else "")
            rows.append({
                "scen": self.scen["id"], "rep": i + 1, "konfig": self.konfig, "barge": int(r["_barge"]),
                "lat_ms": None if t_prvi is None else round((t_prvi - t_end) * 1000),
                "lat_smisleno_ms": None if t_smisl is None else round((t_smisl - t_end) * 1000),
                "vad_kraj_ms": ms(first("vad_kraj", t_end - 0.3)),
                "commit_ms": ms(first("commit")), "stt_ms": ms(first("stt_final")),
                "llm_prvi_ms": ms(ofseq("llm_prvi")), "tts_tekst_ms": ms(ofseq("tts_tekst")),
                "tts_prvi_ms": ms(ofseq("tts_prvi")), "pusten_ms": ms(pusten),
                "ack": int(ack is not None), "lazni_prekid": len(lazni),
                "otkazano": sum(1 for e in w if e["ev"] == "otkazano"),
                "prekid": sum(1 for e in w if e["ev"] == "prekid"),
                # the test caller did not see the end of the reply: 20 s with no new sound while the turn still sounds,
                # or no silence
                "potolok": int(bool(r.get("_potolok"))),
                "politika": (ofseq("politika") or {}).get("razlog", ""),
                "zamena": zamena, "seq": seq,
                "akcija": ";".join(e["tag"] for e in w if e["ev"] == "akcija"),
                "kalendar": ";".join(e["rezultat"] for e in w if e["ev"] == "akcija" and e.get("rezultat")),
                "prebaci": (first("prebacivanje", r["_t_start"]) or {}).get("sazetak", ""),
                "tts_chars": (mk or {}).get("tts_chars"),
                "sav_ms": None if t_fk is None or t_dalje is None else round((t_dalje - t_fk) * 1000),
                "prva_fraza": (pf or {}).get("fraza") or "",
                "prva_razlog": "" if pf is None else (pf.get("razlog") or "ok"),
                "prva_greska": (pf or {}).get("greska") or "",
                "zvonjac": r["_clean"], "stt": stt.strip(), "stt_sve": stt_sve.strip(),
                "odgovor": (mk or {}).get("text", "").replace("\n", " "),
                # what the caller heard (the scenario checks look at it): for s2s the brain text is the model transcript
                "cuo": "" if seq is None else uslisano(ev, seq).replace("\n", " "),
            })
        return rows


COLS = ["scen", "rep", "konfig", "barge", "lat_ms", "lat_smisleno_ms", "vad_kraj_ms", "commit_ms", "stt_ms",
        "llm_prvi_ms", "tts_tekst_ms", "tts_prvi_ms", "pusten_ms", "ack", "lazni_prekid", "otkazano", "prekid",
        "politika", "akcija", "prebaci", "tts_chars", "zvonjac", "stt", "odgovor", "stt_sve", "zamena", "seq", "kalendar",
        "sav_ms", "prva_fraza", "prva_razlog", "prva_greska", "cuo", "potolok"]


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--konfig", default="K1")
    ap.add_argument("--scen", default="")
    ap.add_argument("--out", required=True)
    ap.add_argument("--url", default="ws://127.0.0.1:18765")
    a = ap.parse_args()
    ids = [int(x) for x in a.scen.split(",") if x]
    os.makedirs(a.out, exist_ok=True)
    tsv = os.path.join(a.out, f"replike_{a.konfig}.tsv")
    new = not os.path.exists(tsv)
    with open(tsv, "a", encoding="utf-8") as f:
        if new:
            f.write("\t".join(COLS) + "\n")
        for sc in po_id(ids):
            rows = await Zvonjac(a.url, sc, a.konfig, a.out).run()
            for r in rows:
                f.write("\t".join("" if r[c] is None else str(r[c]).replace("\t", " ") for c in COLS) + "\n")
                f.flush()
                print(f"s{r['scen']} r{r['rep']} lat={r['lat_ms']} stt={r['stt_ms']} llm={r['llm_prvi_ms']} "
                      f"tts={r['tts_prvi_ms']} lazni={r['lazni_prekid']} | {r['odgovor'][:90]}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
