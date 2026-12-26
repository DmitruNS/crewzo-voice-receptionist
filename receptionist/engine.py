"""Call voice engine: cascade, OpenAI Realtime, Gemini Live, OpenAI half-cascade, selected by a setting.

The turn (agent.Poziv) stays the owner of everything that sets the product rules: frame transport, VAD and gate,
recognition of the caller (our Scribe with any engine), the speech guard (Poziv._u_glas), calendar and actions, call
recording, history, and the instrument events. The engine gives the turn two things:

- the turn's speech `govor(poruke, kontekst, cid)`: an asynchronous stream of (kind, data, t_mono): ("text", a piece of
  reply speech) and ("usage", consumption). For the cascade this is the brain's text, for s2s the output transcript and
  the action tags from function calls;
- the audio output `izlaz(jezik)`: an object with `open_ctx(cid) -> asyncio.Queue`, `send(cid, tekst, flush)`,
  `close_ctx(cid, odbaci)`, `close()` and a `chars` counter. The context queue receives ("audio", mu-law 8 kHz bytes,
  t), ("kraj_dela", None, t), ("final", None, t), ("error", text, t). `send` receives only text that must be spoken:
  speech approved by the guard and code text (the read-back, a ready-made cut phrase); `close_ctx(odbaci=True)` means
  the guard refused or the turn was cancelled and the turn's audio is not needed. The cascade synthesises this text. S2S
  holds the model's audio and releases it in chunks as the guard approves the transcript (Zadrzan): audio plays up to
  the mark of the chunk whose text is the start of the approved text; if the approved text equals the whole transcript,
  the whole model audio plays; otherwise approved text not yet voiced by the model's audio is spoken verbatim by the
  engine with a transcript check, or by our voice, and after a partial release with a margin (s2s_ponovljeno).

At every engine the end of the turn is decided by our detector, so the engine knows nothing about the gate or barge-in:
cancelling a turn means cancelling the turn task (the `govor` stream closes) and `close_ctx`.
"""
import asyncio
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Protocol

from . import audio, keys
from .llm import Mozak
from .tts_elevenlabs import Glas
from .wer import norm

from .config import DVIZHKI, GEMINI_LIVE, KASKADA, OPENAI_POLU, OPENAI_RT  # engine names of the field Konfig.dvizhok
# how code text is voiced on s2s (Konfig.s2s_kod_glas): first the engine's verbatim speech with a transcript check, and
# our voice on a mismatch; or always our voice (fallback mode)
KOD_DVIZHOK, KOD_NAS = "dvizhok", "nas"
# Chunked release. Measured on Gemini (whisper with word timings): the transcript runs ahead of the audio, and when a
# chunk of audio arrives 0.28-1.27 s is still missing up to the end of its words.
OTSTUP_MS = 200  # release stops this far short of the audio at a chunk arrival (leak <= text lag - 200)
ZAPAS_MS = 1500  # after a refusal following a release, repeat from a chunk that arrived no earlier than this before the stop point
ZAPAS_DODATAK_MS = 300  # call margin = max(ZAPAS_MS, the largest lead in the call + this)
# Verbatim speech of code text streams and is released in chunks whose transcript is a verbatim start of the text
# (ZadrzanKoda). Measured live on Gemini: it speaks the read-back at speech pace (9.38 s of audio in 8.04 s), the first
# sound comes 0.93 s after the cut; when all audio was collected until the end of the phrase and a 10 s deadline, the
# caller heard 10+ s of silence after "yes". The deadline applies to audio the caller hears: the first release no later
# than IZGOVORI_PRVI_S from the start (opening the vendor session included), then the stream is silent for no longer
# than IZGOVORI_PAUZA_S; on a deadline, a vendor error, or a transcript mismatch the rest is spoken by our voice.
IZGOVORI_PRVI_S = 3.0
IZGOVORI_PAUZA_S = 2.0


class Izlaz(Protocol):
    """Audio output of the engine (the contract is in the module header); for the cascade it is tts_elevenlabs.Glas."""
    chars: int

    async def open_ctx(self, cid: str) -> asyncio.Queue: ...
    async def send(self, cid: str, text: str, flush: bool = False): ...
    async def close_ctx(self, cid: str, odbaci: bool = False): ...
    async def close(self): ...


_VREME = re.compile(r"\b(\d{1,2}):(\d{2})\b")
_KRAJ_RECI = re.compile(r"\w+$")  # a transcript chunk ends mid-word


def tokeni_teksta(tekst: str) -> list[str | None]:
    """wer.norm of the text that must be spoken, with a connector in place of the HH:MM time: None is an optional "i"
    between hours and minutes ("10:30" is spoken "deset i trideset": Gemini read the confirmation correctly, but norm
    gave [1, 0, i, 3, 0] against [1, 0, 3, 0]). The connector applies only to times in the text, not between arbitrary
    numbers: "dva i tri" does not match "23". The WER instrument (wer.norm) is not touched."""
    out: list[str | None] = []
    pos = 0
    for m in _VREME.finditer(tekst):
        out += norm(tekst[pos:m.start()]) + norm(m.group(1)) + [None] + norm(m.group(2))
        pos = m.end()
    return out + norm(tekst[pos:])


