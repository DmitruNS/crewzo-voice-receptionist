"""Test-bench configurations (K1, K2, ...). Each changes one condition against its base, so comparisons stay fair."""
from dataclasses import dataclass, asdict

# Upper bound on how long the agent's close() waits for a heard turn that is still finishing after hang-up. The brain
# phase from mozak_start to mozak_kraj measured p99 3.68 s, max 3.73 s over 462 turns (98 bench calls); at the limit the
# turn is cancelled. The bridge (web_phone.py) waits for the agent's result one second longer after "kraj", otherwise
# akcija/posle_kraja of a late turn never reached the call log.
DOVRSI_POSLE_KRAJA_S = 10.0


# Call voice engines (receptionist/engine.py): our cascade, OpenAI Realtime speech-to-speech, OpenAI half-cascade (their
# ear and text brain, our voice), Gemini Live speech-to-speech
KASKADA, OPENAI_RT, OPENAI_POLU, GEMINI_LIVE = "kaskada", "openai_rt", "openai_polu", "gemini_live"
DVIZHKI = (KASKADA, OPENAI_RT, OPENAI_POLU, GEMINI_LIVE)
S2S_DVIZHKI = (OPENAI_RT, GEMINI_LIVE)


@dataclass
class Konfig:
    ime: str = "K1"
    # end-of-utterance detection (detector: Silero VAD at 8 kHz, speech threshold vad_prag)
    vad_prag: float = 0.5
    t_commit_ms: int = 120     # pause before the STT commit and the speculative brain start
    t_tts_ms: int = 250        # pause before text is fed to the voice (saves quota on cancelled turns)
    t_gate_ms: int = 450       # pause before audio reaches the caller (guards against barge-in)
    # A phone number is still being dictated at the end of the utterance (policy.diktat_broja): the gate waits for a
    # longer pause. People dictate in groups with 0.5-1.5 s pauses; at 450 ms the reply to a fragment was spoken and then cut
    # off. 0 disables it
    t_broj_ms: int = 1600      # the number is certainly incomplete
    t_broj_mozda_ms: int = 1000  # length at which a number may be complete (9 digits with a leading 0, 8 after +381)
    min_govor_ms: int = 200    # minimum speech length to count as an utterance
    # Speech since the previous commit is shorter than min_govor_ms (a lone "A" before a pause): commit only after this
    # pause. Otherwise a 200 ms pause inside "A ... skidanje kamenca?" split the utterance into "A s-" and "Ok."
    t_commit_kratko_ms: int = 500
    smart_turn: bool = False   # K3: smart-turn v3 end-of-turn model instead of a fixed gate
    partial_start: bool = False  # K8: brain starts on the first quiet VAD frame from the last partial STT
    orakul: bool = False       # K1O: STT commit on the true end-of-speech mark (oracle), not the detector
    # brain
    model: str = "claude-haiku-5-5"
    thinking: str = "disabled"
    hedge: int = 1             # number of parallel brain requests (the first to answer wins)
    # Deadline for the brain's first text: if there is no text by then, or an error comes first, a backup request to the
    # same brain starts in parallel and the first to answer wins (without it a vendor failure was noticed only after
    # 40.6 s). 1000 ms covers the measured p99 of 750 ms for the first token (n=144: p99 730 ms, max 750 ms) with a
    # 250 ms margin
    mozak_rok_ms: int = 1000
    # voice
    tts_model: str = "eleven_v4_turbo"
    stedi: bool = True         # only the first sentence goes to the voice, up to stedi_znakova chars
    min_reci_prvi: int = 2     # first chunk of a reply goes to the voice after this many whole words (K9: 1)
    stedi_znakova: int = 40    # first sound depends on the first words; the tail does not affect latency
    ack: bool = False          # K-ack: a cached acknowledgement phrase plays while the brain thinks
    # The first phrase of a turn comes from a fast model (receptionist/fast_model.MODELI) and the smart model continues;
    # None means the turn runs without it
    brza_model: str | None = None
    spekulacija: bool = True   # K4 (control): the brain starts only after the gate
    stt_model: str = "scribe_v2_realtime"
    stt_jezik: str | None = "sr"   # without a language Scribe recognised Serbian speech as Ukrainian
    # The recognition language follows the call language (Poziv.jezik): with a fixed sr, Scribe wrote a Russian-dictated
    # phone number as Serbian words with junk, and the brain stored +381 60 550 0163 instead of
    # 555. False keeps the whole call on stt_jezik (None lets Scribe detect the language)
    stt_prati_jezik: bool = True
    # Text produced by code (read-back, a ready-made phrase) on s2s engines: either the engine's own verbatim
    # speech with a transcript check ("dvizhok"), or always our voice ("nas"). The cascade does not read this field
    s2s_kod_glas: str = "dvizhok"
    # Call voice engine (one of DVIZHKI); a bench configuration field here, a per-tenant setting in production
    dvizhok: str = KASKADA
    rt_model: str = "gpt-realtime-2.1-mini"  # OpenAI Realtime model for openai_rt and openai_polu
    rt_glas: str = "marin"  # OpenAI Realtime voice for openai_rt (fixed before the first audio of the session)
    # Gemini Live model for gemini_live: the name was checked against a live models.list call (bidiGenerateContent)
    gem_model: str = "models/gemini-4-live"

    def __post_init__(self):
        """A configuration the engine cannot follow fails at creation (agent start), not as a silent degradation
        during a call."""
        if self.dvizhok not in DVIZHKI:
            raise ValueError(f"{self.ime}: unknown dvizhok {self.dvizhok!r} (known: {', '.join(DVIZHKI)})")
        if self.s2s_kod_glas not in ("dvizhok", "nas"):
            raise ValueError(f"{self.ime}: s2s_kod_glas {self.s2s_kod_glas!r} (dvizhok|nas)")
        if self.dvizhok in S2S_DVIZHKI:
            # s2s releases the model's audio in chunks as the transcript is approved (engine.Zadrzan); approved text is
            # not re-voiced by either the model or our voice. stedi closes the output after the first sentence: the
            # unchecked tail would be held back and the rest of the turn would not sound in the model's voice. The fast
            # model's first phrase (brza_model) is our voice before the model speaks: the caller would hear two voices in
            # every turn. Both are rejected at creation, not silently degraded
            if self.stedi:
                raise ValueError(f"{self.ime}: s2s dvizhok {self.dvizhok} requires stedi=False")
            if self.brza_model:
                raise ValueError(f"{self.ime}: s2s dvizhok {self.dvizhok} does not work with brza_model")

    def dict(self):
        return asdict(self)