def pojedeno(tokeni: list[str | None], govor: list[str]) -> int | None:
    """How many words of the text (tokeni_teksta, without connectors) the speech govor (wer.norm) covers if it is a
    verbatim start of the text; otherwise None. The connector None accepts the speech's "i" or nothing."""
    i = n = 0
    for w in govor:
        while i < len(tokeni) and tokeni[i] is None:
            i += 1
            if w == "i":
                break
        else:
            if i >= len(tokeni) or tokeni[i] != w:
                return None
            i += 1
            n += 1
    return n


def doslovno(tekst: str, transkript: str) -> bool:
    """The speech transcript matches the text after the WER instrument's normalisation (case, punctuation, Latin for
    Serbian Cyrillic, numbers as words and digit by digit, wer.norm) with the connector "i" in an HH:MM time
    (tokeni_teksta). An empty text matches nothing."""
    t = tokeni_teksta(tekst)
    reci = sum(w is not None for w in t)
    return bool(reci) and pojedeno(t, norm(transkript)) == reci


class Dvizhok:
    """Engine contract. ev is a call instrument event (Poziv.ev), tekuci is the call's current turn (Poziv.cur) or None."""
    ime = ""

    def __init__(self, k, ev: Callable[..., Awaitable[None]], tekuci: Callable[[], Any]):
        self.k, self.ev, self.tekuci = k, ev, tekuci

    async def pripremi(self, jezik: str):
        """Before the greeting: connections and warm-up (the caller does not wait for them in the middle of a turn)."""
        raise NotImplementedError

    async def izlaz(self, jezik: str) -> Izlaz:
        """Audio output in the call language; a dead connection is replaced by a new one."""
        raise NotImplementedError

    def govor(self, poruke: list[dict], kontekst: str, cid: str | None = None) -> AsyncIterator[tuple[str, Any, float]]:
        """The turn's speech; cid is the output context of this turn (open_ctx precedes govor)."""
        raise NotImplementedError

    async def govor_koda(self, tekst: str, cid: str | None = None) -> AsyncIterator[tuple[str, Any, float]]:
        """Turn speech set by code (a repeat of an interrupted read-back is a tag, and the turn voices the read-back
        from its fields): the engine is not asked, there is no consumption."""
        yield "text", tekst, time.monotonic()

    async def zatvori(self) -> int:
        """End of call: connections closed. -> characters of our voice synthesised during the call (event tts_chars)."""
        raise NotImplementedError

    async def prekini_hod(self, cid: str, seq: int | None):
        """Turn cid was cancelled by the caller (barge-in, continued speaking): speech that the engine produces for it
        outside the turn task is cancelled at once. There is nothing to cancel for the cascade and half-cascade: their
        turn speech lives in the turn task, which Poziv stops."""

    # caller audio: frame by frame for an engine that hears the caller itself (s2s, half-cascade); the cascade does not
    # need it (Scribe hears)
    def zvuk_pozivaoca(self, ulaw: bytes, govori: bool):
        """A caller frame (mu-law 8 kHz) and the decision of our speech detector (VAD) on it."""

    def oznaci(self, cid: str, tekstovi: list[str] | None = None):
        """Start of turn cid: caller audio up to this point is the turn's utterance (like o.n_segmenata for text);
        tekstovi are the caller segments (our Scribe) of this utterance."""

    def fiksiran(self, cid: str):
        """Turn cid was released and fixed (Poziv._skini_segmente): its audio is dropped, the next turn hears only the new."""