KONFIGI = {
    "K1": Konfig(),
    "K1O": Konfig(ime="K1O", orakul=True),
    "K2": Konfig(ime="K2", t_gate_ms=250),
    "K3": Konfig(ime="K3", smart_turn=True),
    "K4": Konfig(ime="K4", spekulacija=False),
    "K5": Konfig(ime="K5", tts_model="eleven_v3_conversational"),
    "K6": Konfig(ime="K6", hedge=2),
    "K7": Konfig(ime="K7", ack=True),
    "K8": Konfig(ime="K8", partial_start=True),
    "K9": Konfig(ime="K9", min_reci_prvi=1),
    # K9 plus a first phrase from a fast model; one condition against K9
    "K10": Konfig(ime="K10", min_reci_prvi=1, brza_model="groq_qwen27"),
    "K10H": Konfig(ime="K10H", min_reci_prvi=1, brza_model="haiku55"),  # control: the fast model is Haiku 5.5
    "PUN": Konfig(ime="PUN", stedi=False),  # full replies voiced: for listening to recordings
    # For live conversation: the whole reply is spoken (stedi=True voiced only the first sentence up to 40 characters, and
    # a price range was cut off mid-sentence); the K9P/K10P pair differs by one condition
    "K9P": Konfig(ime="K9P", min_reci_prvi=1, stedi=False),
    "K10P": Konfig(ime="K10P", min_reci_prvi=1, brza_model="groq_qwen27", stedi=False),
    # recognition language control: Scribe language detection (no language_code) against the call language of K9P; one condition
    "K9PA": Konfig(ime="K9PA", min_reci_prvi=1, stedi=False, stt_jezik=None, stt_prati_jezik=False),
    # voice engines against K9P, one condition: the engine (K9PO2 against K9PO: the model)
    "K9PO": Konfig(ime="K9PO", min_reci_prvi=1, stedi=False, dvizhok=OPENAI_RT),
    "K9PO2": Konfig(ime="K9PO2", min_reci_prvi=1, stedi=False, dvizhok=OPENAI_RT, rt_model="gpt-realtime-2.1"),
    "K9PH": Konfig(ime="K9PH", min_reci_prvi=1, stedi=False, dvizhok=OPENAI_POLU),
    "K9PG": Konfig(ime="K9PG", min_reci_prvi=1, stedi=False, dvizhok=GEMINI_LIVE),
}