class UlazZvuka:
    """Buffer of caller audio for an engine that hears the caller itself. The turn's utterance is the audio from the
    last fixation to the turn start mark (oznaci), as the turn's text is the segments up to o.n_segmenata: a cancelled
    turn removes nothing, the next hears everything again; a fixation removes audio up to its turn's mark. Leading
    silence is trimmed to ULAZ_PRE_GOVORA_MS before the first speech frame by our detector: silence while the answer
    played is extra input tokens at the vendor. Audio already sent to the vendor in a cancelled turn is not sent again
    by the next turn (once, a live call re-sent 21.6 s of accumulated audio and the vendor missed the silence deadline):
    `ulaz_hoda` returns the audio after what was sent and the text of the earlier caller segments (our Scribe), which
    the adapter puts as text before the audio."""
    ULAZ_PRE_GOVORA_MS = 500

    def _ulaz_init(self):
        self.ulaz: list[tuple[bytes, bool]] = []  # (frame, speech by VAD)
        self.ulaz_od = 0  # number of frame ulaz[0] from the start of the call
        self.oznake: dict[str, int] = {}  # cid -> number of the frame ending the turn's utterance
        self.tekstovi: dict[str, list[str]] = {}  # cid -> caller segments (Scribe) of the turn's utterance
        self.poslato: tuple[int, int] | None = None  # (end frame, segments) of audio sent to the vendor in an unfixed turn

    def zvuk_pozivaoca(self, ulaw: bytes, govori: bool):
        self.ulaz.append((ulaw, govori))

    def oznaci(self, cid: str, tekstovi: list[str] | None = None):
        self.oznake[cid] = self.ulaz_od + len(self.ulaz)
        self.tekstovi[cid] = list(tekstovi or [])

    def ulaz_hoda(self, cid: str | None) -> tuple[bytes, str]:
        """Turn input for the vendor: (audio after what was sent in a cancelled turn, text of the caller's earlier
        segments); if there is no speech after what was sent: (b"", ""), and the turn goes as the text of the whole
        utterance (history). The adapter marks audio as sent after sending (`poslat`): a turn cancelled before sending
        does not consume the audio."""
        kraj = self.oznake.get(cid) if cid is not None else None
        if kraj is None:
            return b"", ""
        od, ranije = self.ulaz_od, ""
        if self.poslato is not None and self.ulaz_od <= self.poslato[0] <= kraj:
            od = self.poslato[0]
            ranije = " ".join(self.tekstovi.get(cid, [])[:self.poslato[1]])
        okviri = self.ulaz[od - self.ulaz_od:kraj - self.ulaz_od]
        i = next((j for j, (_, g) in enumerate(okviri) if g), None)
        if i is None:
            return b"", ""
        return b"".join(f for f, _ in okviri[max(0, i - self.ULAZ_PRE_GOVORA_MS // audio.FRAME_MS):]), ranije

    def poslat(self, cid: str | None):
        """The audio of turn cid's utterance went to the vendor: until fixation the next turn sends only what follows it."""
        kraj = self.oznake.get(cid) if cid is not None else None
        if kraj is not None:
            self.poslato = (kraj, len(self.tekstovi.get(cid, [])))

    def fiksiran(self, cid: str):
        kraj = self.oznake.pop(cid, None)
        if kraj is None or kraj <= self.ulaz_od:
            return
        del self.ulaz[:kraj - self.ulaz_od]
        self.ulaz_od = kraj
        # marks of earlier cancelled turns point into audio that was dropped: not needed
        self.oznake = {c: n for c, n in self.oznake.items() if n > self.ulaz_od}
        self.tekstovi = {c: t for c, t in self.tekstovi.items() if c in self.oznake}
        if self.poslato is not None and self.poslato[0] <= self.ulaz_od:
            self.poslato = None


class NasGlas:
    """Our ElevenLabs voice (tts_elevenlabs.Glas): one socket per call language, a dead one is replaced. The cascade
    output and the voice for code text on s2s."""
    glasovi: dict[str, Glas]

    async def nas_glas(self, jezik: str) -> Glas:
        g = self.glasovi.get(jezik)
        if g is None or g.ws.close_code is not None:
            # the voice socket was closed by the vendor (1008 etc.): a new socket, otherwise all later answers of the
            # call go to greska
            stari = g
            g = Glas(model=self.k.tts_model, language=jezik)
            if stari is not None:
                await stari.close()
                g.chars = stari.chars  # the quota character count for the call is not lost
                await self.ev("glas_ponovo", jezik=jezik, close_code=stari.ws.close_code)
            await g.connect()
            self.glasovi[jezik] = g
        return g

    async def _zatvori_glasove(self) -> int:
        for g in self.glasovi.values():
            await g.close()
        return sum(g.chars for g in self.glasovi.values())


class Kaskada(NasGlas, Dvizhok):
    """Our cascade: the Claude brain as a stream (llm.Mozak, k.hedge requests and a backup one on a deadline) and the
    ElevenLabs voice (tts_elevenlabs.Glas), one voice socket per call language."""
    ime = KASKADA

    def __init__(self, k, ev, tekuci, mozak: Mozak):
        super().__init__(k, ev, tekuci)
        self.mozak = mozak
        self.glasovi = {}

    async def pripremi(self, jezik: str):
        await self.izlaz(jezik)
        # warm-up consumption (the cache write of the system part on a cold call) as an event for the consumption
        # counter
        await self.ev("mozak_zagrev", usage=await self.mozak.warm())

    async def izlaz(self, jezik: str) -> Glas:
        return await self.nas_glas(jezik)

    async def govor(self, poruke, kontekst, cid=None):
        """The brain stream: k.hedge parallel requests, the first to produce text is taken and the others are cancelled.
        If there is no text by k.mozak_rok_ms, or an error comes before the first text, a backup request to the same
        brain starts at once (without it a vendor failure was noticed only after 40.6 s). An error of all requests
        before text, or of the chosen one after text, is an exception (the greska phrase)."""
        loop = asyncio.get_running_loop()
        qs = asyncio.Queue()

        async def run(i):
            try:
                async for x in self.mozak.stream(poruke, kontekst):
                    await qs.put((i, x))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                await qs.put((i, e))
            finally:
                await qs.put((i, None))

        tasks = [loop.create_task(run(i)) for i in range(max(1, self.k.hedge))]
        rok = loop.time() + self.k.mozak_rok_ms / 1000
        win, rezerva, done, greska = None, False, set(), None

        async def zapasni(razlog):
            nonlocal rezerva
            rezerva = True
            tasks.append(loop.create_task(run(len(tasks))))
            cur = self.tekuci()
            await self.ev("mozak_rezerva", seq=cur.seq if cur else None, razlog=razlog)

        try:
            while len(done) < len(tasks):
                cekaj = None if win is not None or rezerva else max(0.0, rok - loop.time())
                try:
                    i, x = await asyncio.wait_for(qs.get(), cekaj)
                except TimeoutError:
                    await zapasni("rok")
                    continue
                if isinstance(x, Exception):
                    if i == win:
                        raise x
                    greska = x
                    if win is None and not rezerva:
                        await zapasni(f"greska: {type(x).__name__}")
                    continue
                if x is None:
                    done.add(i)
                    if i == win:
                        break
                    continue
                if win is None and x[0] == "text":
                    win = i
                    if len(tasks) > 1 and (cur := self.tekuci()) is not None:
                        cur.t["hedge_win"] = i
                    for j, tk in enumerate(tasks):
                        if j != i:
                            tk.cancel()
                            done.add(j)
                if i == win:
                    yield x
            if win is None and greska is not None:
                raise greska
        finally:
            for tk in tasks:
                tk.cancel()

    async def zatvori(self) -> int:
        # the brain client (the httpx pool of AsyncAnthropic) closes with the call: otherwise its connection outlived
        # every call
        await self.mozak.close()
        return await self._zatvori_glasove()


class Zadrzan:
    """An s2s turn in the output (context cid): the model's audio is held and released in chunks as the guard approves
    the transcript.

    Vendors guarantee neither the order of transcript and audio nor their correspondence in time (Gemini: "no guaranteed
    exact ordering between transcriptions and other modelTurn output"; OpenAI: the order of deltas is not described and
    there is no word markup; checked against the vendor documentation). So the correspondence of audio to words is taken
    from arrival: a transcript chunk remembers how much audio had arrived when it arrived, and when the guard approves
    (send) a text whose normalised start contains the chunk entirely, audio is released up to that mark minus OTSTUP_MS
    (approved text sounds without waiting for the whole transcript). Measured on Gemini: the text leads the audio by
    0.28-1.27 s, so the release lags what was said and unapproved text does not go out; if a vendor starts sending text
    later than audio, no more than (lag - OTSTUP_MS) goes out, and this shows in the event s2s_tekst_kasni (the lead at
    the end of a turn not above zero). End of turn: if everything approved equals the transcript, the rest of the audio
    sounds. Otherwise the model's audio goes no further: if the guard refused (odbaci), nothing; if a part was approved
    (a story about the caller was cut out, or a cut with code text), the approved text not yet released as audio is
    spoken verbatim by the engine or by our voice (_izgovori). After a partial release, repeat from the chunk that
    arrived no earlier than the call margin before the stop point (words may repeat but not be lost; event
    s2s_ponovljeno). Code text (the read-back) never matches the transcript, except when the model said it verbatim
    itself: then its audio sounds, and it is that text."""

    def __init__(self, dv: "S2S", cid: str, q: asyncio.Queue, jezik: str, seq: int | None = None):
        self.dv, self.cid, self.q, self.jezik = dv, cid, q, jezik
        # the turn of the context (S2SIzlaz.open_ctx): turn events (release, refusal, verbatim speech, cancel) carry it,
        # not the call's turn at the moment of the event: by a guard refusal or the end of the call Poziv.cur may
        # already be another turn or None (otherwise s2s_odbaceno came without seq in 23 of 37 live turns)
        self.seq = seq
        self.zvuk: list[tuple[bytes, float]] = []  # the model's audio not yet released
        self.ceo = bytearray()  # the whole model audio of the turn (lead measurement at the end)
        self.pusteno = 0  # bytes of audio released to the caller (mu-law 8 kHz: 8 bytes = 1 ms)
        self.komadi: list[tuple[int, int]] = []  # a chunk: (transcript chars after it, audio bytes at arrival)
        self.do_komada = -1  # the last chunk up to whose mark audio was released
        self.zvuk_gotov = False  # the vendor finished the answer audio
        self.transkript = ""  # the answer speech (output transcript) without action tags
        self.tekst_gotov = asyncio.Event()  # the answer transcript is complete
        self.odobreno = ""  # text to be voiced (send): the model's speech approved by the guard, and code text
        self.pusten = False  # the whole model audio goes to the caller
        self.zatvoren = False
        self.odbacen = False
        self.t_prvi: float | None = None  # first model audio frame (held)
        self.zadatak: asyncio.Task | None = None
        self.snjat = False  # the turn was cancelled by the caller (S2S.prekini_hod): verbatim speech does not start
        self.izgovara = False  # verbatim engine speech is running (the izgovori stream is open)
        # the turn was cut by the adapter before the end of the model's speech (Gemini on a recording function call):
        # the audio ends with a cut, not with the end of speech, so the text lead at the end of the turn is not measured
        # (it gave a false s2s_tekst_kasni of 0 ms)
        self.oborvan = False

    # ---- from the vendor ----
    def dodaj_zvuk(self, data: bytes, t: float):
        if self.t_prvi is None:
            self.t_prvi = t
        self.ceo += data
        if self.pusten:
            self.pusteno += len(data)
            self.q.put_nowait(("audio", data, t))
        else:
            self.zvuk.append((data, t))

    def kraj_zvuka(self, t: float):
        self.zvuk_gotov = True
        if self.pusten:
            self.q.put_nowait(("final", None, t))

    async def dodaj_tekst(self, x: str):
        self.transkript += x
        self.komadi.append((len(self.transkript), len(self.ceo)))
        await self._pusti_deo()

    # ---- from the turn ----
    async def odobri(self, text: str):
        self.odobreno += text
        await self._pusti_deo()

    def _odobren_do(self) -> int:
        """The last transcript chunk whose normalised text up to its end starts the approved text; -1 means none."""
        o, k = tokeni_teksta(self.odobreno), -1
        for i, (c, _) in enumerate(self.komadi):
            w = norm(self.transkript[:c])
            # a chunk at a word or number seam ("dvadeset" | " tri": norm gives 20 while 23 is approved) is not the
            # start of the approved text, but the next one may be, so the search continues. There is no leak: k is
            # chosen only by a chunk whose text is entirely the start of the approved text, and audio up to its mark is
            # the audio of approved text
            if w and pojedeno(o, w) is not None:
                k = i
        return k

    async def _pusti_deo(self):
        if self.pusten or self.odbacen or not self.komadi:
            return
        k = self._odobren_do()
        if k <= self.do_komada:
            return
        granica = self.komadi[k][1] - OTSTUP_MS * 8
        if granica <= self.pusteno:
            return
        prvi = self.pusteno == 0
        self.do_komada = k
        self._izbaci_do(granica)
        await self._javi_pusten(prvi, k)

    async def _javi_pusten(self, prvi: bool, k: int):
        """Event: model audio released up to chunk k (the hold instrument, consumption)."""
        if prvi:
            await self.dv.ev("s2s_pusten", seq=self.seq, nacin="deo",
                             drzano_ms=None if self.t_prvi is None else round((time.monotonic() - self.t_prvi) * 1000))
        await self.dv.ev("s2s_pusten_do", seq=self.seq, zvuk_ms=self.pusteno // 8, komad=k,
                         reci=len(norm(self.transkript[:self.komadi[k][0]])))

    def _izbaci_do(self, granica: int):
        """Audio up to byte granica (from the turn start) goes to the caller; a chunk across the boundary is cut."""
        while self.zvuk and self.pusteno < granica:
            data, t = self.zvuk[0]
            n = min(len(data), granica - self.pusteno)
            self.q.put_nowait(("audio", data[:n], t))
            self.pusteno += n
            if n == len(data):
                self.zvuk.pop(0)
            else:
                self.zvuk[0] = (data[n:], t)

    def _sigurno_od(self) -> int:
        """The first released chunk whose audio may not have sounded to the end: it arrived no earlier than the call
        margin before the stop point (the text leads the audio by no more than the margin, so the words of earlier
        chunks sounded whole)."""
        zapas = self.dv.zapas_ms()
        return next((i for i, (_, b) in enumerate(self.komadi[:self.do_komada + 1]) if b >= self.pusteno - zapas * 8),
                    self.do_komada)

    def _pusteno_tekst(self) -> dict:
        """What the caller heard as model audio after a partial release (analysis.uslisano instrument): pusteno_tekst is
        the text of the chunks before _sigurno_od that certainly sounded; pusteno_do_tekst is the text up to the last
        released chunk (an upper bound: its words may have been cut by the release mark)."""
        j = self._sigurno_od()
        return {"pusteno_tekst": self.transkript[:self.komadi[j - 1][0]].strip() if j > 0 else "",
                "pusteno_do_tekst": self.transkript[:self.komadi[self.do_komada][0]].strip()}

    def zatvori(self, odbaci: bool):
        if self.zatvoren:
            return
        self.zatvoren = True
        self.odbacen = odbaci
        self.zadatak = asyncio.get_running_loop().create_task(self._zavrsi_ili_greska(odbaci))

    async def _zavrsi_ili_greska(self, odbaci: bool):
        """The end of the turn in the background; its failure (our voice did not connect for the rest, the
        verbatim-speech vendor fell) is an "error" in the turn's queue: the reader (Poziv._citaj_glas) takes it down the
        vendor-failure path. Otherwise nobody read the background task's exception, the reader waited on the queue until
        the end of the call, and the turn stayed silent without a phrase. A cancel (CancelledError) is not a failure: it
        passes through."""
        try:
            await self._zavrsi(odbaci)
        except Exception as e:  # noqa: BLE001 - any failure of the end of the turn reaches the reader
            self.q.put_nowait(("error", keys.skrij(f"s2s end of turn: {type(e).__name__}: {e}"), time.monotonic()))

    async def _izmeri(self, seq):
        """The text lead at the end of a turn (ms): the end of speech in the model audio minus the audio at the arrival
        of the last chunk; above the call margin, a repeat after a refusal might not cover a word (s2s_zapas_premasen).
        Not above zero means the text did not lead the end of speech (s2s_tekst_kasni): the vendor's order changed and a
        chunked release may have let out unapproved text. The largest value goes into the margin. A turn cut by the
        adapter (oborvan) is not measured: the end of its audio is a cut, not the end of speech."""
        if self.oborvan:
            return
        f = audio.FRAME
        kraj = next((i + f for i in range(len(self.ceo) - len(self.ceo) % f - f, -1, -f)
                     if audio.is_sound(audio.ulaw2lin(bytes(self.ceo[i:i + f])))), 0)
        if not self.komadi or not kraj:
            return
        ms = (kraj - self.komadi[-1][1]) // 8
        zapas = self.dv.zapas_ms()
        await self.dv.ev("s2s_prednjacenje", seq=seq, ms=ms, zapas_ms=zapas)
        if ms <= 0:
            await self.dv.ev("s2s_tekst_kasni", seq=seq, ms=-ms)
        elif ms > zapas:
            await self.dv.ev("s2s_zapas_premasen", seq=seq, ms=ms, zapas_ms=zapas)
        self.dv.prednjacenje_ms = max(self.dv.prednjacenje_ms, ms)

    async def _zavrsi(self, odbaci: bool):
        seq = self.seq
        if odbaci:
            # guard refusal: the model audio no longer sounds; the context the text went to ends with final, like the
            # voice
            await self.dv.ev("s2s_odbaceno", seq=seq, odobreno=self.odobreno,
                             **(self._pusteno_tekst() if self.pusteno else {}))
            if self.odobreno:  # a release happens only after approval: released audio also ends with final
                self.q.put_nowait(("final", None, time.monotonic()))
            return
        await self.tekst_gotov.wait()
        if self.zvuk_gotov:
            await self._izmeri(seq)
        if doslovno(self.odobreno, self.transkript):
            prvi = self.pusteno == 0
            self.pusten = True
            t = time.monotonic()
            if prvi:
                await self.dv.ev("s2s_pusten", seq=seq, nacin="model",
                                 drzano_ms=None if self.t_prvi is None else round((t - self.t_prvi) * 1000))
            self._izbaci_do(len(self.ceo))
            if self.zvuk_gotov:
                self.q.put_nowait(("final", None, t))
            return
        tekst = " ".join(self.odobreno.split())
        if self.pusteno:
            tekst = await self._ostatak(seq)
        if not tekst.strip():
            if self.pusteno:
                self.q.put_nowait(("final", None, time.monotonic()))
            else:
                await self.dv.ev("s2s_odbaceno", seq=seq, odobreno="")
            return
        if self.snjat:  # barge-in before verbatim speech: do not order speech nobody will hear
            return
        await self._izgovori(seq, tekst)

    async def _ostatak(self, seq) -> str:
        """Approved text after a partial release: from the first chunk that arrived no earlier than the call margin
        before the stop point (the text leads the audio, so the words of the last released chunks may not have sounded
        yet). The repeat goes to the log."""
        zapas = self.dv.zapas_ms()
        j, reci, i = self._posle_cutog()
        ostatak = " ".join(reci[i:])
        await self.dv.ev("s2s_ponovljeno", seq=seq, od_komada=j, zapas_ms=zapas, zvuk_ms=self.pusteno // 8,
                         ponovljeno_reci=len(norm(self.transkript[:self.komadi[self.do_komada][0]]))
                         - len(norm(" ".join(reci[:i]))),
                         tekst=ostatak, **self._pusteno_tekst())
        return ostatak

    def _posle_cutog(self) -> tuple[int, list[str], int]:
        """Approved text after a partial release: (_sigurno_od, the words of the approved text, how many first words
        certainly sounded: their normalised length is not above the text of the chunks before _sigurno_od)."""
        j = self._sigurno_od()
        tokeni = tokeni_teksta(self.odobreno)
        n = (pojedeno(tokeni, norm(self.transkript[:self.komadi[j - 1][0]])) or 0) if j > 0 else 0
        reci = self.odobreno.split()
        i = 0
        while i < len(reci) and sum(w is not None for w in tokeni_teksta(" ".join(reci[:i + 1]))) <= n:
            i += 1
        return j, reci, i

    async def _izgovori(self, seq, tekst: str):
        """Text the caller must hear verbatim (Konfig.s2s_kod_glas = dvizhok): engine speech as a stream (ZadrzanKoda),
        audio is released in chunks whose transcript is a verbatim start of the text; if the whole transcript matched,
        all audio sounds. On a mismatch, a deadline or a vendor error, the part after what certainly sounded is spoken
        by our voice (event s2s_doslovno with ok=False and pusteno_tekst, then s2s_nas_glas with the rest). The model's
        audio of this turn does not sound."""
        if self.dv.k.s2s_kod_glas == KOD_DVIZHOK:
            t0 = time.monotonic()
            zk = ZadrzanKoda(self.dv, self.cid, self.q, self.jezik, tekst)
            self.izgovara = True
            try:
                razlog = await zk.slusaj(self.dv.izgovori(tekst, self.jezik, seq=seq))
            finally:
                self.izgovara = False
            ok = razlog is None and bool(zk.ceo) and doslovno(tekst, zk.izgovoreno)
            if ok:
                zk.pusten = True
                zk._izbaci_do(len(zk.ceo))
            pusteno = ""
            if not ok and zk.pusteno:
                _, reci, i = zk._posle_cutog()
                pusteno, tekst_ostatak = " ".join(reci[:i]), " ".join(reci[i:])
            # govorio: the vendor sent audio or text, so speech was started and paid for even if the transcript is
            # "greska: rok" (audio came, text was late for the deadline): the counter waits for its consumption,
            # otherwise it is a measurement failure, not zero
            await self.dv.ev("s2s_doslovno", seq=seq, ok=ok, tekst=tekst, govorio=zk.primljeno > 0,
                             transkript=zk.izgovoreno if zk.izgovoreno or razlog is None else f"greska: {razlog}",
                             ms=round((time.monotonic() - t0) * 1000),
                             prvi_zvuk_ms=None if zk.t_pusten is None else round((zk.t_pusten - t0) * 1000),
                             **({"razlog": razlog} if razlog else {}), **({"pusteno_tekst": pusteno} if pusteno else {}))
            if ok:
                self.q.put_nowait(("final", None, time.monotonic()))
                return
            if zk.pusteno:
                tekst = tekst_ostatak
                if not tekst.strip():
                    self.q.put_nowait(("final", None, time.monotonic()))
                    return
        await self.dv.ev("s2s_nas_glas", seq=seq, tekst=tekst)
        g = await self.dv.nas_glas(self.jezik)
        cid = self.cid + "-nas"
        q = await g.open_ctx(cid)
        await g.send(cid, tekst + " ", flush=True)
        await g.close_ctx(cid)
        while True:
            kind, data, t = await q.get()
            if kind == "kraj_dela":
                continue
            self.q.put_nowait((kind, data, t))
            if kind != "audio":
                return


class ZadrzanKoda(Zadrzan):
    """Verbatim speech of code text as a stream: the approved text is the code text itself, the transcript is the
    engine's speech (izgovori), the release is the same as for a turn (_pusti_deo: audio up to the mark of the chunk
    whose text is a verbatim start of the code text, minus OTSTUP_MS). Release events are not written: the result is
    s2s_doslovno in Zadrzan._izgovori (first release time is t_pusten)."""

    def __init__(self, dv: "S2S", cid: str, q: asyncio.Queue, jezik: str, tekst: str):
        super().__init__(dv, cid, q, jezik)
        self.odobreno = tekst
        self.t_pusten: float | None = None
        self.transkript_kraj: str | None = None  # the vendor's final transcript, if sent (OpenAI ...transcript.done)
        self.primljeno = 0  # vendor stream events (audio, text, final transcript): >0 means it spoke, so there is consumption

    @property
    def izgovoreno(self) -> str:
        """The speech transcript for the final check: the vendor's final one, otherwise the collected chunks."""
        return self.transkript if self.transkript_kraj is None else self.transkript_kraj

    async def _javi_pusten(self, prvi: bool, k: int):
        if prvi:
            self.t_pusten = time.monotonic()

    def razislo(self) -> bool:
        """The transcript has departed from the text: the last two chunks are not a start of the text (one is a word or
        number seam). A chunk whose transcript is a start of the text with an unfinished last word (OpenAI sends deltas
        inside a word, such as "Zav", "Upis") is not a divergence: only finished words may diverge."""
        k = max(self._odobren_do(), self._nedorecen_do())
        return len(self.komadi) - 1 - k >= 2

    def _nedorecen_do(self) -> int:
        """The last chunk whose transcript ends mid-word (a letter or digit at the end) while the finished words before
        it are a start of the text; -1 means none. An unfinished word is not judged: its wer.norm is not comparable with
        the text ("četi" is not the digit 4, "dva" from "dvadeset" is already the digit 2); it is judged by the next
        chunk, when it finishes. It does not serve for audio: release goes only up to the finished start
        (_odobren_do)."""
        o = tokeni_teksta(self.odobreno)
        k = -1
        for i, (c, _) in enumerate(self.komadi):
            m = _KRAJ_RECI.search(self.transkript[:c])
            if m is not None and pojedeno(o, norm(self.transkript[:m.start()])) is not None:
                k = i
        return k

    async def slusaj(self, tok: AsyncIterator[tuple[str, Any, float]]) -> str | None:
        """Reads the izgovori stream to the end (-> None), a transcript divergence ("razislo"), a deadline ("rok": the
        first release no later than IZGOVORI_PRVI_S, then the stream pause no longer than IZGOVORI_PAUZA_S) or a vendor
        error (the exception name). The stream is closed in any case: the vendor session is not left open."""
        loop = asyncio.get_running_loop()
        razlog = None
        try:
            async with asyncio.timeout(IZGOVORI_PRVI_S) as rok:
                async for kind, x, t in tok:
                    self.primljeno += 1
                    if kind == "audio":
                        self.dodaj_zvuk(x, t)
                    elif kind == "text":
                        await self.dodaj_tekst(x)
                        if self.razislo():
                            razlog = "razislo"
                            break
                    elif kind == "transkript":
                        self.transkript_kraj = x
                    if self.pusteno:
                        rok.reschedule(loop.time() + IZGOVORI_PAUZA_S)
        except TimeoutError:
            razlog = "rok"
        except Exception as e:  # vendor failure: the rest is spoken by our voice
            razlog = type(e).__name__
        finally:
            await tok.aclose()
        return razlog


class S2SIzlaz:
    """s2s audio output (Izlaz) in the call language: the turn contexts are the engine's Zadrzan."""

    def __init__(self, dv: "S2S", jezik: str):
        self.dv, self.jezik = dv, jezik

    @property
    def chars(self) -> int:
        return sum(g.chars for g in self.dv.glasovi.values())

    async def open_ctx(self, cid: str) -> asyncio.Queue:
        q = asyncio.Queue()
        # the call turn opens its own context (Poziv._odgovor: cur = the turn before the turn task); another turn is
        # None, not someone else's seq
        cur = self.dv.tekuci()
        self.dv.konteksti[cid] = Zadrzan(self.dv, cid, q, self.jezik,
                                         cur.seq if cur is not None and getattr(cur, "cid", None) == cid else None)
        return q

    async def send(self, cid: str, text: str, flush: bool = False):
        if (z := self.dv.konteksti.get(cid)) is not None and not z.zatvoren:
            await z.odobri(text)

    async def close_ctx(self, cid: str, odbaci: bool = False):
        if (z := self.dv.konteksti.get(cid)) is not None:
            z.zatvori(odbaci)

    async def close(self):
        pass


class S2S(UlazZvuka, NasGlas, Dvizhok):
    """A speech-to-speech engine in strict mode. The vendor adapter implements `_odgovor(poruke, kontekst, z)`, a stream
    of ("text", transcript speech) / ("akcija", a tag string) / ("usage", consumption); it puts audio into z.dodaj_zvuk
    and z.kraj_zvuka; `izgovori(tekst, jezik)` is verbatim speech of code text as a stream ("audio", mu-law 8 kHz) /
    ("text", a transcript chunk), the end of the stream is the end of speech (deadline and release are ZadrzanKoda);
    `_pripremi`, `_zatvori`."""
    s2s = True

    def __init__(self, k, ev, tekuci):
        super().__init__(k, ev, tekuci)
        self.glasovi = {}
        self.konteksti: dict[str, Zadrzan] = {}
        self.prednjacenje_ms = 0  # the largest text lead over audio measured in this call (Zadrzan._izmeri)
        self._ulaz_init()

    def zapas_ms(self) -> int:
        """Repeat margin after a refusal: max(ZAPAS_MS, the call's lead + ZAPAS_DODATAK_MS)."""
        return max(ZAPAS_MS, self.prednjacenje_ms + ZAPAS_DODATAK_MS)

    async def pripremi(self, jezik: str):
        await self.nas_glas(jezik)  # voice for code text and ready phrases
        await self._pripremi(jezik)

    async def izlaz(self, jezik: str) -> S2SIzlaz:
        return S2SIzlaz(self, jezik)

    async def govor(self, poruke, kontekst, cid=None):
        z = self.konteksti.get(cid)
        if z is None:
            raise RuntimeError(f"s2s: kontekst {cid!r} nije otvoren (open_ctx pre govor)")
        try:
            async for kind, x, t in self._odgovor(poruke, kontekst, z):
                if kind == "text":
                    await z.dodaj_tekst(x)
                    yield kind, x, t
                elif kind == "akcija":
                    # a function call is an action tag in the turn speech: calendar, code read-back and history work as
                    # with the cascade
                    yield "text", x, t
                else:
                    yield kind, x, t
        finally:
            z.tekst_gotov.set()

    async def govor_koda(self, tekst, cid=None):
        # the model did not speak: the transcript is empty, and the turn text (the code read-back) is spoken verbatim by
        # the engine or by our voice
        try:
            yield "text", tekst, time.monotonic()
        finally:
            if (z := self.konteksti.get(cid)) is not None:
                z.tekst_gotov.set()

    async def prekini_hod(self, cid: str, seq: int | None):
        """The turn was cancelled: the verbatim speech running for it (Zadrzan._izgovori) is stopped: the context task
        is cancelled, the izgovori stream is closed (ZadrzanKoda.slusaj, aclose), and the rest is not spoken by our
        voice; speech not yet started will not start. Otherwise the task lived until the end of the call: the vendor
        finished a read-back the caller did not hear (the reader was stopped) and we paid for it. The consumption of
        cancelled speech is whatever the vendor reports (OpenAI: response.done of the cancelled answer, read to the end
        in the background; Gemini sends consumption only with turnComplete, so cancelled speech has none and the counter
        records it as a measurement failure). The turn's model audio and its measurements are not touched. The event
        s2s_snjato carries razlog="perebivanje" (the end of the call is S2S.zatvori, razlog="kraj_zvonka")."""
        z = self.konteksti.get(cid)
        if z is None or z.snjat:
            return
        z.snjat = True
        if z.izgovara and z.zadatak is not None and not z.zadatak.done():
            z.zadatak.cancel()
            await self.ev("s2s_snjato", seq=seq, faza="izgovori", razlog="perebivanje")

    async def zatvori(self) -> int:
        """End of call: the context tasks are cancelled. Running verbatim speech is cancelled with the event s2s_snjato
        razlog="kraj_zvonka" (the caller hung up 10 ms after the read-back started; without the event the counter did
        not know why the speech has no consumption)."""
        for z in self.konteksti.values():
            if z.zadatak is not None:
                idet = z.izgovara and not z.snjat and not z.zadatak.done()  # cancelled by barge-in: already has its event
                z.zadatak.cancel()
                if idet:
                    await self.ev("s2s_snjato", seq=z.seq, faza="izgovori", razlog="kraj_zvonka")
        await self._zatvori()
        return await self._zatvori_glasove()

    def _odgovor(self, poruke, kontekst, z: Zadrzan) -> AsyncIterator[tuple[str, Any, float]]:
        raise NotImplementedError

    def izgovori(self, tekst: str, jezik: str, seq: int | None = None) -> AsyncIterator[tuple[str, Any, float]]:
        raise NotImplementedError

    async def _pripremi(self, jezik: str):
        raise NotImplementedError

    async def _zatvori(self):
        raise NotImplementedError


def napravi(k, ev, tekuci, sistem: str) -> Dvizhok:
    """The call engine by the field Konfig.dvizhok (an unknown name is rejected by Konfig itself at creation)."""
    if k.dvizhok == KASKADA:
        return Kaskada(k, ev, tekuci, Mozak(sistem, model=k.model, thinking=k.thinking))
    if k.dvizhok in (OPENAI_RT, OPENAI_POLU):
        from . import openai_realtime  # the OpenAI websockets package is loaded only by an engine that uses it
        if k.dvizhok == OPENAI_RT:
            return openai_realtime.OpenAIRT(k, ev, tekuci, sistem, model=k.rt_model, glas=k.rt_glas)
        return openai_realtime.OpenAIPolu(k, ev, tekuci, sistem, model=k.rt_model)
    if k.dvizhok == GEMINI_LIVE:
        from . import gemini_live
        return gemini_live.GeminiLive(k, ev, tekuci, sistem, model=k.gem_model)
    raise ValueError(f"unknown dvizhok {k.dvizhok!r} (known: {', '.join(DVIZHKI)})")
