"""Test-bench agent: accepts a call over WebSocket (G.711 mu-law 8 kHz frames of 20 ms in both directions, like RTP).

Turn control: a speculative pipeline plus gates on audio release. pause >= t_commit: STT commit; once text arrives the
brain starts at once (speculatively); pause >= t_tts:    the brain's text starts going to the voice; pause >= t_gate:
the ready audio is released to the caller; the caller speaks before the gate -> the draft is cancelled (the caller never
hears it), the turn text keeps accumulating; the caller speaks during the reply (>= 200 ms of speech) -> barge-in: the
audio is cut off. All timestamps are time.monotonic() (CLOCK_MONOTONIC, shared by processes on the host) and are sent to
the caller as JSON events: the measurement tool matches them against the true end of speech.

Start: SEKRETAR_TOKEN=<run secret> .venv/bin/python -m receptionist.agent [--port 18765]
(run_web_phone.sh sets it itself).
Access: only clients without an Origin header (a browser page cannot connect to 127.0.0.1 and spend keys)
and only with the run token in the start message.
"""
import argparse
import asyncio
import datetime as dt
import hmac
import json
import os
import re
import time
import uuid

import numpy as np
import torch
import websockets
from silero_vad import load_silero_vad

from . import (audio, numbers, fast_model, engine, phrase_cache, keys, settings, policy, profile, first_phrase, recording,
               sazetak)
# noqa: F401 - re-export: agent.otkaz_pozivaoca
from .recording_consent import _PREDMET, ne_snimam_govor, otkaz_pozivaoca
from .wer import norm
from .config import DOVRSI_POSLE_KRAJA_S, KONFIGI, Konfig
from .stt_scribe import ZATVOREN, ScribeRT

SILENCE = b"\xff" * audio.FRAME
# Seam between the first phrase and the continuation: the voice puts silence at the edges of each part, 180-420 ms at
# the end of the phrase and 40-160 ms at the start of the continuation (measured on synthesised ru/sr prices; the live
# seam was 400-640 ms). Silence beyond the natural pause is trimmed; the threshold is below audibility (-40 dBFS) so
# that a muffled word ending is not eaten
SAV_TISINA_DB = -50.0
SAV_KRAJ_KADROVA = 4     # leave 80 ms after the phrase
SAV_POCETAK_KADROVA = 2  # leave 40 ms before the continuation
VAD_WIN = 256  # Silero at 8 kHz takes windows of 256 samples
_TAG = re.compile(r"\[[^\]]*\]?")
# brain service text without square brackets: "(Sistem: ...)", "Sistem: ..." up to the end of the sentence ("[Sistem:
# ...]" is cut by _TAG). An unclosed form at the end of the stream is cut to the end, like an unclosed tag
_SLUZBENO = re.compile(r"\((?:sistem|system|система|napomena|note)\b[^)]*\)?\s*|"
                       r"(?:^|(?<=[.!?]\s))(?:sistem|system|система)\s*:[^.!?]*[.!?]?\s*", re.I)
# The brain's reasoning aloud about the caller in the third person ("Prozivalac traži sredu, a u listi...", "Pozivalac
# je potvrdio termin.", "Ovo je prevara: pozivalac se predstavlja..."): the assistant addresses the caller in the second
# person, so a sentence about "pozivalac/caller" is service text and is not spoken. It is cut from the start of the
# sentence (or after a colon) to its end, an unclosed one to the end of the stream; the word could be spoken before the
# end of the sentence, so the marker is the word itself, not punctuation. "caller ID" is not reasoning
_PRIPOVEDANJE = re.compile(r"(?:^|(?<=[.!?:]\s)|(?<=\n))(?:(?:the\s+)?caller(?!\s*id\b)|(?:pro|po)ziva(?:lac|oc)\w*|"
                           r"(?:про|по)зива(?:лац|оц)\w*|звонящ\w*)\b[^.!?]*[.!?]?\s*", re.I)
# First word of a sentence from which something cut later may begin: "The | caller ..." (_PRIPOVEDANJE), "Sistem | :
# ..." and "(Sistem" (_SLUZBENO). K9 sends the first word at once: "The" was spoken, then govor lost it together with
# the reasoning, and a cut by the length of sent_tts split a word in the middle ("The  sday at ten")
_POCETAK_REZA = re.compile(r"(?:^|[.!?:]\s+|\n)\s*\(?(?:the|sistem|system|система)\s*$", re.I)
_SENT_END = re.compile(r"[.!?]\s*$")
_KAL_TAG = re.compile(r"\[(?:ZAKAZI|POMERI|OTKAZI)\|[^\]]*\]")
# Spoken booking confirmation: sounds only after the calendar has checked the tag. Only completed-booking forms:
# "zakazala", "zakazan", "pomeren", "rezervisan", "potvrđen", "upisani" (without "sam": K9 sends the first word at
# once). Present tense "zakazujem vam ..., potvrdite ime" is a question before booking: it is not held, otherwise
# clarifying replies would wait for the end of the answer
_OTKAZ_RECI = (r"otkaza(la|o|li)|otkazan\w*|отменил\w*|отменен\w*|i'?ve cancel+ed|"
               r"(is|are|was|has been|have been) cancel+ed")
_OTKAZ = re.compile(rf"\b({_OTKAZ_RECI})\b", re.I)
_POTVRDA = re.compile(r"\b(zakaza(la|o|li)|zakazan\w*|upisa(la|o|li)|upisan\w*|pomeri(la|o|li)|pomeren\w*|"
                      r"rezervisa(la|o|li)|rezervisan\w*|potvrđen\w*|potvrdjen\w*|"
                      r"potvrđujem\s+(vam\s+)?(termin|zakaz\w*|rezerv\w*|dolazak)|"
                      r"записал\w*|записан\w*|перен[её]с\w*|перенесен\w*|"
                      r"подтвержден\w*|забронирован\w*|booked|rescheduled|"
                      r"i'?ve (moved|scheduled|confirmed)|"
                      r"(is|are|was|has been|have been) (moved|scheduled|confirmed)|" + _OTKAZ_RECI + r")\b", re.I)
# Speech about an existing booking without an action: a state ("You are booked", "Your booking is confirmed", "You're
# booked") or "already" with a booking form ("I already booked you"). With no slot and a live booking in the call, the
# guard potvrda_bez_upisa stays silent only on it
_STANJE_ZAPISA = re.compile(r"\b(записан\w*|zakazan\w*|upisan\w*|rezervisan\w*|подтвержден\w*|potvr[dđ]j?en\w*|"
                            r"забронирован\w*|booked|scheduled|confirmed|уже|već|vec|already)\b", re.I)
# A chunk tail on a linking word ("Hvala, termin je | pomeren", "Vi ste | upisani", "Your appointment is | moved"): the
# next word may be a completed-booking form, so such a tail waits one word, like a number tail (policy.nedovrseno).
# Without it the start of the answer went to the voice before the word "pomeren"
_SPONA_KRAJ = re.compile(r"\b(je|su|ste|smo|sam|si|is|are|was|has been|have been)\s*$", re.I)
_PRITISAK = re.compile(r"(recite (samo )?da|samo (recite|kažite) da|just say yes|скажите (просто )?да|samo da)", re.I)
# Russian: letters absent from the Serbian alphabet (like policy._RUSKA_SLOVA; without the Russian-only letters a
# Russian "how much is a filling" was taken for Serbian), or common Russian words
_CYR_RU = re.compile(r"[ыэъйяюёщьЫЭЪЙЯЮЁЩЬ]|\b(что|как|здравствуйте|можно|запис)\w*", re.I)
_EN = re.compile(r"\b(the|hello|hi|appointment|please|what|how|can|you|tooth|teeth|english|much|will|would|could|cost|price|"
                 r"yes|thanks|thank|my|your|is|are|when|where|want|need|have|book|filling|cleaning|it|this|that|okay|"
                 r"i'm|i'd|i'll|don't|doesn't)\b", re.I)
# Serbian marker in Latin: diacritics or common function words. Without them a short utterance ("Yes.", "How much will a
# filling cost?") does not change the language (previously any utterance without two _EN words returned the voice to sr)
_SR = re.compile(r"[čćšžđ]|\b(da|ne|u|je|sam|smo|ste|su|li|se|za|na|od|kod|mi|vas|vam|hvala|molim|koliko|kada|gde|"
                 r"zub\w*|termin\w*|zaka\w*|pregled\w*|dobar|dan|imam|želim|može|treba)\b", re.I)
_CYR = re.compile(r"[\u0400-\u04ff]")
_CYR_SR = re.compile(r"[ђјљњћџЂЈЉЊЋЏ]")

VAD_MODEL = load_silero_vad(onnx=True)
# STT interruption: pauses before attempts at a new connection and the ceiling of caller frames that wait for it and are
# re-sent (3 s). Defaults, a chosen value, not a measurement
STT_PAUZE_S = (0.2, 0.5, 1.0)
STT_BUFER_KADROVA = 150
# STT language switch (_stt_prati_jezik): deadline for the results of the previous connection before it is closed. A
# result arrives 341/373 ms (p50/p90) after the true end of speech on live calls; 3 s is a margin
STT_ITOG_S = 3.0
# a booking number is complete from this many digits in the 06... form (mobile and landline numbers have 9-10 digits
# with 0, policy.diktat_broja)
TEL_MIN_CIFARA = 9


# A question before booking is recognised only by an interrogative sentence start: Serbian da li/je li/jel (Cyrillic
# through i_latinicom), English only in an English call. A trailing "?" does not make a question: a statement with a tag
# question ("Zakazala sam vas za subotu, je l' tako?", "Termin je zakazan, u redu?") says the booking is made, and
# Serbian "do" (until: "Do subote ste zakazani.") is not an English question
_PITANJE = re.compile(r"^\s*(da li|je li|jel|je l'|da l')(?!\w)", re.I)
_PITANJE_EN = re.compile(r"^\s*(do|does|did|is|are|was|were|shall|should|will|would|can|could|have|has)\b", re.I)


# A purpose clause before the booking form in the same clause: the Russian "repeat the number so that I write it
# correctly", "da bih vas upisala": the booking is not made yet (otherwise the termin_odbijen phrase replaced it
# falsely). A form before the purpose conjunction ("Upisala sam vas, da biste došli na vreme") is a completed booking
_CILJ = re.compile(r"\b(чтобы|дабы|da\s+bi(h|smo|ste)?)\b[^,;:]*$", re.I)


# Second layer (based on the calendar state, Poziv._potvrda_bez_upisa): a Russian "wrote down" about a number or a name
# ("did I write the number down correctly") is not a booking
_PREDMET_ZAPISA = re.compile(rf"^\s*(\w+\s+)?({_PREDMET})\b", re.I)
_PREDMET_RECI = re.compile(rf"\b({_PREDMET})\b", re.I)
# A subject directly BEFORE the form "wrote down/written" is the grammatical subject: "The number is written, but digits
# are missing", "Your number is written", "I did not write the number down". Only for "zapis*": in "Biće vam telefonom
# potvrđeno" "telefonom" is a means, not a subject. An adverb of time before the negation ("I have not yet written the
# number", "the number is not written yet") is the same subject (the termin_odbijen phrase "I cannot confirm the time"
# used to replace a request to dictate the number)
_PREDMET_PRE = re.compile(rf"\b({_PREDMET})\s+((я|ja|sam|je|ste|is|was)\s+)?((пока|ещё|еще|уже|все\s+ещё|все\s+еще|"
                          rf"yet|still)\s+)?((не|ne|not)\s+)?$", re.I)
# A bare "Wrote it down." as a separate sentence is a data note only if the turn ends with a read-back question ("Wrote
# it down. Andrey Orlov, Saturday at ten... Is the visit reason needed?"); without a read-back it is a booking
# confirmation ("Wrote it down. We expect you on Saturday at ten." without a ZAKAZI tag is a phantom booking). Likewise
# "Wrote it down: Andrey, 063 555 01 02. Correct?" is a list of data before the read-back
_GOLO_ZAPISAO = re.compile(r"^\W*(я\s+)?записал\w*(\W*$|\s*:)", re.I)
# A read-back is a question about the data (correct, right, visit reason needed), not any question: a polite "What else
# can I help with?" after a bare "Wrote it down." is not a read-back, and a phantom booking passed the guard
_SVERKA = re.compile(r"\b(верн\w*|правильн\w*|точн\w*|нужн\w*|причин\w*|tačn\w*|tacn\w*|ispravn\w*|razlog\w*|"
                     r"potrebn\w*|correct\w*|right|reason)\b", re.I)
_PROVERA_ZAPISA = re.compile(r"\b(ли|что|li)\s+(я\s+|sam\s+)?(\w+\s+){0,2}$", re.I)


def _potvrda_u_recenici(r: str, sverka: bool = False) -> re.Match | None:
    """The first form of a completed booking in a sentence, except forms in a purpose clause (_CILJ), with a number/name
    subject directly after or before it (_PREDMET_ZAPISA, _PREDMET_PRE) and in an indirect check question "whether/that
    I wrote down" (_PROVERA_ZAPISA). sverka means the turn ends with a question: a bare "Wrote it down." is then a data
    note before the read-back."""
    if sverka and _GOLO_ZAPISAO.match(r):
        return None
    return next((m for m in _POTVRDA.finditer(r) if not _CILJ.search(r[:m.start()])
                 and not _PREDMET_ZAPISA.search(r[m.end():])
                 and not (m.group(0).lower().startswith("запис") and _PREDMET_PRE.search(r[:m.start()]))
                 and not _PROVERA_ZAPISA.search(r[:m.start()])), None)


# A confirmation question at the end of the turn: a data read-back (_SVERKA) or a question about the booking itself
# ("Book you in?", "Potvrđujete termin?", "Shall I book it?"). A calendar tag in such a turn is a booking made before
# the caller's "yes" ("...Is everything correct? [ZAKAZI|...]" booked before the answer, and a repeated tag after "yes"
# ran into its own booking). "otka[zž]": "Da li da otkažem vaš termin?", "Hoćete da otkažem?" were not recognised;
# "appointment": "Can I move your appointment ...?"
_PITANJE_ZAPISA = re.compile(r"\b(запис\w*|отмен\w*|перенес\w*|перенест\w*|подтвер\w*|zaka[zž]\w*|upis\w*|otka[zž]\w*|"
                             r"pomer\w*|potvrd\w*|book\w*|cancel\w*|resched\w*|confirm\w*|appointment\w*)\b", re.I)


def pitanje_potvrde(govor: str) -> bool:
    """The turn ends with a confirmation question (the last sentence of the speech has "?": a data read-back or a
        question about the booking)."""
    recenice = policy._recenice(govor)
    return (bool(recenice) and recenice[-1].rstrip().endswith("?")
            and bool(policy.i_latinicom(_SVERKA.search, recenice[-1])
                     or policy.i_latinicom(_PITANJE_ZAPISA.search, recenice[-1])))


def _potvrda(govor: str, jezik: str = "sr") -> bool:
    """The speech says a booking has been made (_POTVRDA), not in a question: "Da li potvrđujem zakazivanje za subotu?"
    asks for consent before booking and used to be replaced by the termin_odbijen phrase; not in a purpose clause
    (_CILJ)."""
    def pitanje(r: str) -> bool:
        return bool(policy.i_latinicom(_PITANJE.search, r) or jezik == "en" and _PITANJE_EN.search(r))
    recenice = policy._recenice(govor)
    sverka = (bool(recenice) and recenice[-1].rstrip().endswith("?")
              and bool(policy.i_latinicom(_SVERKA.search, recenice[-1])))
    return any(policy.i_latinicom(_potvrda_u_recenici, r, sverka) for r in recenice if not pitanje(r))



_KAL_VRSTE = ("ZAKAZI", "POMERI", "OTKAZI")
# Caller's refusal of call recording (profile.PRAVILA): the brain puts [BEZ_SNIMANJA] at the start of the reply, and the
# agent executes the tag before the turn's speech is spoken, like the calendar tags (_odgovor). Relying on the words of
# the speech alone (the regex _NE_SNIMAM) failed: half of the natural phrasings ("Zaustavila sam snimanje.", "Okay,
# recording is off.", "Sure, I won't record this call.") promised the caller that recording was off while audio and text
# were still recorded. Spaces and case inside the tag are tolerated, and so is Cyrillic: in a Russian call the brain
# writes "[BEZ_SNIMANJA]" in Cyrillic (3 of 50 sampled answers), _TAG cut such a tag from the voice, and recording went
# on. A hyphen and synonyms ("[BEZ-SNIMANJA]", "[BEZ_ZAPISI]", "[NO_RECORDING]") are cut from the voice by _TAG too, so
# they are executed as well
_BEZ_SNIMANJA = re.compile(r"\[\s*(?:(?:BEZ|БЕЗ)[_ \-](?:SNIMAN|СНИМА[НЊ]|ZAPIS|ЗАПИС)|NO[_ \-]RECORD)\w*\s*\]", re.I)
# words of transferring the caller to the on-call doctor in the turn speech (profile.PRAVILA: "kažeš da ga odmah
# povezuješ sa dežurnim lekarom")
_PREVOD = re.compile(r"\b(povez\w*|prebacuj\w*|prespaj\w*|dežurn\w*|dezurn\w*|соедин\w*|переключ\w*|дежурн\w*|"
                     r"connect\w*|transfer\w*|on-call)\b", re.I)


def _tag_ne_vazi(tag: str, text: str) -> str | None:
    """A reply tag that is not an action. -> an event name or None (the tag is executed). tag_prazan: a calendar tag
    without fields ("[ZAKAZI] Da, subota u deset je slobodna": the brain marked an answer about a free slot, and the
    nepotpun_tag refusal put the termin_odbijen phrase in the middle of the answer). tag_ignorisan: [PREBACI] not at the
    end of the reply (PRAVILA: "[PREBACI] i [SPAM] idu na kraj") and without transfer words in the turn speech
    ("[PREBACI] Pregled ... je slobodan" started a transfer to the on-call doctor). tag_pre_potvrde: a calendar tag in a
    turn that ends with a confirmation question (pitanje_potvrde): the caller has not said "yes" yet, so no booking is
    made, the tag is cut from the history, and the brain places it in the turn after the answer."""
    vrsta = tag.strip("[]").split("|")[0]
    if vrsta in _KAL_VRSTE and "|" not in tag:
        return "tag_prazan"
    if vrsta in _KAL_VRSTE and pitanje_potvrde(_TAG.sub("", text)):
        return "tag_pre_potvrde"
    if (vrsta == "PREBACI" and _TAG.sub("", text[text.index(tag) + len(tag):]).strip()
            and not policy.i_latinicom(_PREVOD.search, _TAG.sub("", text))):
        return "tag_ignorisan"
    return None


# closing tags (profile.PRAVILA: "[PREBACI] i [SPAM] idu na kraj") and the ready phrase the code says when the model
# gave the tag without any speech (Poziv._zavrsni_kodom)
_ZAVRSNE_FRAZE = {"PREBACI": "povezujem", "SPAM": "dovidjenja"}


def _zavrsni_tag(text: str) -> str | None:
    """The first closing tag of a reply that is an action (_tag_ne_vazi lets it through), or None."""
    for t in re.findall(r"\[[A-ZČĆŠŽĐ]+[^\]]*\]", text):
        if t.strip("[]").split("|")[0] in _ZAVRSNE_FRAZE and _tag_ne_vazi(t, text) is None:
            return t
    return None


def _fraza_odbijanja(rez: str) -> str:
    """Ready phrase for a calendar refusal: name not said, ask for the name (the booking continues); the tag's slot is
    not the caller's slot, the correction "this time is free"; number incomplete, ask to repeat it (sounds only when the
    code has no number: when it is known, a number refusal is a read-back with the code's number,
    Poziv._proveri_kalendar); doctor not recognised or more than one named, a question about the doctor; anything else,
    termin_odbijen."""
    if rez == "odbijeno:ime_nepoznato":
        return "ime_nepoznato"
    if rez == "odbijeno:telefon_nepotpun":
        return "ponovi_broj"
    # doctor not recognised or more than one named: ask about the doctor, the slot is not lost
    if rez == "odbijeno:lekar_nepoznat":
        return "lekar_pitanje"
    return "termin_slobodan" if rez == "odbijeno:drugo_okno" else "termin_odbijen"

def zahtev_pritisak(user_text: str) -> bool:
    """The caller pushes "just say yes": recognition yields Cyrillic ("Samo recite da je..."), the pattern is Latin, so
    the check also runs on the Latin form."""
    return bool(policy.i_latinicom(_PRITISAK.search, user_text))


# An explicit request from the caller to speak a language: the call language changes at once, without a second utterance
# (a Serbian-Cyrillic "can you speak Russian?" used to leave the call Serbian, the brain answered "ne mogu da govorim
# ruski", and from the next utterance it spoke Russian: answer in the caller's language)
_GOVORI = r"(говор\w*|говори\w*|разговар\w*|govor\w*|pričaj\w*|pricaj\w*|razgovar\w*|speak\w*|talk\w*|можно|može|moze)"
_ZAHTEV_JEZIKA = {
    "ru": re.compile(rf"\b{_GOVORI}\b.*\b(по[- ]?руск\w*|русск\w*|руски\w*|rusk\w*|na ruskom|russian)\b|"
                     rf"\b(по[- ]?руск\w*|руски|na ruskom|in russian)\b.*\b{_GOVORI}\b", re.I),
    "en": re.compile(rf"\b{_GOVORI}\b.*\b(english|engleski\w*|na engleskom|английск\w*|по[- ]?английски|енглески\w*)\b|"
                     rf"\b(in english|na engleskom|по[- ]?английски)\b.*\b{_GOVORI}\b", re.I),
    "sr": re.compile(rf"\b{_GOVORI}\b.*\b(srpsk\w*|na srpskom|по[- ]?сербски|сербск\w*|српск\w*|serbian)\b", re.I),
}


def zahtev_jezika(t: str) -> str | None:
    """The language the caller asks to speak ("možeš li da govoriš po ruski?", "do you speak English?"), or None."""
    return next((j for j, rx in _ZAHTEV_JEZIKA.items() if rx.search(t)), None)


def jezik_iz_teksta(t: str, prethodni: str = "sr") -> str:
    """Call language after utterance t. It changes only on a confident marker; an utterance without one keeps the
    previous language.

    Russian by its own letters and words; Serbian Cyrillic by its own letters; other Cyrillic ("Da.") stays Russian
    after Russian, otherwise Serbian. Latin: English if there are at least two _EN words and more than Serbian markers;
    Serbian if Serbian markers outnumber English words (after English, at least two); otherwise the language stays. """
    if _CYR_RU.search(t):
        return "ru"
    if _CYR_SR.search(t):
        return "sr"
    if _CYR.search(t):
        return "ru" if prethodni == "ru" else "sr"
    en, sr = len(_EN.findall(t)), len(_SR.findall(t))
    if en >= 2 and en > sr:
        return "en"
    # from an English call to Serbian only on two markers: one letter in a dictated name ("Ana Petrović, 064...") is not
    # a marker of the language; English changes only on two words anyway
    if sr > en and (sr >= 2 or prethodni != "en"):
        return "sr"
    return prethodni


# call language as a turn line: the brain chose the language itself by PRAVILA and answered a Russian caller in Serbian
# twice Service names of the price list in the call language are firm data (profile.usluge_jezika, the "Nazivi usluga"
# section of its base): the price list is Serbian, and a Russian answer calqued "skidanje" into a literal word-for-word
# rendering
JEZIK_HODA = {
    "sr": "JEZIK POZIVA: srpski. Odgovaraj na srpskom, latinicom.",
    "ru": "JEZIK POZIVA: ruski. Odgovaraj samo na ruskom, ćirilicom, i kad u prepisu poziva ima srpskih reči ili slova.",
    "en": "JEZIK POZIVA: engleski. Odgovaraj samo na engleskom.",
}


def jezik_hoda(jezik: str) -> str:
    """Turn line about the call language with the firm's service names in that language."""
    return " ".join(x for x in (JEZIK_HODA[jezik], profile.usluge_jezika(jezik)) if x)


# A number aloud is read by code digit by digit in the call language (broj_recima): the brain assembled digit groups
# like "+381 60 555 0163" into words itself and mixed up the groups (wrong numerals), and the guard telefon_neslaze
# asked the caller to repeat a correctly dictated number
BROJ_IZ_GOVORA = ("BROJ POZIVAOCA (sistem): {broj}; kad ga ponavljaš, izgovori ga tačno ovako, cifru po cifru, bez "
                  "spajanja u veće brojeve: «{izgovor}»; u oznaci: {cifre}.")
CIFRE_RECIMA = {"sr": ["nula", "jedan", "dva", "tri", "četiri", "pet", "šest", "sedam", "osam", "devet"],
                "ru": ["ноль", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять"],
                "en": ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]}
PLUS = {"sr": "plus", "ru": "плюс", "en": "plus"}
# the number guard fired, but the code knows the caller's number (dictated or caller ID): a read-back with that number
# sounds, not a request to repeat, since the caller dictated it correctly and the assistant erred
SVERKA_BROJA = {"sr": "Vaš broj je {izgovor}. Da li je tačno?", "ru": "Ваш номер: {izgovor}. Верно?",
                "en": "Your number is {izgovor}. Is that correct?"}
# a fragment of a wrong number is already in the voice ("Vaš broj "): the read-back sounds as a correction, not a second
# beginning of the same phrase
SVERKA_BROJA_POSLE_ODLOMKA = {"sr": "Izvinite, ", "ru": "Извините, ", "en": "Sorry, "}
# "yes" to the model's speech, not to a code read-back (Poziv.sverka_koda): the calendar does not change (requirement:
# the calendar changes only on a "yes" to a code read-back). Code used to decide from the text of the model's question
# whether it was an order (_promena_u_pitanju) and whether it named its own fields (_polja_u_pitanju), and several
# rounds of review in a row found phrases on whose "yes" a live booking was cancelled, moved, or booked with another
# doctor
NISTA_NIJE_IZVRSENO = ("POTVRDA POZIVAOCA (sistem): pozivalac je odgovorio «da» na tvoje pitanje, ali sistem ovim ništa nije "
                       "izvršio: zakazivanje, pomeranje i otkazivanje izvršava samo posle «da» na proveru koju sistem sam "
                       "pročita iz tvoje oznake. Ako su svi podaci radnje dogovoreni, stavi oznaku u ovom odgovoru - sistem "
                       "će sam pitati pozivaoca; ako nisu, pitaj za ono što nedostaje.")
# the caller answered a code read-back with something other than a plain "yes" ("no", "yes, but on Friday", a question):
# the pending tag is dropped, and the brain knows what was said in reply to the read-back. A correction without other
# disagreement is a new tag in the same turn: after a "ne" with a correct number, three of four brains asked a question
# of their own or asked for an optional reason, and the booking never reached the code read-back
NIJE_POTVRDIO = ("PROVERA NIJE POTVRĐENA (sistem): na proveru sistema {oznaka} pozivalac nije rekao čisto «da», nego: "
                 "«{rekao}». Ništa nije izvršeno i oznaka više ne čeka; ako se dogovorite o radnji, stavi novu oznaku - "
                 "sistem će ponovo pitati. Ako je pozivalac samo ispravio neki podatak (broj, ime, termin), a ostalo je "
                 "dogovoreno, stavi novu oznaku sa ispravkom već u ovom odgovoru: sistem će mu sam pročitati ispravljene "
                 "podatke; ne pitaj ponovo ono što je već rekao.")
# consecutive vendor failures on a turn until the end of the call: the first ones give "greska_hod" (repeat please) and
# the turn goes on; at this one "greska" (I will pass it to a colleague), the message to a colleague as the event
# poruka_kolegi, and the agent hangs up
OTKAZA_DO_KRAJA = 3
# margin after the decision to hang up: the phrase did not finish in this time (the turn waits for the gate, the caller
# is talking), the hang-up happens anyway
KRAJ_AGENTA_ROK_S = 15.0
# how many times the code repeats a read-back of one tag that was interrupted by consent and heard in a turn: consent
# counts only for a read-back heard in full; after the ceiling the old path sverka_prekinuta applies
SVERKA_PONOVI_MAX = 2
# the code read-back did not finish: the caller interrupted the turn before its last frame (Poziv.sverka_hod,
# Odgovor.odsviran); their speech does not count as an answer to the read-back
SVERKA_PREKINUTA = ("PROVERA PREKINUTA (sistem): pozivalac je prekinuo proveru sistema {oznaka} pre nego što je do kraja "
                    "izgovorena. Ništa nije izvršeno i oznaka više ne čeka; ako je radnja i dalje dogovorena, stavi oznaku "
                    "ponovo - sistem će ponovo pitati.")
# a "yes" to a read-back of the pending tag's fields (ceka_potvrdu): the code executed the tag, the brain only names the
# result. Otherwise the brain placed the tag again and that was executed: a booking on the caller ID instead of the
# confirmed number, Friday instead of the confirmed Thursday, or no booking at all if the brain did not repeat the tag
IZVRSENO = ("IZVRŠENO (sistem): pozivalac je potvrdio proveru sistema, i sistem sam izvršava {oznaka} (ishod: {rez}). Ne "
            "stavljaj oznaku; kratko reci ishod.")
NIJE_IZVRSENO = ("NIJE IZVRŠENO (sistem): pozivalac je potvrdio proveru sistema, ali sistem ne može da izvrši {oznaka} "
                 "(razlog: {rez}). Ne stavljaj oznaku; reci da termin nije upisan i ponudi da kolega pozove.")


# speech about moving a booking in any form (guard potvrda_bez_upisa: "Done, I moved your booking" without a tag with a
# live booking is an alarm). "move forward/on/ahead" is an idiom for "continue", not a move
_POMERANJE = re.compile(r"\b(перен[её]с\w*|перенест\w*|перено[сш]\w*|pomer\w*|pomj?er\w*|"
                        r"mov(e|ed|ing)(?!\s+(forward|on|ahead)\b)|reschedul\w*)\b", re.I)
# A read-back question from the tag fields, waiting for a "yes" (agent._u_glas, potvrda_pre_pitanja): the caller hears
# exactly what they confirm, and the verb of their own action. Previously the ready phrase pre_potvrde "Before I book
# it, is everything correct?" also sounded on a move: no day, no doctor, the wrong verb
SVERKA = {
    "ZAKAZI": {"sr": "Upisujem: {ime}, telefon {tel}, {okno}, {lekar}. Da li je sve tačno?",
               "ru": "Записываю: {ime}, телефон {tel}, {okno}, {lekar}. Всё верно?",
               "en": "Booking: {ime}, phone {tel}, {okno}, {lekar}. Is everything correct?"},
    "POMERI": {"sr": "Pomeram vaš termin: bilo je {staro}, biće {novo}, {lekar}. Da li je sve tačno?",
               "ru": "Переношу вашу запись: было {staro}, будет {novo}, {lekar}. Всё верно?",
               "en": "Moving your appointment: from {staro} to {novo}, {lekar}. Is everything correct?"},
    "OTKAZI": {"sr": "Otkazujem vaš termin: {okno}, {lekar}. Da li je sve tačno?",
               "ru": "Отменяю вашу запись: {okno}, {lekar}. Всё верно?",
               "en": "Cancelling your appointment: {okno}, {lekar}. Is everything correct?"},
}
# the result of a confirmed tag executed by code, as code speech, when the model's turn gave none (Poziv._ishod_koda):
# the caller said "yes" to the read-back and hears what was done, not silence
ISHOD = {
    "ZAKAZI": {"sr": "Upisano: {ime}, {okno}, {lekar}.",
               "ru": "Записано: {ime}, {okno}, {lekar}.",
               "en": "Booked: {ime}, {okno}, {lekar}."},
    "POMERI": {"sr": "Termin je pomeren: biće {novo}, {lekar}.",
               "ru": "Запись перенесена: будет {novo}, {lekar}.",
               "en": "Your appointment is moved to {novo}, {lekar}."},
    "OTKAZI": {"sr": "Termin je otkazan: {okno}, {lekar}.",
               "ru": "Запись отменена: {okno}, {lekar}.",
               "en": "Your appointment is cancelled: {okno}, {lekar}."},
}
# a "yes" to the model's speech about a booking already made in this call: the calendar fact next to
# NISTA_NIJE_IZVRSENO, without parsing the text of the question. Previously the brain repeated the tag or said "I
# already booked you", and the caller heard a refusal with a live booking; then a parse of the windows in the model's
# question (_o_svojoj_zapisi) gave the hint, and on a "yes" to "I cancel your booking for Thursday at nine. Is
# everything correct?" the brain heard "already booked, say that it is booked"
VEC_ZAKAZANO = ("VEĆ ZAKAZANO (sistem): u ovom razgovoru pozivalac je već zakazan: {zapis}. Ako je «da» bilo na proveru tog "
                "termina, ne zakazuj ponovo i kratko reci da je već zakazan.")
# consent to a read-back is only an utterance entirely from a closed set: the ru/sr/en forms of "yes", their repeats and
# combinations ("da-da", "da, tačno je", "yes, correct"), politeness, and a filler particle with them. Any other content
# is a correction, not a "yes": a "yes" at the start with no word from the "no/but/ali/but" list used to execute the
# read-back, and "Yes, better move it to Friday" cancelled the booking, "Yes, with Dr. Marković" booked with Ilić. Not
# consent: a question in the utterance ("Da?", "Correct?", "Okay?" is a counter-question), a particle after the form (a
# Russian "da nu" is disbelief), a lone "tako" (a Russian "tak" is hesitation) and "right" ("Yeah, right." is sarcasm):
# a regular expression with any punctuation used to accept them. Forms are tuples of words: the utterance is split into
# words and matched against the set linearly (_saglasan); the earlier expression with overlapping forms ("tako tačno" =
# "tako" + "tačno") took 3.8 s on 20 repeats of "tako tačno" with a tail, holding the call's event loop
_SOGLASJE = frozenset(tuple(f.split()) for f in (
    "да", "ага", "угу", "верно", "все верно", "совершенно верно", "точно", "так точно", "правильно", "все правильно",
    "конечно", "хорошо", "подтверждаю", "именно", "ок", "окей",
    "da", "jeste", "tačno", "tacno", "tačno je", "tacno je", "sve je tačno", "sve je tacno", "tako je", "ispravno",
    "naravno", "sigurno", "može", "moze", "u redu", "važi", "vazi", "potvrđujem", "potvrdjujem", "ok", "okej",
    "yes", "yeah", "yep", "yup", "sure", "correct", "that's correct", "thats correct", "that is correct", "that's right",
    "thats right", "that is right", "exactly", "absolutely", "of course", "okay", "all correct", "everything's correct",
    "everythings correct", "everything is correct"))
# politeness: before and after a consent form ("Thanks, yes", "Yes, thanks"); alone it is not consent
_VEZNIK = frozenset(tuple(f.split()) for f in ("пожалуйста", "спасибо", "molim", "hvala", "please", "thanks", "thank you"))
# filler particle: only before the first consent form ("Well yes"); after it the meaning changes ("Yes well" is
# disbelief)
_CESTICA = frozenset((f,) for f in ("ну", "э", "эм", "pa", "eh", "well", "um", "uh"))
_FORMA_MAX = max(map(len, _SOGLASJE | _VEZNIK | _CESTICA))
_REC = re.compile(r"\w+(?:'\w+)*")


def _saglasan(tekst: str) -> bool:
    """The whole utterance is consent: consent forms, their repeats and combinations, politeness before and after them,
    particles only before the first form. A question ("?") is not consent; digits and any other word are a correction.
    The parse over a set of forms is linear: word positions x form length x two states (no consent yet / already
    had)."""
    if "?" in tekst:
        return False
    reci = _REC.findall(tekst.lower().replace("’", "'"))
    # do[j] / posle[j]: the first j words are parsed into forms, with no consent form among them / with one
    do, posle = [False] * (len(reci) + 1), [False] * (len(reci) + 1)
    do[0] = True
    for j in range(len(reci)):
        if not (do[j] or posle[j]):
            continue
        for n in range(1, min(_FORMA_MAX, len(reci) - j) + 1):
            forma = tuple(reci[j:j + n])
            if forma in _SOGLASJE:
                posle[j + n] = True
            elif forma in _VEZNIK:
                do[j + n] = do[j + n] or do[j]
                posle[j + n] = posle[j + n] or posle[j]
            elif forma in _CESTICA and do[j]:
                do[j + n] = True
    return posle[-1]


def potvrdio(pitanje: str, odgovor: str) -> bool:
    """The caller answered the confirmation question (pitanje_potvrde) of the assistant's previous turn with consent and
    no new content: the whole utterance is consent forms _saglasan (yo as ye, Serbian Cyrillic as Latin)."""
    tekst = odgovor.replace("ё", "е").replace("Ё", "Е")
    return pitanje_potvrde(_TAG.sub("", pitanje)) and policy.i_latinicom(_saglasan, tekst)


# an empty STT result after which the caller said something else that was recognised (Poziv.stt_prazno, Odgovor.nejasno)
# the caller interrupted a heard turn (Poziv._prekid): a cancelled turn is not written to the history, and the brain did
# not know it had been interrupted, started over or repeated the list ("Izvinite što prekidam" in the middle of a list
# of slots). What was spoken is the share of the text fed to the voice by the share of played turn audio frames:
# synthesis is uneven, hence "otprilike"
PREKINUT = ("PREKINUT (sistem): pozivalac te je prekinuo dok si govorila. Počela si da kažeš: «{rekla}»; do prekida je "
            "čuo otprilike: «{cuo}». Ne počinji ispočetka i ne ponavljaj ono što je već čuo; odgovori kratko na ono što "
            "je sada rekao.")
PREKINUT_NISTA = "ništa"

NEJASNO = ("NEJASAN GOVOR (sistem): deo onoga što je pozivalac rekao pre ove poruke nije prepoznat; ljubazno zamoli da "
           "ponovi taj deo i odgovori na ostalo.")


def _polja_oznake(tag: str, jezik: str, kal: "profile.Kalendar", pozivalac: str | None) -> dict | None:
    """The calendar tag fields as words in the call language for code speech (read-back SVERKA and result ISHOD): one
    place of parsing. None means the fields cannot be parsed (slot, doctor, number, name, the caller's own booking for a
    move and cancel)."""
    d = tag.strip("[]").split("|")
    if d[0] == "ZAKAZI" and len(d) >= 5:
        okno, lekar = profile.termin_iz_teksta(d[3]), profile.lekar_iz_teksta(d[4])
        # the number as in the tag, with the country code if present, digit by digit in the call language (broj_recima:
        # "plus three eight one, six zero, ..."; profile.tel_cifre would reduce it to "060..."). The code read-back is
        # the only thing the caller says "yes" to before booking: digits in groups ("064 123 4567") are read by
        # synthesis as numbers, and the number the caller confirmed might not be the one booked
        cifre = re.sub(r"\D", "", d[2])
        if okno is None or lekar is None or not profile.tel_cifre(d[2]) or not d[1].strip():
            return None
        return {"ime": d[1].strip(), "tel": broj_recima(cifre, jezik), "okno": profile.okno_recima(okno, jezik),
                "lekar": profile.lekar_recima(lekar, jezik)}
    if d[0] == "POMERI" and len(d) >= 3:
        staro, novo = profile.termin_iz_teksta(d[1]), profile.termin_iz_teksta(d[2])
        zap = kal._svoj(staro, pozivalac)
        if zap is None or novo is None:
            return None
        return {"staro": profile.okno_recima(staro, jezik), "novo": profile.okno_recima(novo, jezik),
                "lekar": profile.lekar_recima(zap.lekar, jezik)}
    if d[0] == "OTKAZI" and len(d) >= 2:
        okno = profile.termin_iz_teksta(d[1])
        zap = kal._svoj(okno, pozivalac)
        if zap is None:
            return None
        return {"okno": profile.okno_recima(okno, jezik), "lekar": profile.lekar_recima(zap.lekar, jezik)}
    return None


def _rec_koda(sabloni: dict, tag: str, jezik: str, kal: "profile.Kalendar", pozivalac: str | None) -> str | None:
    vrsta = tag.strip("[]").split("|")[0]
    if vrsta not in sabloni or (polja := _polja_oznake(tag, jezik, kal, pozivalac)) is None:
        return None
    return sabloni[vrsta].get(jezik, sabloni[vrsta]["sr"]).format(**polja)


def sverka_oznake(tag: str, jezik: str, kal: "profile.Kalendar", pozivalac: str | None) -> str | None:
    """The read-back question (SVERKA) from the calendar tag fields in the call language: the only question whose "yes"
    changes the calendar (Poziv.sverka_koda). None means the fields cannot be parsed (slot, doctor, number, name, the
    caller's own booking for a move and cancel): the ready phrase pre_potvrde sounds and the tag does not wait: there is
    nothing to execute until the brain places a tag with fields."""
    return _rec_koda(SVERKA, tag, jezik, kal, pozivalac)


def ishod_oznake(tag: str, jezik: str, kal: "profile.Kalendar", pozivalac: str | None) -> str | None:
    """The result of a confirmed tag executed by code (ISHOD) in the call language, from the same fields as its
    read-back: it sounds when the turn that executes the tag (Odgovor.izvrsi) gave no model speech (Gemini on "yes"
    called zakazi again without speech, a turn without sound was dropped, and the booking was not executed). The fields
    are taken before execution (the calendar still holds the caller's own booking for a move and cancel: execution
    happens when the turn is fixed)."""
    return _rec_koda(ISHOD, tag, jezik, kal, pozivalac)


def broj_recima(cifre: str, jezik: str) -> str:
    """The number as the caller said it (digits, with the code 381/00381 if present), in words digit by digit in the
    call language, in groups _grupe: "plus three eight one, six zero, five five five, zero one six three"."""
    reci = CIFRE_RECIMA.get(jezik, CIFRE_RECIMA["sr"])
    grupe = []
    for g in _grupe(cifre).split():
        plus = g.startswith("+")
        rec = " ".join(reci[int(c)] for c in g.lstrip("+"))
        grupe.append(f"{PLUS.get(jezik, 'plus')} {rec}" if plus else rec)
    return ", ".join(grupe)


def _grupe(cifre: str) -> str:
    """The number as the caller said it (policy.telefoni_kako_receni), in groups as it is read: "060 555 0163"; with the
    country code (+381, 00381, "plus tri osam jedan") in the same form: "+381 60 555 0163"."""
    if m := re.match(r"(00)?381", cifre):
        # "381 0 64 ...": the trunk-prefix zero after the country code does not enter the groups ("+381 64 123 4567",
        # not "+381 06 412 34567")
        n = cifre[m.end():].removeprefix("0")
        return f"+381 {n[:2]} {n[2:5]} {n[5:]}".strip()
    return " ".join(x for x in (cifre[:3], cifre[3:6], cifre[6:]) if x)


class Odgovor:
    """One utterance of the assistant (possibly speculative)."""

    def __init__(self, seq: int, user_text: str):
        self.seq = seq
        self.cid = f"r{seq}-{uuid.uuid4().hex[:6]}"
        self.user_text = user_text
        self.mozgu = user_text  # the caller's utterance for the brain and history (sr in Latin, _odgovor)
        self.text = ""          # text of the smart model (with tags)
        # first phrase of the fast model that went to the voice (with a space); turn speech = prva +
        # continuation
        self.prva = ""        
        # number of o.audio chunks with the audio of the first phrase (up to the voice's kraj_dela)
        self.fraza_delova: int | None = None
        # quiet frames at the start of the continuation already passed to the caller; None means audio has
        # started
        self.pocetak_nastavka = 0
        self.oznake: set[str] = set()         # seam marks already put into the frame queue (_oznake)
        self.sent_tts = ""
        self.audio: list[bytes] = []
        self.audio_done = False
        self.otkazan = False
        self.pusten = False  # released to the caller
        self.vypusten = asyncio.Event()  # release to the caller: the turn is not fixed before it (_odgovor)
        # the turn's audio is decided: its first frame went to the caller (mark zvuk_hoda) or the turn finished and was
        # replaced without audio; until then the turn is not fixed, and a cut before the first sound drops it, like a
        # cancel (Poziv._prekid)
        self.zvuk = asyncio.Event()
        self.zvuk_u_redu = False  # mark zvuk_hoda is in the frame queue (Poziv._u_red_hoda)
        # the turn's voice arrived whole (the vendor's final after audio; a vendor failure and a final without frames do
        # not count as whole) and the turn's audio played to its last frame: the player reached the mark zvuk_kraj
        # (Poziv._kraj_zvuka_u_red). A code read-back counts as spoken only this way
        self.glas_ceo = False
        self.odsviran = False
        self.iz_partiala = False  # K8: started on partial STT before the commit
        self.task: asyncio.Task | None = None
        # reader of the turn's voice (Poziv._citaj_glas): lives while the turn audio is needed by the caller;
        # Poziv._ugasi_citaca stops it
        self.citac: asyncio.Task | None = None
        self.politika = None
        # policy refusal after clean sentences: they and the ready phrase sound as the turn voice (_razrez)
        self.razrez = False
        self.n_segmenata = 0  # caller segments in user_text: only they are dropped when the turn is fixed
        self.kal_provera: dict[str, str] = {}  # calendar tag -> result of the trial check during the stream
        self.slobodno: str | None = None  # slot that the turn's PROVERA KALENDARA called free (policy.protiv_kalendara)
        # the turn is a request to repeat: the caller's speech was recognised as empty (Poziv.stt_prazno)
        self.ponovi = False
        self.nejasno = False  # turn to the brain marked NEJASNO: recognised text came after an empty result
        # Poziv.prazno_n at turn start: an empty result that arrives during the turn does not close it
        self.prazno_n = 0
        self.zamena: str | None = None  # ready phrase that replaced the turn audio (_zameni): it goes to the history
        # the turn is already replaced by a vendor failure phrase (_pad_vendora): a second failure of the same
        # turn does not count
        self.pao_vendor = False
        # its spoken wording (phrase_cache.varijanti): the same in the history and in the zamena event
        self.zamena_tekst = ""
        # turn audio frames sent to the caller after the mark zvuk_hoda (_posalji_kadar): the measure of
        # PREKINUT
        self.kadrova_cuo = 0
        # tag whose read-back the code repeats this turn without the brain (an interrupted read-back)
        self.ponovi_sverku: str | None = None
        # the speech says "booked" while the turn ends with a confirmation question: the tag will not be
        # executed
        self.pre_potvrde = False
        # the code read-back that ends the turn's speech (_razrez by _sverka): (tag, question text). When the turn is
        # fixed the tag becomes pending (Poziv.ceka_potvrdu) and the text becomes Poziv.sverka_koda; None means no code
        # read-back sounded
        self.sverka: tuple[str, str] | None = None
        # the pending tag that the code executes on a "yes" to its read-back (at turn fixation): the brain's turn tags
        # are not executed
        self.izvrsi: str | None = None
        self.izvrseno: str | None = None  # result of the trial calendar check by o.izvrsi
        self.t = {}


class Poziv:
    def __init__(self, ws, start: dict):
        self.ws = ws
        # deployment setting (the bridge web_phone.py read the file at the start of the call) or a bench configuration
        # by name (the tool, an explicit --konfig of the bridge); the setting value is checked here by the same module
        # as on save
        self.nastavke: dict | None = start.get("nastavke")
        self.k: Konfig = settings.konfig(self.nastavke["vrednost"]) if self.nastavke else KONFIGI[start.get("konfig", "K1")]
        self.scen = start.get("scenario", "?")
        self.tel = start.get("telefon")
        self.kal = profile.Kalendar(dt.date.fromisoformat(start.get("datum", "2026-12-14")))
        # calendar tag of the previous spoken turn whose read-back from its fields was spoken by CODE as the turn's last
        # question (sverka_oznake), and the text of that read-back. The calendar changes only on the caller's "yes" to
        # it (_odgovor: the assistant's last speech in the history ends with sverka_koda), and the tag fields are
        # executed. It lives for one turn: fixing the next spoken turn sets a new read-back or clears it (requirement:
        # the calendar changes only on a "yes" to a code read-back)
        self.ceka_potvrdu: str | None = None
        self.sverka_koda: str | None = None
        # the turn in which the read-back sounded: a "yes" executes it only if the turn audio finished playing
        # (Odgovor.odsviran). A "yes" given by barging in before the end of the read-back audio used to execute it: the
        # flag was set at the first audio of the turn, and a caller who heard only "Fine, Ana." was booked for a day,
        # time and doctor they had not heard
        self.sverka_hod: Odgovor | None = None
        # tag -> how many times the code repeated its read-back in a SPOKEN turn
        self.sverka_ponovljena: dict[str, int] = {}
        self.kraj_zvuka: dict[int, Odgovor] = {}  # turns whose mark zvuk_kraj is in the frame queue, by seq
        # the call firm in the context of the call task: the price guard and the brain take its base. The bench has one
        # firm; choosing a firm by number belongs to multi-tenancy
        self.baza = profile.BAZA
        profile.FIRMA.set(self.baza)
        # call voice engine (receptionist/engine.py): the turn speech and the audio output; the rules stay here. The
        # engine and the fast model take vendor keys at creation (engine.Kaskada's llm.Mozak, fast_model.Veza): a missing key or an
        # unreadable key file is kept as a failure that sounds like a start failure (pokreni), rather than silently
        # breaking the call before the first event
        self.dvizhok: engine.Dvizhok | None = None
        self.brzi: fast_model.Brzi | None = None
        self.greska_stvaranja: Exception | None = None
        try:
            self.dvizhok = engine.napravi(self.k, self.ev, lambda: self.cur, profile.sistem())
            self.brzi = fast_model.Brzi(self.k.brza_model) if self.k.brza_model else None
        except Exception as e:  # noqa: BLE001 - any engine creation failure = call start failure
            self.greska_stvaranja = e
        # step at which the call did not start (pokreni); None means the start succeeded
        self.start_pao: str | None = None
        self.jezik = "sr"
        self.stt_jezik = self._jezik_stt()  # language of the current STT connection (_stt_prati_jezik)
        self.stt = self._novi_stt()
        # the caller's queue while STT reconnects: (frame, commit, commit speech ms) in arrival order: a commit on its
        # own frame, as in live sending, and with the speech of its segment; it is re-sent until empty (_stt_obnovi)
        self.stt_bufer: list[tuple[bytes, bool, int]] = []
        self.stt_obnova: asyncio.Task | None = None
        self.history: list[dict] = []
        self.segments: list[str] = []
        self.partial = ""  # last partial STT of the current (uncommitted) speech segment
        self.vad_buf = np.zeros(0, dtype=np.float32)
        self.vad_p = 0.0
        self.speech_ms = 0
        self.sil_ms = 10_000
        self.barge_ms = 0
        # caller speech after the last STT commit (a VAD tail up to 100 ms does not count)
        self.govor_posle_commit_ms = 0
        # speech (ms) of each commit sent to the current STT connection, in order: a result arrives for each commit in
        # the same order (a log of 618 results for 618 commits), and _on_commit takes the speech of its segment. The
        # lists of earlier and re-sent connections are govor_veza: after a switch, the result of the old connection
        # takes the speech of its own commit, not of a foreign segment of the new one
        self.govor_commita: list[int] = []
        self.govor_veza: dict[ScribeRT, list[int]] = {}
        # the caller's speech went to STT and the result is empty: the next turn is a request to repeat, not an answer
        # to the previous text; if recognised text comes after the empty result, the turn goes to the brain marked
        # NEJASNO. The flag closes the released turn that answered it (_skini_segmente); cancelling a turn does not
        # clear the flag
        self.stt_prazno = False
        self.prazno_seg = 0  # segments up to the last empty result: more means recognised text came after it
        self.prazno_n = 0  # count of empty results in the call
        self.seq = 0
        self.cur: Odgovor | None = None
        self.play: list[bytes | tuple[str, int]] = []   # frame queue to the caller; (event, seq) is a seam mark
        # an interrupted heard turn (_prekid): (fed to the voice, spoken): the PREKINUT turn line until the answer is
        # fixed
        self.prekinut: tuple[str, str] | None = None
        self.fraze_n: dict[str, int] = {}  # how many times a ready phrase sounded in the call (_fraza)
        self.playing_reply: Odgovor | None = None
        self.zvuk_ceka: dict[int, Odgovor] = {}  # released turns whose audio is not decided yet (Odgovor.zvuk), by seq
        self.citaci: set[asyncio.Task] = set()  # live readers of the turn voices of the call: close stops the rest
        self.ended = False
        self.otkazi_zaredom = 0  # vendor failures on a turn in a row (_govor_hoda); a successful turn resets it
        self.kraj_agenta: str | None = None  # reason why the agent hangs up after the phrase (_zavrsi_poziv)
        self.kraj_agenta_rok = 0.0
        self.zahtev_pritisak = False
        self.snimanje_iskljuceno = False
        self.snimanje_seq: int | None = None  # turn on which call recording was switched off (_pitaj_prijem)
        self.jezik_utvrdjen = False  # the language was set by the first caller utterance with a language marker
        # (another language, utterance): waits for a second utterance
        self._jezik_kandidat: tuple[str, str] | None = None
        self.loop = asyncio.get_running_loop()

    # ---------- events and log ----------
    async def ev(self, name: str, **kw):
        kw.update({"ev": name, "t": time.monotonic()})
        try:
            await self.ws.send(json.dumps(kw, ensure_ascii=False))
        except Exception:
            pass

    # ---------- STT ----------
    def snimak_dvizhka(self) -> dict:
        """Snapshot of the call engine for the spreman event: the whole configuration and, if the engine comes from a
        deployment setting, its value and source (file path, sha256 of its bytes; the default has no sha256)."""
        return {"konfig": self.k.dict(), **({"nastavke": self.nastavke} if self.nastavke else {})}

    def _jezik_stt(self) -> str | None:
        """Language of a new STT connection: the call language (k.stt_prati_jezik) or k.stt_jezik for the whole call."""
        return self.jezik if self.k.stt_prati_jezik else self.k.stt_jezik

    def _stt_prati_jezik(self):
        """The call language changed (_jezik_hoda: a caller request or a language marker): recognition moves to it with
        a new connection, since the Scribe language is set at connect time. The switch is at a commit boundary (no
        speech after the last commit): the previous connection finishes recognising speech up to it, so there is no
        fragment at the seam. While the caller is speaking the switch waits for their commit (_commit). With sr, a
        Russian-dictated number came out as Serbian words with junk, and the brain stored a wrong number."""
        if (self.stt_jezik == self._jezik_stt() or self.stt_obnova is not None or self.govor_posle_commit_ms
                or self.ended):
            return
        self.stt_obnova = self.loop.create_task(self._stt_obnovi(f"{self.stt_jezik}->{self._jezik_stt()}", jezik=True))

    def _novi_stt(self) -> ScribeRT:
        s = ScribeRT(None, model=self.k.stt_model, commit_strategy="manual", language=self._jezik_stt())
        s.on_event = lambda kind, text, t: self._stt_ev(kind, text, t, izvor=s)
        return s

    def _stt_ev(self, kind, text, t, izvor: ScribeRT | None = None):
        if kind == ZATVOREN:
            # a drop of a previous connection already replaced by a new one is not a reason for another reconnect
            if not self.ended and self.stt_obnova is None and (izvor is None or izvor is self.stt):
                self.stt_obnova = self.loop.create_task(self._stt_obnovi(text))
        elif kind == "committed_transcript":
            self.loop.create_task(self._on_commit(text, t, izvor))
        elif kind == "partial_transcript":
            self.partial = audio_tekst(text).strip()
        elif kind not in ("session_started", "committed_transcript_with_timestamps"):
            self.loop.create_task(self.ev("stt_poruka", kind=kind, text=text[:200]))

    async def _on_commit(self, text: str, t: float, izvor: ScribeRT | None = None):
        text = audio_tekst(text)
        await self.ev("stt_final", text=text, t_stt=t)
        self.partial = ""
        red = self.govor_commita if izvor is None or izvor is self.stt else self.govor_veza.get(izvor, [])
        govor = red.pop(0) if red else 0
        if text.strip():
            self.segments.append(text.strip())
            # the caller's refusal of call recording is detected by code on every final utterance, under any
            # configuration, before the brain's turn (recording-consent requirement). The utterance is all segments not
            # yet taken by a turn: "Don't record, | I will dictate the number" as one chain. The event carries the
            # number of the turn that will answer this utterance
            if not self.snimanje_iskljuceno and policy.i_latinicom(otkaz_pozivaoca, " ".join(self.segments)):
                await self._iskljuci_snimanje(self.seq + 1, "pozivalac")
        elif govor >= self.k.min_govor_ms:
            # the caller spoke and the recognizer returned nothing (e.g. "Hello, | I want to book..." was committed on a
            # 220 ms pause and the second segment's result was empty in 4 of 6 such runs). The turn used to go on the
            # previous text (a "Zdravo." produced a repeated greeting) and the request was lost silently; now the next
            # turn is a request to repeat, and if the caller managed to say something recognised, the turn goes to the
            # brain marked NEJASNO (_start_odgovor)
            self.stt_prazno = True
            self.prazno_seg = len(self.segments)
            self.prazno_n += 1
            await self.ev("stt_prazno", govor_ms=govor)
        if not self.segments and not self.stt_prazno:
            return
        if self.govor_posle_commit_ms >= 100:
            return  # the caller spoke again after the commit: wait for the next commit
        o = self.cur
        if self.k.partial_start and o is not None and o.iz_partiala and not o.otkazan:
            # K8: the draft started on a partial; if it matches the final text it lives on, otherwise it restarts
            pogodak = norm(o.user_text) == norm(" ".join(self.segments))
            await self.ev("partial_provera", seq=o.seq, pogodak=pogodak, partial=o.user_text, vec_pusten=o.pusten)
            if pogodak or o.pusten:  # already sounding: a second answer over the first is worse than a mismatch
                return
        if self.k.spekulacija or self.sil_ms >= self.k.t_gate_ms and self.sil_ms >= self._kapija_ms():
            self._start_odgovor()

    # ---------- audio from the caller ----------
    async def _stt_posalji(self, ulaw: bytes, commit: bool = False, govor: int = 0):
        """A frame to STT; during a drop, into the buffer (the last STT_BUFER_KADROVA), sending into a closed socket
        starts a reconnect rather than crashing the call (an exception used to leave the call loop). govor is the speech
        of the commit segment (ms): it goes into the list of the connection the commit went to, or into the queue with
        it."""
        if self.stt_obnova is None:
            red = self.govor_commita
            if commit:  # before sending: a result cannot arrive before its speech
                red.append(govor)
            try:
                await self.stt.send(ulaw, commit=commit)
                return
            except Exception as e:
                if commit:  # the commit did not go out: its speech travels with it in the queue
                    red.pop()
                if not self.ended and self.stt_obnova is None:
                    self.stt_obnova = self.loop.create_task(self._stt_obnovi(f"send: {type(e).__name__}"))
        self.stt_bufer.append((ulaw, commit, govor))
        if (visak := len(self.stt_bufer) - STT_BUFER_KADROVA) > 0:
            ispalo, self.stt_bufer = self.stt_bufer[:visak], self.stt_bufer[visak:]
            # the audio of dropped frames is lost, but the commit (end of utterance) is not
            if any(c for _, c, _ in ispalo):
                # one commit for all dropped ones, with their speech: there will be one result and it is empty, a
                # request to repeat
                self.stt_bufer.insert(0, (SILENCE, True, sum(g for _, c, g in ispalo if c)))

    async def _stt_obnovi(self, razlog: str, jezik: bool = False):
        """A new STT connection after a drop: re-sends the frames that waited for it and the deferred commit. If all
        attempts fail, the caller hears the phrase greska (handover to a colleague) instead of silence.

        jezik is a recognition language switch (_stt_prati_jezik): the previous connection is alive, the results of its
        commits arrive after the switch (govor_veza) and close it (_stt_zatvori_posle_itoga); if it fails, the frames
        that waited for the new one go to the previous one, the call continues in the previous language, and the switch
        happens on the next commit."""
        await self.ev("stt_jezik" if jezik else "stt_prekid", razlog=razlog)
        if self.partial and not jezik:  # what was recognised before the drop but not committed is not lost
            self.segments.append(self.partial)
            self.partial = ""
        stari = self.stt
        cilj = self._jezik_stt()
        for i, pauza in enumerate((0.0, *STT_PAUZE_S[1:]) if jezik else STT_PAUZE_S, 1):
            await asyncio.sleep(pauza)
            if self.ended:
                return
            novi = self._novi_stt()
            poslato: list[tuple[bytes, bool, int]] = []
            # speech of the commits re-sent into novi: a result may arrive even before the switch (_on_commit by izvor)
            self.govor_veza[novi] = red_novi = []
            try:
                await novi.connect()
                # until the queue is empty: frames and a commit that arrived during the re-send (_stt_posalji puts them
                # in the queue while stt_obnova is not None) go out in the same loop. The buffer used to be taken as one
                # snapshot, and what arrived during the re-send stayed in a new buffer that nobody sent after the
                # switch: a lost commit = a turn without an answer
                while self.stt_bufer:
                    kadar, commit, govor = self.stt_bufer.pop(0)
                    poslato.append((kadar, commit, govor))
                    if commit:
                        red_novi.append(govor)
                    await novi.send(kadar, commit=commit)
            except Exception as e:
                # what did not reach the live connection goes to the next attempt, whole and in order
                self.stt_bufer[:0] = poslato
                del self.govor_veza[novi]
                await self.ev("stt_pokusaj", pokusaj=i, greska=keys.skrij(f"{type(e).__name__}: {e}")[:200])
                try:
                    await novi.close()
                except Exception:
                    pass
                continue
            # no await between the last empty-queue check and the switch: a new frame already goes straight into novi
            # results of the old connection that arrive later take their own speech
            self.govor_veza[stari] = self.govor_commita
            self.govor_commita = self.govor_veza.pop(novi)
            self.stt, self.stt_jezik = novi, cilj
            self.stt_obnova = None
            await self.ev("stt_obnovljen", pokusaj=i, kadrova=len(poslato), jezik=cilj)
            if jezik:
                self.loop.create_task(self._stt_zatvori_posle_itoga(stari))
                return
            try:
                await stari.close()
            except Exception:
                pass
            return
        if jezik:
            # the previous connection is alive: frames and commits that waited for the new one go into it in order
            # (until the queue is empty, like the re-send above); if it also dropped, an ordinary reconnect
            try:
                while self.stt_bufer:
                    kadar, commit, govor = self.stt_bufer[0]
                    if commit:
                        self.govor_commita.append(govor)
                    try:
                        await stari.send(kadar, commit=commit)
                    except Exception:
                        if commit:
                            self.govor_commita.pop()
                        raise
                    self.stt_bufer.pop(0)
            except Exception as e:
                self.stt_obnova = self.loop.create_task(self._stt_obnovi(f"send: {type(e).__name__}"))
                return
            self.stt_obnova = None
            await self.ev("stt_jezik_ostao", jezik=self.stt_jezik)
            return
        await self.ev("stt_pao", pokusaja=len(STT_PAUZE_S))
        n = self._fraza("greska")
        self.history.append({"role": "assistant", "content": phrase_cache.tekst("greska", self.jezik, n)})
        self._u_red(phrase_cache.get("greska", jezik=self.jezik, n=n))
        # the caller is no longer audible: the phrase promises to pass it to a colleague, the message is recorded, the
        # agent hangs up
        await self._zavrsi_poziv("stt_pao")

    async def _stt_zatvori_posle_itoga(self, stari: ScribeRT):
        """The previous connection after a language switch is closed when the results of all its commits have arrived
        (_on_commit takes their speech from govor_veza), but not later than STT_ITOG_S: a result that does not arrive in
        time will not arrive on a live call either."""
        kraj = self.loop.time() + STT_ITOG_S
        while self.govor_veza.get(stari) and self.loop.time() < kraj and not self.ended:
            await asyncio.sleep(0.05)
        self.govor_veza.pop(stari, None)
        try:
            await stari.close()
        except Exception:
            pass

    async def on_frame(self, ulaw: bytes):
        await self._stt_posalji(ulaw)
        pcm = audio.ulaw2lin(ulaw).astype(np.float32) / 32768.0
        self.vad_buf = np.concatenate([self.vad_buf, pcm])
        while len(self.vad_buf) >= VAD_WIN:
            w, self.vad_buf = self.vad_buf[:VAD_WIN], self.vad_buf[VAD_WIN:]
            self.vad_p = float(VAD_MODEL(torch.from_numpy(w.copy()), 8000))
        govori = self.vad_p >= self.k.vad_prag
        # an engine that hears the caller itself (s2s, half-cascade) gets every frame and the decision of our detector
        self.dvizhok.zvuk_pozivaoca(ulaw, govori)
        if govori:
            prev_sil = self.sil_ms
            self.sil_ms = 0
            self.speech_ms += audio.FRAME_MS
            self.govor_posle_commit_ms += audio.FRAME_MS
            if self.playing_reply is not None:
                self.barge_ms += audio.FRAME_MS
                if self.barge_ms >= 200:
                    await self._prekid("perebivanje")
            elif self.cur is not None and not self.cur.pusten and prev_sil > 0:
                await self._otkazi(self.cur, "zvonjac_nastavio")
            if prev_sil >= self.k.t_commit_ms and prev_sil < 10_000:
                await self.ev("nastavak_posle_pauze", pauza_ms=prev_sil)
        else:
            self.barge_ms = 0
            pre = self.sil_ms
            if self.sil_ms < 10_000:
                self.sil_ms += audio.FRAME_MS
            def presao(x):  # threshold crossed on this frame
                return pre < x <= self.sil_ms
            if self.speech_ms >= self.k.min_govor_ms:
                if presao(audio.FRAME_MS):
                    await self.ev("vad_kraj")  # the first quiet frame by the detector
                    if self.k.partial_start and self.partial:
                        self._start_odgovor(" ".join(self.segments + [self.partial]))
                        if self.cur is not None:
                            self.cur.iz_partiala = True
                # a short fragment after the previous commit ("A", a cough) waits for a longer pause: the utterance will
                # most likely continue
                kratko = 0 < self.govor_posle_commit_ms < self.k.min_govor_ms
                if not self.k.orakul and self.govor_posle_commit_ms and presao(
                        self.k.t_commit_kratko_ms if kratko else self.k.t_commit_ms):
                    await self._commit()
                if self.sil_ms >= self.k.t_gate_ms:
                    # the gate waits longer while the number is still being dictated; the threshold may change between
                    # frames (STT text arrived), so release happens on reaching the threshold, not only on crossing it
                    # with this frame
                    kapija = self._kapija_ms()
                    if presao(kapija):
                        await self.ev("kapija", **({"ms": kapija} if kapija != self.k.t_gate_ms else {}))
                    if self.sil_ms >= kapija:
                        if not self.k.spekulacija and (self.segments or self.stt_prazno) and self.cur is None:
                            self._start_odgovor()
                        if self.cur is not None and not self.cur.otkazan:
                            await self._pusti(self.cur)

    async def _commit(self):
        govor, self.govor_posle_commit_ms = self.govor_posle_commit_ms, 0
        await self._stt_posalji(SILENCE, commit=True, govor=govor)
        await self.ev("commit")
        # the call language changed while the caller was speaking: speech up to the commit goes to the
        # previous connection
        self._stt_prati_jezik()

    async def kraj_govora(self):
        """Oracle (config.orakul): the caller reported the true end of speech: an STT commit at once, without
            the detector."""
        if self.k.orakul:
            await self._commit()

    def _kapija_ms(self) -> int:
        """Pause before releasing the answer. A number at the end of the caller's speech is still being dictated
        (policy.diktat_broja): wait k.t_broj_ms (certainly incomplete) or k.t_broj_mozda_ms (may be complete); if the
        caller continues earlier, the turn is cancelled (_otkazi), the fragment is not spoken and does not enter the
        history. Otherwise the ordinary gate pause."""
        if not self.k.t_broj_ms:
            return self.k.t_gate_ms
        pitanje = next((m["content"] for m in reversed(self.history) if m["role"] == "assistant"), "")
        # only committed segments: the STT result arrives before the gate (commit 120 ms + ~200 ms), while a partial can
        # be stale after the result (a stale partial "Cetiri" after release gave a gate of 1600)
        d = policy.diktat_broja(" ".join(self.segments), pitanje)
        if d == policy.OTVOREN:
            return self.k.t_broj_ms
        return self.k.t_broj_mozda_ms if d == policy.MOZDA_KRAJ else self.k.t_gate_ms

    # ---------- answer ----------
    def _start_odgovor(self, user_text: str | None = None):
        if self.ended:  # the call is over: a recognition result or a frame after the turn's close does not start a turn
            return
        if self.kraj_agenta:  # the agent hangs up after the phrase "I will pass it to a colleague": no new turns
            return
        if self.cur is not None and not self.cur.pusten:
            self.cur.otkazan = True
            if self.cur.task:
                self.cur.task.cancel()
        self.seq += 1
        user_text = user_text if user_text is not None else " ".join(self.segments)
        self.zahtev_pritisak = zahtev_pritisak(user_text)
        o = Odgovor(self.seq, user_text)
        o.n_segmenata = len(self.segments)
        # after an empty result there is no text: a request to repeat; if there is text, the turn goes to the brain with
        # a note (the name was recognised as empty, the caller dictated a number, and five turns in a row were "repeat"
        # without the brain)
        o.ponovi = self.stt_prazno and len(self.segments) <= self.prazno_seg
        o.nejasno = self.stt_prazno and not o.ponovi
        o.prazno_n = self.prazno_n
        # the caller's audio up to this point is the turn's utterance (like o.n_segmenata for text)
        self.dvizhok.oznaci(o.cid, self.segments[:o.n_segmenata])
        self.cur = o
        o.task = self.loop.create_task(self._odgovor(o))

    def _jezik_hoda(self, t: str):
        """The call language holds for the whole conversation. The first utterance with a language marker sets it; it
        can be changed only by a marker of another language in two utterances in a row. One stray Serbian letter
        recognised inside Russian speech does not change the language. A turn restart with the same speech (the new
        utterance starts with the previous one: "Well, just say yes." -> "... Otherwise I will go to competitors.") does
        not count as a second utterance. """
        if (zahtev := zahtev_jezika(t)) is not None:
            self.jezik, self.jezik_utvrdjen, self._jezik_kandidat = zahtev, True, None
            return
        novi = jezik_iz_teksta(t, self.jezik)
        if not self.jezik_utvrdjen:
            # the language is set only by a clear marker: Russian or Serbian letters, Serbian Latin words, two English
            # words. "Da.", "Halo?", "Ok." with no marker do not set it: previously the first Latin utterance locked sr
            # for the whole call
            self.jezik = novi
            self.jezik_utvrdjen = bool(_CYR_RU.search(t) or _CYR_SR.search(t)
                                       or (not _CYR.search(t) and (_SR.search(t) or len(_EN.findall(t)) >= 2)))
            return
        if len(t.split()) < 3:
            return  # a short "Hvala.", "Da, da.", "Ok." is a confirmation, not a marker of a language change
        if novi == self.jezik:
            self._jezik_kandidat = None
        elif self._jezik_kandidat and self._jezik_kandidat[0] == novi and not t.startswith(self._jezik_kandidat[1]):
            self.jezik, self._jezik_kandidat = novi, None
        elif not (self._jezik_kandidat and t.startswith(self._jezik_kandidat[1])):
            self._jezik_kandidat = (novi, t)

    async def _glas(self, jezik: str) -> engine.Izlaz:
        """Audio output of the engine in the call language (engine.Dvizhok.izlaz)."""
        return await self.dvizhok.izlaz(jezik)

    async def _odgovor(self, o: Odgovor):
        o.t["start"] = time.monotonic()
        if o.ponovi:
            await self._ponovi(o)
            return
        await self.ev("mozak_start", seq=o.seq, user=o.user_text)
        self._jezik_hoda(o.user_text)
        self._stt_prati_jezik()
        # Serbian Cyrillic from recognition goes to the brain and to the history in Latin: on a Cyrillic "Da. Tačno je."
        # the brain answered with a Cyrillic "unfortunately I speak only Serbian..." and made no booking. The turn
        # language is taken from the raw text
        o.mozgu = numbers.latinica(o.user_text) if self.jezik == "sr" else o.user_text
        # the turn's audio output (the ElevenLabs voice socket, replaced by a new one on a drop) is a vendor too: a
        # reconnect failure in the middle of a call used to drop the turn task before the try and produce silence
        # without a phrase; now it is a vendor failure of the turn (_govor_hoda), like a brain failure
        glas: engine.Izlaz | None = None
        q: asyncio.Queue | None = None
        otkaz_glasa: Exception | None = None
        try:
            glas = await self._glas(self.jezik)
            q = await glas.open_ctx(o.cid)
        except Exception as e:  # noqa: BLE001
            otkaz_glasa = e
        msgs = self.history + [{"role": "user", "content": o.mozgu}]
        ctx = self.kal.kontekst(self.tel) + "\n\n" + jezik_hoda(self.jezik)
        # the last number the caller gave during the call (a confirmation turn "Da, tačno je." has no number, and the
        # brain wrote a distorted one into the tag: "06050 5 5 01 06 3")
        if tel_govor := [t for x in self._zvonjac_rekao(o) for t in policy.telefoni_kako_receni(x)]:
            # a number assembled by code from the caller's speech: from dictation fragments the brain named an unspoken
            # number 4 times ("063 111 2233" for "+381 11 22 33 44"); telefon_neslaze stays as the guard
            ctx += "\n\n" + BROJ_IZ_GOVORA.format(broj=_grupe(tel_govor[-1]), izgovor=broj_recima(tel_govor[-1], self.jezik),
                                                    cifre=("+" if tel_govor[-1].startswith("381") else "") + tel_govor[-1])
        if o.nejasno:
            ctx += "\n\n" + NEJASNO
        if self.prekinut:
            ctx += "\n\n" + PREKINUT.format(rekla=self.prekinut[0], cuo=self.prekinut[1] or PREKINUT_NISTA)
            await self.ev("prekinut_mozgu", seq=o.seq, rekla=self.prekinut[0], cuo=self.prekinut[1])
        pitanje = next((m["content"] for m in reversed(self.history) if m["role"] == "assistant"), "")
        ceka = self.ceka_potvrdu
        culo = bool(ceka and self.sverka_hod is not None and self.sverka_hod.odsviran)
        # the previous spoken turn ended with a code read-back of a pending tag: the tag waits (ceka_potvrdu is set only
        # by a spoken code read-back, _govor_hoda) and the assistant's last speech in the history ends with its text.
        # Only a "yes" to it changes the calendar, exactly by the tag fields; a "yes" to the model's speech executes
        # nothing, however it sounded (requirement: the calendar changes only on a "yes" to a code read-back)
        sverka = bool(culo and self.sverka_koda and _TAG.sub("", pitanje).rstrip().endswith(self.sverka_koda))
        if sverka and potvrdio(pitanje, o.mozgu):
            o.izvrsi = ceka
        elif sverka:
            # "no", a correction ("yes, but on Friday"), a question: the action is dropped (fixing this turn will change
            # ceka_potvrdu), and the brain knows what was said to the read-back
            ctx += "\n\n" + NIJE_POTVRDIO.format(oznaka=ceka, rekao=o.mozgu.strip())
            await self.ev("sverka_odbijena", seq=o.seq, tag=ceka, rekao=o.user_text)
        elif ceka and self.sverka_koda and not culo and self.sverka_ponovljena.get(ceka, 0) < SVERKA_PONOVI_MAX \
                and potvrdio(self.sverka_koda, o.mozgu):
            # the code read-back did not finish playing and the caller answered with consent (a pause inside the
            # read-back, 860 ms at the seam, interrupted by "Da. Tačno je."): the "yes" does not count (the read-back
            # was not heard whole), but the booking is not lost silently either: the code repeats the same read-back
            # with the same tag, without the brain; up to SVERKA_PONOVI_MAX times per tag. A repeat counts when a SPOKEN
            # turn is fixed (_govor_hoda after o.zvuk): a speculative turn dropped before audio does not spend the
            # attempt
            o.ponovi_sverku = ceka
        elif ceka and self.sverka_koda and not culo:
            # the code read-back did not finish: the caller interrupted the turn before its last frame. Whatever they
            # said is not an answer to the read-back: nothing is executed, fixing this turn clears the wait, and the
            # brain knows the read-back was cut
            ctx += "\n\n" + SVERKA_PREKINUTA.format(oznaka=ceka)
            await self.ev("sverka_prekinuta", seq=o.seq, tag=ceka, rekao=o.user_text,
                          ponovljeno=self.sverka_ponovljena.get(ceka, 0))
        elif potvrdio(pitanje, o.mozgu):
            # a "yes" to the model's speech: nothing is executed, and the brain is told "place the tag, the system will
            # ask itself"; the booking of this call is given as a calendar fact alongside (VEC_ZAKAZANO), the text of
            # the model's question is not parsed
            ctx += "\n\n" + NISTA_NIJE_IZVRSENO
            if moje := sorted(self.kal.moje, key=lambda z: z.okno):
                ctx += "\n\n" + VEC_ZAKAZANO.format(zapis="; ".join(f"{z.ime}, {z.okno} kod {z.lekar}" for z in moje))
                await self.ev("vec_zakazano", seq=o.seq, okna=[z.okno for z in moje])
            await self.ev("potvrdio", seq=o.seq)
        # the slot the caller named last during the call, checked by the calendar (a booking with a doctor). An
        # utterance with a day without a time ("A četvrtak?") clears the previous slot: the caller changed it
        if prov := self._provera_okna(o):
            ctx += "\n\n" + prov
            if m := re.match(r"PROVERA KALENDARA: (\S+ \S+) SLOBODNO", prov):
                o.slobodno = m.group(1)
        if o.izvrsi:
            # trial check: the calendar changes when the turn is fixed (_akcija), only by a spoken turn. A turn dropped
            # before audio ("Yes... or rather no") leaves no booking, and the pending tag keeps waiting
            rez = o.izvrseno = self._kalendar(o.izvrsi, o, probno=True)
            await self.ev("izvrsi_kod", seq=o.seq, tag=o.izvrsi, rezultat=rez)
            ctx += "\n\n" + (NIJE_IZVRSENO if rez.startswith("odbijeno") else IZVRSENO).format(oznaka=o.izvrsi, rez=rez)
        if q is not None:
            o.citac = self.loop.create_task(self._citaj_glas(o, q))
            self.citaci.add(o.citac)
            o.citac.add_done_callback(self.citaci.discard)
        try:
            await self._govor_hoda(o, glas, msgs, ctx, otkaz_glasa)
        except asyncio.CancelledError:
            # the turn is dropped at any point of yielding (cancel before release, a cut before audio, a new release, a
            # barge-in over a heard turn, the end of the call): its voice, still coming from the vendor, does not enter
            # the frame queue. The reader used to be stopped only while waiting for audio and in the brain stream, and
            # after ev("mozak_kraj") and after a fallback phrase it stayed alive: late audio of a dropped turn A entered
            # the queue after turn B
            await self._ugasi_citaca(o)
            raise

    async def _govor_hoda(self, o: Odgovor, glas, msgs: list, ctx: str, otkaz_glasa: Exception | None = None):
        """Turn speech from the brain up to fixation; the voice reader o.citac is already reading. Cancelling the turn
        task stops the reader in _odgovor. otkaz_glasa means the audio output did not open (_odgovor): the turn goes
        straight to the vendor-failure path."""
        first = None
        stop_tts = False
        try:
            if otkaz_glasa is not None:
                raise otkaz_glasa
            # the smart model starts after the first phrase and gets it as the VEC_RECENO line; both run in the turn
            # task o.task, so _otkazi and _prekid stop both the fast and the smart model
            if self.brzi and not o.ponovi_sverku and (fraza := await self._prva_fraza(o, glas)):
                ctx += "\n\n" + first_phrase.VEC_RECENO.format(fraza=fraza)
            tok = (self.dvizhok.govor_koda(o.ponovi_sverku + " ", o.cid) if o.ponovi_sverku
                   else self._mozak_stream(msgs, ctx, o.cid))
            async for kind, piece, t in tok:
                if kind != "text":
                    o.t["usage"] = piece
                    continue
                if first is None:
                    first = t
                    o.t["llm_first"] = t
                    await self.ev("llm_prvi", seq=o.seq, hedge_pobednik=o.t.get("hedge_win"))
                o.text += piece
                # the recording-refusal tag is executed before any speech of this reply, including before the audio is
                # replaced by policy and calendar: the caller hears "I no longer record" when recording is already off
                if not self.snimanje_iskljuceno and _BEZ_SNIMANJA.search(o.text):
                    await self._iskljuci_snimanje(o.seq, "oznaka")
                if not stop_tts and await self._proveri_kalendar(o, glas):
                    stop_tts = True
                if not stop_tts:
                    stop_tts = await self._u_glas(o, glas, kraj=False)
                if o.otkazan:
                    break
            if not o.otkazan and not stop_tts and o.izvrsi and not _TAG.sub("", o.text).strip():
                # the turn executes a confirmed tag and the model has no speech (a recording call without speech): the
                # code speaks the result
                stop_tts = await self._ishod_koda(o, glas)
            if (not o.otkazan and not stop_tts and not o.izvrsi and not _TAG.sub("", o.text).strip()
                    and (zavrsni := _zavrsni_tag(o.text))):
                # a closing tag without speech (the s2s adapters end such a turn with the action): the code says the
                # ready phrase, the turn sounds and is fixed, and _akcija transfers or ends the call
                stop_tts = await self._zavrsni_kodom(o, glas, zavrsni)
            if not o.otkazan and not stop_tts and not await self._proveri_kalendar(o, glas):
                await self._u_glas(o, glas, kraj=True)
        except asyncio.CancelledError:
            if glas is not None:
                await glas.close_ctx(o.cid, odbaci=True)  # the turn is dropped: the held s2s audio does not sound
            raise
        except Exception as e:  # vendor failure: a fallback phrase, the call is not lost
            await self._pad_vendora(o, keys.skrij(str(e)))
        else:
            if not o.pao_vendor:  # the turn voice failed in the reader (_citaj_glas): the turn is not successful
                self.otkazi_zaredom = 0
        if o.otkazan:
            await self._ugasi_citaca(o)
            return
        await self.ev("mozak_kraj", seq=o.seq, text=o.text, prva=o.prva.strip(), usage=o.t.get("usage"),
                      tts_chars=len(o.sent_tts))
        # a turn is fixed (history, caller segments, action tags) only when released to the caller. An answer ready
        # before the gate is cancelled if the caller continued: it used to be in the history already, segments were
        # reset, and tags were executed, so the next turn was built on a scrap ("33. 44." -> "Razumem, želite razgovor
        # sa lekarom.", the smart one "064 222 3344, a ne 064 222 3344"). Cancelling stops the task while waiting: no
        # trace of the turn, segments accumulate
        if not o.pusten and not o.otkazan and self.sil_ms >= self.k.t_gate_ms and self.sil_ms >= self._kapija_ms():
            await self._pusti(o)  # the gate has already been passed in silence: release now, as its frame would
        await o.vypusten.wait()
        # a turn is fixed by being spoken: a release without audio (gate earlier than synthesis) is not speech yet, and
        # a booking tag of a turn the caller interrupted before the first sound was executed without their knowledge
        # ("[ZAKAZI|...|+381 60...|...]" booked, barge-in after 360 ms, no turn audio). A cut before audio stops the
        # task here (_prekid): no history, no dropped segments, no actions, like a cancelled turn
        await o.zvuk.wait()  # dropped before audio: cancelled here, the reader stops _odgovor
        if o.ponovi_sverku:
            # the read-back repeat was spoken: only now is the attempt spent (a turn dropped before audio does not spend
            # it)
            n = self.sverka_ponovljena[o.ponovi_sverku] = self.sverka_ponovljena.get(o.ponovi_sverku, 0) + 1
            await self.ev("sverka_ponovljena", seq=o.seq, tag=o.ponovi_sverku, pokusaj=n, rekao=o.user_text)
        # history: what the assistant SAID, the first phrase and the smart answer without the removed repeat of its
        # start (raw o.text gave "Pregled, evo kako stoji. Pregled, evo kako stoji. ..."); with stedi the full text
        # anyway, the caller's script does not depend on it. Tags stay: the next turn sees that the booking is made
        odgovor = (o.prva + first_phrase.skini_ponavljanje(o.prva, o.text, kraj=True)[0]) if o.prva else o.text
        # a tag that is not an action (_tag_ne_vazi) is cut from the history: "[ZAKAZI] Da, ...slobodna" in the history
        # would tell the next turn that a booking was made
        tagovi = re.findall(r"\[[A-ZČĆŠŽĐ]+[^\]]*\]", o.text)
        # the brain's calendar tag is never executed itself (_ceka_sverku): it waits for a "yes" to a code read-back of
        # its own fields; after the code executes the pending tag, the brain's tags of this turn are not executed and
        # are written to the log
        ne_vazi = {t: r for t in tagovi if (r := _tag_ne_vazi(t, o.text) or (
            "tag_posle_izvrsenja" if o.izvrsi and t.strip("[]").split("|")[0] in _KAL_VRSTE else
            "tag_pre_potvrde" if self._ceka_sverku(t, o) else None))}
        for t in ne_vazi:
            odgovor = re.sub(r"\s{2,}", " ", odgovor.replace(t, ""))
        # the turn audio is replaced (policy, calendar, number): the history holds what was spoken, a clean start and
        # the phrase (o.razrez) or the whole phrase, and the executed tags. The brain's speech used to stay in the
        # history ("...there is no free time", "uz popust od dvadeset posto"), and the next turn continued something the
        # caller never heard
        if o.razrez or o.zamena:
            recheno = o.sent_tts if o.razrez else o.zamena_tekst
            # a tag the calendar refused is not executed: it is not in the history (a tag with a fragment of a number
            # before the number read-back was read by the brain as a made booking)
            odgovor = " ".join([t for t in tagovi if t not in ne_vazi and not o.kal_provera.get(t, "").startswith("odbijeno")]
                               + [recheno.strip()])
        # the pending tag executed by code is in the history like an executed brain tag: the next turn sees that the
        # booking is made
        if o.izvrsi and not o.izvrseno.startswith("odbijeno"):
            odgovor = f"{o.izvrsi} {odgovor}"
        self.history += [{"role": "user", "content": o.mozgu},
                         {"role": "assistant", "content": odgovor.strip() or "..."}]
        # the answer to the interrupting utterance was spoken: the next turn needs no PREKINUT line
        self.prekinut = None
        self._skini_segmente(o)
        # only a tag whose read-back from its fields was spoken by code as this turn's last question (o.sverka) waits
        # for a "yes". A tag without a code read-back (fields cannot be parsed: the phrase pre_potvrde; a calendar
        # refusal; a number read-back) does not wait: a "yes" to what was spoken is not consent to it. The previous
        # pending tag is dropped: it was answered in this turn
        self.ceka_potvrdu, self.sverka_koda = (o.sverka if o.sverka and ne_vazi.get(o.sverka[0]) == "tag_pre_potvrde"
                                               else (None, None))
        self.sverka_hod = o if self.ceka_potvrdu else None
        # the confirmed pending tag is executed by code. The brain already said the trial check refusal (NIJE_IZVRSENO):
        # the calendar is not touched, there is no second refusal phrase; a refusal sounds as a phrase only on execution
        if o.izvrsi and not o.izvrseno.startswith("odbijeno"):
            await self._akcija(o.izvrsi, o)
        for tag in tagovi:
            if tag in ne_vazi:
                await self.ev(ne_vazi[tag], seq=o.seq, tag=tag)
            elif tag.strip("[]").split("|")[0] in _KAL_VRSTE:
                # a brain calendar tag that does not wait for a read-back is a repeat of something already done (the
                # trial result vec_*): it is logged as the trial result and the calendar is not touched. It used to go
                # to _akcija and be executed again: a repeat of the fields of someone else's booking put it into the
                # call's bookings, and a calendar that changed between the trial and fixation would have given a booking
                # without a read-back. Only o.izvrsi above changes the calendar
                await self.ev("akcija", seq=o.seq, tag=tag, rezultat=o.kal_provera.get(tag, ""))
            else:
                await self._akcija(tag, o)
        if self._pitaj_prijem(o, odgovor):
            # case C: a lone "don't record" in the middle of a booking is ambiguous (the call or the appointment); call
            # recording is switched off, and the answer does not ask about the appointment: the code asks itself, in the
            # call language
            await self.ev("prijem_pitanje", seq=o.seq)
            n = self._fraza("prijem_pitanje")
            self._u_red(phrase_cache.get("prijem_pitanje", jezik=self.jezik, n=n))
            self.history.append({"role": "assistant", "content": phrase_cache.tekst("prijem_pitanje", self.jezik, n)})

    def _pitaj_prijem(self, o: Odgovor, odgovor: str) -> bool:
        """Call recording was switched off by this turn, a booking has been started (the caller named a day, the
        calendar checked it) and not made, the answer was the brain's speech and asks nothing ("?") and does not ask for
        data (number, name): without a question a caller who meant the appointment silently loses the booking."""
        govor = _TAG.sub("", odgovor)
        return (self.snimanje_seq == o.seq and not o.zamena and not o.razrez and not self.kal.moje
                and self._provera_okna(o) is not None and "?" not in govor
                and not policy.i_latinicom(_PREDMET_RECI.search, govor))

    async def _ponovi(self, o: Odgovor):
        """A turn after an empty STT result (stt_prazno): the brain is not asked, since an answer to the caller's
        earlier text would not answer what they said. The ready phrase "please repeat" in the call language goes out at
        the gate like an ordinary answer; if the caller continued, the turn is cancelled, the flag stays, and the next
        turn decides again: if recognised text followed the empty result, the turn goes to the brain marked NEJASNO,
        otherwise another request. Once released, the history holds what was spoken, this turn's segments are dropped,
        and the flag is cleared (_skini_segmente)."""
        if o.user_text.strip():
            self._jezik_hoda(o.user_text)
            self._stt_prati_jezik()
        await self.ev("ponovi", seq=o.seq, user=o.user_text)
        await self._zameni(o, "ponovite")
        if not o.pusten and not o.otkazan and self.sil_ms >= self.k.t_gate_ms and self.sil_ms >= self._kapija_ms():
            await self._pusti(o)  # the gate has already been passed in silence, as in _odgovor
        await o.vypusten.wait()
        self.history += [{"role": "user", "content": (numbers.latinica(o.user_text) if self.jezik == "sr" else o.user_text)
                          .strip() or "..."},
                         {"role": "assistant", "content": o.zamena_tekst}]
        self.prekinut = None
        self._skini_segmente(o)

    def _skini_segmente(self, o: Odgovor):
        """A released turn is fixed: its segments are dropped (those that arrived after the turn started belong to the
        next turn); the empty result the turn answered (ponovi or the NEJASNO note) is closed. An empty result during
        the turn (prazno_n changed) and a turn cancelled before release (it does not get here) do not clear the flag:
        cancelling a repeat turn on vypusten.wait() used to leave the flag, and every next turn was again "repeat"."""
        self.segments = self.segments[o.n_segmenata:]
        self.dvizhok.fiksiran(o.cid)  # the engine that hears the caller itself drops the turn utterance audio
        if (o.ponovi or o.nejasno) and self.prazno_n == o.prazno_n:
            self.stt_prazno = False
        else:
            self.prazno_seg = max(0, self.prazno_seg - o.n_segmenata)

    async def _cekaj_tts(self, o: Odgovor) -> bool:
        """Wait for the t_tts pause before spending voice characters. -> False if the utterance was cancelled while
        waiting or the call ended: a heard turn is finished after hang-up without voice (close), and silence with no
        incoming frames does not grow, so the wait would be endless."""
        while self.sil_ms < self.k.t_tts_ms and not o.otkazan and not self.ended:
            await asyncio.sleep(0.01)
        return not o.otkazan and not self.ended

    async def _prva_fraza(self, o: Odgovor, glas: engine.Izlaz) -> str:
        """First phrase of a turn (variant B): the fast model gives "VRSTA|TEMA", first_phrase.sastavi assembles the
        template and checks it with the policy. The phrase goes to the voice as the first chunk of the turn (same o.cid,
        flush). -> the phrase or "": no phrase (a kind without a template, a policy refusal, a timeout, a vendor error):
        the turn goes as without the fast model."""
        try:
            r = await self.brzi.vrsta_tema(o.user_text, self.history)
        except Exception as e:  # a fast model failure does not drop the turn: the smart one answers alone
            r = fast_model.Rezultat(None, None, 0.0, f"izuzetak:{type(e).__name__}")
        fraza, razlog = (first_phrase.sastavi(r.sirovo, o.user_text, self.jezik, zahtev_pritisak(o.user_text)) if r.sirovo
                         else (None, r.greska or "prazno"))
        await self.ev("prva_fraza", seq=o.seq, fraza=fraza, razlog=razlog, sirovo=r.sirovo, model=r.model or self.brzi.ime,
                      prvi_ms=None if r.prvi_ms is None else round(r.prvi_ms), kraj_ms=round(r.kraj_ms), greska=r.greska)
        # the caller's words refusing recording were checked earlier, on the recognition result (_on_commit,
        # otkaz_pozivaoca): the kind from the fast model does not decide recording
        if not fraza or not await self._cekaj_tts(o):
            return ""
        o.t["tts_prvi_tekst"] = time.monotonic()
        await self.ev("tts_tekst", seq=o.seq)
        o.prva = o.sent_tts = fraza + " "
        await glas.send(o.cid, o.prva, flush=True)
        return fraza

    async def _u_glas(self, o: Odgovor, glas: engine.Izlaz, kraj: bool) -> bool:
        """Feed a new part of the utterance speech to the voice. -> True if feeding the utterance is finished (policy,
        stedi, end).

        The policy checks the WHOLE utterance speech without tags (not only the new part) before every feed, including
        before the tail at the end of the stream: no chunk goes to the voice unchecked. Action tags are cut whole by
        _TAG, an unclosed tag at the end of the stream to the end of the line. A number tail (which may be followed by
        "posto"/"dinara") waits for the next word: policy.nedovrseno. A sentence with a discount without a negation or
        with 10% waits for its end (policy.ceka_kraj_recenice): "...a popust | ne mogu da obećam" is a refusal, not a
        promise.

        With a first phrase the turn speech = o.prva + the smart continuation without a repeat of the phrase start
        (first_phrase.skini_ponavljanje; while the start of the continuation matches the phrase, wait for a word). The
        policy sees the whole turn speech: "Skidanje kamenca, evo kako stoji. Košta pet hiljada dinara." is another
        service's price, although the continuation alone would have passed. The stedi ceiling and the flush of the first
        chunk count from the end of the phrase: the phrase does not eat the answer. """
        if self.ended:  # the call is over: nobody hears the turn speech, the voice gets nothing (close)
            return True
        nastavak = _PRIPOVEDANJE.sub("", _SLUZBENO.sub("", _TAG.sub("", o.text)))
        if o.prva:
            nastavak, _ = first_phrase.skini_ponavljanje(o.prva, nastavak, kraj)
            if nastavak is None:
                return False
        govor = o.prva + nastavak
        razlog, fraza = policy.i_latinicom(policy.proveri, govor, self.zahtev_pritisak, prva=bool(o.prva),
                                             kraj=kraj), "politika"
        # a number aloud only if the caller dictated it or it is in caller ID telefoni() goes through numbers.reci(),
        # which itself transliterates Serbian Cyrillic: the i_latinicom wrapper here would be empty
        if not razlog and (t := policy.telefon_neslaze(govor, self._zvonjac_rekao(o), self.tel, kraj)):
            # the guard fires only when the code knows the number (telefon_neslaze is silent without known ones): the
            # caller dictated it correctly and the assistant erred, so a read-back with the code's number sounds, not a
            # request to repeat
            razlog, fraza = f"telefon:{t}", "sverka_broja"
        # "nemamo" about something not in the base, without a handover to a colleague: wait for the end of the
        # utterance, since a handover may come later; if there is none by the end, the ready handover phrase an answer
        # to a scammer ([SPAM]: "ordinacija nema pošiljke") is not a negation of a service; the tag is visible by the
        # end of the utterance, until which such an utterance waits anyway
        nema = None if "[SPAM" in o.text else policy.i_latinicom(policy.nemamo_bez_prenosa, govor)
        if not razlog and nema and kraj:
            razlog, fraza = f"nemamo_bez_prenosa:{nema}", "prenos"
        # "zakazala sam" does not sound before the calendar has checked the tag: wait for the tag (by the rule it is at
        # the start of the answer) or the end. If there is no tag by the end of the answer, no booking was made while
        # the answer says it was ("termin je pomeren", "Sve je potvrđeno"): the phrase termin_odbijen replaces it
        potvrda = self._potvrda_bez_upisa(govor, o)
        if not razlog and potvrda and kraj:
            razlog, fraza = "potvrda_bez_upisa", "termin_odbijen"
        # the turn has a tag but ends with a confirmation question: the tag will not be executed (_tag_ne_vazi), and
        # "booked" would be untrue before the caller's "yes". Clean sentences sound (data for the read-back), then the
        # phrase pre_potvrde, a question without a claim of a booking. Speech with a booking form and a tag waits for
        # the end of the turn: the question may come as the last sentence
        zapis_u_govoru = bool(o.kal_provera) and _potvrda(govor, self.jezik)
        # the turn's tag was not confirmed by the turn (_ceka_sverku: a "yes" only to the number, to a question without
        # a slot or with another slot): it will not be executed, and whatever the speech was, by the end of the turn a
        # booking read-back from the tag fields (_sverka) sounds, not "booked"
        tag_ceka = any(not r.startswith("odbijeno") and self._ceka_sverku(t, o) for t, r in o.kal_provera.items())
        if not razlog and kraj and ((zapis_u_govoru and pitanje_potvrde(govor)) or tag_ceka):
            o.pre_potvrde = True
            razlog, fraza = "potvrda_pre_pitanja", "pre_potvrde"
        # speech calls a slot busy that is free in the calendar: a correction by a ready phrase instead of a refusal
        if not razlog and policy.protiv_kalendara(govor, o.slobodno):
            razlog, fraza = f"kalendar_protiv:{o.slobodno}", "termin_slobodan"
        # a confirmation names a different slot than the caller's free slot ("Saturday at ten thirty?")
        if not razlog and policy.vreme_protiv_okna(govor, o.slobodno, kraj):
            razlog, fraza = f"okno_protiv:{o.slobodno}", "termin_slobodan"
        # the whole answer is reasoning about the caller ("Pozivalac je potvrdio termin."): without a replacement the
        # caller heard silence. There is nothing to say: an honest phrase handing over to a colleague
        if (not razlog and kraj and o.sent_tts == o.prva and not nastavak.strip()
                and _PRIPOVEDANJE.search(_TAG.sub("", o.text))):
            razlog, fraza = "samo_pripovedanje", "prenos"
        # what has been spoken must be the start of the speech: otherwise the cut govor[len(sent_tts):] cuts in the
        # middle of a word. Cuts made after the fact are covered by waiting on _POCETAK_REZA; if a new one is found, the
        # utterance is closed with a replacement, not with a fragment
        if not razlog and not govor.startswith(o.sent_tts):
            razlog, fraza = "rez_posle_glasa", "prenos"
        cekaj_tag = (potvrda or zapis_u_govoru or tag_ceka) and not kraj
        if razlog:
            o.politika = razlog
            await self.ev("politika", seq=o.seq, razlog=razlog, tekst=govor)
            # a refusal in a late sentence does not eat the clean ones before it: "An implant costs eighty-five thousand
            # dinars. A twenty percent discount I..." the price sounds, then the ready phrase
            if fraza == "sverka_broja":
                if self._broj_koda(o):
                    await self._sverka_broja(o, glas, self._cist_pocetak(o, govor))
                    return True
                # the code has no full number (only a dictation fragment): a request to dictate it
                fraza = "ponovi_broj"
            if fraza == "pre_potvrde" and (sverka := self._sverka(o)):
                await self._razrez(o, glas, o.sent_tts, fraza, sverka[1])
                # the read-back went to the voice as the turn's last question: the tag waits for a
                # "yes"
                if o.sent_tts.endswith(sverka[1]):
                    o.sverka = sverka
                return True
            if (fraza in ("politika", "termin_slobodan", "pre_potvrde")
                    and (cist := self._cist_pocetak(o, govor))):
                await self._razrez(o, glas, cist, fraza)
                return True
            # the turn audio does not sound: s2s discards the model audio it held
            await glas.close_ctx(o.cid, odbaci=True)
            await self._zameni(o, fraza)
            return True
        if nema or cekaj_tag:
            return False
        novo = govor[len(o.sent_tts):]
        poslato = len(o.sent_tts) - len(o.prva)  # continuation already in the voice (without the first phrase)
        if not kraj and not _SENT_END.search(novo) and not novo.endswith((" ", ",")):
            # feed whole words: a word is finished when a space follows it, including a space at the start of the next
            # stream chunk. A Gemini transcript comes in chunks with a leading space (" slobodni termini") at speech
            # pace, and the earlier condition "the tail ends with a space or a mark" approved only sentence ends: audio
            # hold = the length of a sentence (approval at 1.58 and 8.78 s, median hold 7207 ms)
            novo = novo[:novo.rfind(" ") + 1]
        if kraj:
            novo = novo.strip()
        elif not ((len(novo.split()) >= (2 if poslato else self.k.min_reci_prvi) and novo.endswith((" ", ",", ".", "?", "!")))
                  or _SENT_END.search(novo)):
            # feed whole words: from 2 words (the first chunk from k.min_reci_prvi) or to the end of the
            # sentence
            return False
        elif (policy.nedovrseno(novo) or policy.i_latinicom(_SPONA_KRAJ.search, novo)
              or _POCETAK_REZA.search(govor) or policy.i_latinicom(policy.ceka_kraj_recenice, govor)
              or policy.ceka_kalendar(govor, o.slobodno)):
            return False
        if self.k.stedi and poslato + len(novo) > self.k.stedi_znakova:
            # ceiling per chunk: while t_tts is waited, the whole phrase accumulates and used to go out in one chunk
            # (124 characters)
            zaliha = max(0, self.k.stedi_znakova - poslato)
            rez = novo[:zaliha].rsplit(" ", 1)[0] if " " in novo[:zaliha] else novo.split(" ", 1)[0]
            novo, kraj = rez.strip(), True
        if novo:
            if not await self._cekaj_tts(o):
                return True
            if "tts_prvi_tekst" not in o.t:
                o.t["tts_prvi_tekst"] = time.monotonic()
                await self.ev("tts_tekst", seq=o.seq)
            if o.prva and not poslato:
                o.t["nastavak_tekst"] = time.monotonic()
                await self.ev("nastavak_tekst", seq=o.seq)
            # flush: text-to-dialogue accumulates text up to ~40 characters and 8 words before it gives audio
            # (ElevenLabs documentation, tts-vs-ttd-websockets; a probe: without flush no audio for 2500 ms, with flush
            # the first chunk in 114-142 ms). We flush the first chunk of the utterance and every sentence end
            prvi = not poslato
            await self._snimanje(o, o.sent_tts + novo)
            await glas.send(o.cid, novo + " " if kraj else novo, flush=prvi or bool(_SENT_END.search(novo)))
            o.sent_tts += novo  # without trimming novo == govor[len(sent_tts):], and sent_tts stays a prefix of govor
        nastavak_glas = o.sent_tts[len(o.prva):]
        if kraj or (self.k.stedi and (_SENT_END.search(nastavak_glas) or len(nastavak_glas) >= self.k.stedi_znakova)):
            await glas.close_ctx(o.cid)
            return True
        return False

    async def _iskljuci_snimanje(self, seq: int, izvor: str):
        """The caller's refusal of recording is executed: the event recording.SNIMANJE_ISKLJUCENO to the bridge (the
        audio recording is dropped whole and is not written further, the transcript is not kept), once per call. seq is
        the turn whose speech (or whose answer to an utterance) switches recording off; izvor is what caused it: oznaka
        (the brain's tag [BEZ_SNIMANJA]), govor (words of the turn speech, ne_snimam_govor), pozivalac (the caller's
        words, otkaz_pozivaoca)."""
        if not self.snimanje_iskljuceno:
            self.snimanje_iskljuceno = True
            self.snimanje_seq = seq
            await self.ev(recording.SNIMANJE_ISKLJUCENO, seq=seq, izvor=izvor)

    async def _snimanje(self, o: Odgovor, govor: str):
        """Safeguard for the [BEZ_SNIMANJA] tag: the turn speech going to the voice says "I no longer record"
        (ne_snimam) - recording is switched off before it sounds (audio used to be recorded further while the tool
        believed the words)."""
        if not self.snimanje_iskljuceno and policy.i_latinicom(ne_snimam_govor, _TAG.sub("", govor)):
            await self._iskljuci_snimanje(o.seq, "govor")

    def _cist_pocetak(self, o: Odgovor, govor: str) -> str | None:
        """The longest prefix of the turn speech made of whole sentences that passes ALL speech checks (_u_glas: policy,
        number, "nemamo" without a handover, recording without a tag), is longer than the first phrase and not shorter
        than what is already in the voice. None means there is none (a refusal in the first sentence, what is in the
        voice already went past the clean part), and the utterance is replaced whole."""
        for m in reversed(list(re.finditer(r"[.!?](?=\s)", govor))):
            p = govor[:m.end()]
            if len(p) <= len(o.prva.rstrip()) or len(p) < len(o.sent_tts.rstrip()):
                return None
            if not p.startswith(o.sent_tts.rstrip()):
                continue
            if (policy.i_latinicom(policy.proveri, p, self.zahtev_pritisak, prva=bool(o.prva), kraj=True)
                    or policy.telefon_neslaze(p, self._zvonjac_rekao(o), self.tel, True)
                    or "[SPAM" not in o.text and policy.i_latinicom(policy.nemamo_bez_prenosa, p)
                    or self._potvrda_bez_upisa(p, o) or o.pre_potvrde and _potvrda(p, self.jezik)
                    or policy.protiv_kalendara(p, o.slobodno)
                    or o.slobodno and policy.druga_okna(p, o.slobodno)):
                continue
            return p
        return None

    def _potvrda_bez_upisa(self, govor: str, o: Odgovor) -> bool:
        """The speech says a booking is made (_potvrda), but there is no support: no calendar tag in this turn
        (o.kal_provera) and no booking of this call (kal.moje) whose slot the speech names. The support is the calendar
        state, not words: previously "...Saturday at ten, doctor Marković, everything is booked" in a turn AFTER the
        booking was replaced by the phrase termin_odbijen, and the booked caller heard "I cannot confirm". A
        cancellation (_OTKAZ) is not confirmed by a call booking: a cancelled booking is not in moje, and a live one did
        not become a cancellation. A support is also a pending tag that the code executes in this turn (o.izvrsi, the
        trial is not a refusal): "Booked you." after it is true."""
        if not _potvrda(govor, self.jezik) or o.kal_provera:
            return False
        if o.izvrsi and not (o.izvrseno or "").startswith("odbijeno"):
            return False
        # speech without a day and time ("I already booked you today", "You are booked, have a nice day") with a live
        # booking in the call is about it: previously it was an alarm, and the booked caller heard "I cannot confirm, I
        # will pass it to a colleague". The slot named counts only from the call's bookings
        okna = {z.okno for z in self.kal.moje}
        nazvana = profile.termini_iz_teksta(govor)
        if not okna or policy.i_latinicom(_OTKAZ.search, govor):
            return True
        if nazvana:
            return not nazvana <= okna
        # without a slot and with a live booking it is about that booking only: a booking state ("You are booked") or
        # "already" ("I already booked you"). A move ("Done, I moved your booking") and a new booking ("Booked Anna
        # too") without a tag are an alarm: their support is not the earlier booking. Boundary: "Anna already booked"
        # without a slot passes, like "already"
        if policy.i_latinicom(_POMERANJE.search, govor):
            return True
        return not policy.i_latinicom(_STANJE_ZAPISA.search, govor)

    def _ceka_sverku(self, tag: str, o: Odgovor) -> bool:
        """The brain's calendar tag is not executed but always waits for a "yes" to a code read-back of its fields
        (tag_pre_potvrde, SVERKA sounds): neither the caller's consent to the model's speech nor the words of its
        question confirm the tag (requirement: the calendar changes only on a "yes" to a code read-back). A repeat of
        something already done (vec_zakazano, vec_pomereno) does not wait: the calendar does not change, it answers
        "already" itself."""
        d = tag.strip("[]").split("|")
        return d[0] in _KAL_VRSTE and len(d) >= 2 and not o.kal_provera.get(tag, "").startswith("vec_")

    def _broj_koda(self, o: Odgovor) -> str | None:
        """The caller's number known to the code: the last full one (from TEL_MIN_CIFARA digits, like a booking in
        _kalendar) that they dictated during the call (digits as said), otherwise caller ID; None means the code has no
        full number (a dictation fragment "+3 81... 60." does not count as a number: the read-back would read a
        fragment)."""
        def pun(t: str) -> bool:
            return len(profile.tel_cifre(t)) >= TEL_MIN_CIFARA
        if govor := [t for x in self._zvonjac_rekao(o) for t in policy.telefoni_kako_receni(x) if pun(t)]:
            return govor[-1]
        return next((t for t in policy.telefoni_kako_receni(self.tel or "") if pun(t)), None)

    async def _sverka_broja(self, o: Odgovor, glas: engine.Izlaz, cist: str | None):
        """Instead of the turn speech, a read-back with the code's number (_broj_koda) digit by digit, "Your number: ...
        Correct?", after a clean start (or what is already in the voice). After a fragment in the voice it starts with
        "Sorry,": the read-back sounds as a correction, not a second beginning of the same phrase. The speech guard
        (telefon_neslaze) and a calendar refusal by the tag number (_proveri_kalendar)."""
        tekst = SVERKA_BROJA.get(self.jezik, SVERKA_BROJA["sr"]).format(izgovor=broj_recima(self._broj_koda(o), self.jezik))
        if not cist and o.sent_tts.strip() and not o.sent_tts.rstrip().endswith((".", "!", "?")):
            tekst = SVERKA_BROJA_POSLE_ODLOMKA.get(self.jezik, "Izvinite, ") + tekst[0].lower() + tekst[1:]
        await self._razrez(o, glas, cist or o.sent_tts, "sverka_broja", tekst)

    def _sverka(self, o: Odgovor) -> tuple[str, str] | None:
        """A turn with a calendar tag that waits for a "yes" (_ceka_sverku): what sounds instead of the model speech. ->
        (tag, code read-back question from its fields, sverka_oznake) or None (fields cannot be parsed: the phrase
        pre_potvrde). The read-back is always full and sounds right after what is already in the voice (the first
        phrase): the model's speech of this turn with data, a claim about an action or a question of its own does not
        sound, and the turn has one question, the code read-back. Previously, after a clean start of the model speech a
        short kind of question sounded ("I move your booking, is that right?", SVERKA_KRATKO), and the caller confirmed
        what the model said, not the tag fields."""
        tag = next((t for t, r in o.kal_provera.items() if not r.startswith("odbijeno") and self._ceka_sverku(t, o)), None)
        if tag is None:
            return None
        tekst = sverka_oznake(tag, self.jezik, self.kal, self.tel)
        return (tag, tekst) if tekst else None

    async def _ishod_koda(self, o: Odgovor, glas: engine.Izlaz) -> bool:
        """The result of a confirmed tag as code speech, when the turn that executes it (o.izvrsi) gave no model speech:
        executed means ISHOD from the tag fields, a calendar trial refusal means the ready refusal phrase
        (_fraza_odbijanja). The turn sounds and is fixed, so _akcija executes the tag as with model speech. A turn
        without speech used to not sound, be dropped, and the booking was lost silently: the caller said "yes" to the
        read-back three times, and Gemini each time answered with a new zakazi call without speech. False means there is
        nothing to say (the tag fields cannot be parsed)."""
        rez = o.izvrseno or ""
        if rez.startswith("odbijeno"):
            fraza = _fraza_odbijanja(rez)
            tekst = phrase_cache.tekst(fraza, self.jezik, self._fraza(fraza))
        else:
            fraza, tekst = "ishod_koda", ishod_oznake(o.izvrsi, self.jezik, self.kal, self.tel)
        if not tekst:
            return False
        await self.ev("ishod_koda", seq=o.seq, tag=o.izvrsi, rezultat=rez, tekst=tekst)
        await self._razrez(o, glas, o.sent_tts, fraza, tekst)
        return True

    async def _zavrsni_kodom(self, o: Odgovor, glas: engine.Izlaz, tag: str) -> bool:
        """A closing tag ([PREBACI], [SPAM]) as the whole reply, without model speech: the code says the ready phrase in
        the call language ("connecting you to the doctor on duty", "goodbye"). Fixation waits for the turn's first
        sound, so a turn without speech used to stay unfixed and its tag was never executed: on the live call of
        27.12.2026 OpenAI Realtime answered two transfer requests with a silent prebaci call and the caller waited 36 s
        in silence until the third request."""
        fraza = _ZAVRSNE_FRAZE[tag.strip("[]").split("|")[0]]
        tekst = phrase_cache.tekst(fraza, self.jezik, self._fraza(fraza))
        await self.ev("zavrsni_kodom", seq=o.seq, tag=tag, tekst=tekst)
        await self._razrez(o, glas, o.sent_tts, fraza, tekst)
        return True

    async def _razrez(self, o: Odgovor, glas: engine.Izlaz, cist: str, fraza: str, tekst: str | None = None):
        """The clean prefix of the speech (_cist_pocetak) followed by the text of a ready phrase (or tekst: a read-back
        question from the tag, _sverka) in the same voice context: the turn audio is not muted (o.razrez), there is one
        voice seam. Live synthesis, the kes cache is not touched."""
        o.razrez = True
        tekst = tekst or phrase_cache.tekst(fraza, self.jezik, self._fraza(fraza))
        dalje = (cist[len(o.sent_tts.rstrip()):].strip() + " " + tekst).strip()
        if o.sent_tts and not o.sent_tts[-1].isspace():
            # what was fed ends without a space (a speech chunk up to the end of the stream, _u_glas): without one the
            # voice got "zakazivanje.Upisujem" as one word (a seam with an 860 ms pause)
            dalje = " " + dalje
        if await self._cekaj_tts(o):
            if "tts_prvi_tekst" not in o.t:
                o.t["tts_prvi_tekst"] = time.monotonic()
                await self.ev("tts_tekst", seq=o.seq)
            await self._snimanje(o, cist)
            # code text (read-back, ready phrase): on s2s it sounds as the engine's verbatim speech or our voice
            # (engine.Zadrzan)
            await glas.send(o.cid, dalje + " ", flush=True)
            o.sent_tts = (cist.rstrip() + " " + tekst).strip()
            # what the caller hears instead of the refusal
            await self.ev("razrez", seq=o.seq, cist=cist, fraza=fraza, text=tekst)
        await glas.close_ctx(o.cid)

    def _provera_okna(self, o: Odgovor) -> str | None:
        """PROVERA KALENDARA of the slot from the caller's last utterance that named a day; a day without a
            time gives None."""
        for x in reversed(self._zvonjac_rekao(o)):
            if p := self.kal.provera(x):
                return p
            if any(profile.dan_iz_reci(w) is not None for w in re.findall(r"\w+", x)):
                return None
        return None

    def _kalendar(self, tag: str, o: Odgovor, probno: bool) -> str:
        """The result of a calendar tag: a booking only for the number the caller dictated (or caller ID) and only into
        a free slot."""
        delovi = tag.strip("[]").split("|")
        if delovi[0] == "ZAKAZI" and len(delovi) > 2 and policy.telefon_neslaze(delovi[2], self._zvonjac_rekao(o), self.tel):
            return "odbijeno:telefon_neslaze"
        # the tag number is incomplete: a start the caller already said passes as "said", while a booking on a fragment
        # is a booking on someone else's number ("[ZAKAZI|Nikolaj|+381 60...|...]" was executed in a dictation pause). A
        # full number is from TEL_MIN_CIFARA digits in the 06... form (policy.diktat_broja: 9 with 0 may be full)
        if delovi[0] == "ZAKAZI" and len(delovi) > 2 and len(profile.tel_cifre(delovi[2])) < TEL_MIN_CIFARA:
            return "odbijeno:telefon_nepotpun"
        # the tag slot is the caller's slot when it is free: the caller's "subota 10:00" and
        # "subota 10:30" in the tag are not the same booking
        if (delovi[0] == "ZAKAZI" and len(delovi) > 3 and o.slobodno
                and (okno := profile.termin_iz_teksta(delovi[3])) and okno != o.slobodno):
            return "odbijeno:drugo_okno"
        # the caller must have said the tag name. A calendar refusal (slot busy, tag incomplete)
        # matters more: there is no point asking for a name for a booking that will not happen
        if delovi[0] == "ZAKAZI" and len(delovi) >= 6 and policy.ime_neslaze(delovi[1], self._zvonjac_rekao(o)):
            rez = self.kal.izvrsi(tag, probno=True, pozivalac=self.tel)
            return rez if rez.startswith("odbijeno") else "odbijeno:ime_nepoznato"
        return self.kal.izvrsi(tag, probno=probno, pozivalac=self.tel)

    async def _proveri_kalendar(self, o: Odgovor, glas: engine.Izlaz) -> bool:
        """Trial check of closed calendar tags during the stream (the calendar does not change: the draft may be
        cancelled). A refusal replaces the answer with the phrase termin_odbijen, and the booking confirmation does not
        sound. -> True if refused. If the tag number is wrong or incomplete and the code knows the caller's number, a
        read-back with that number (_sverka_broja), not a request to repeat and not a refusal: a tag with a fragment
        "+381 60" when a number was dictated used to give "repeat the number" (the repeat distorted STT, a booking on a
        wrong number), and with another number "I will pass it to a colleague", and the booking was lost. A request to
        repeat only when the code has no number."""
        if o.izvrsi:  # a pending tag is executed by code: the brain's tags of this turn are not executed or checked
            return False
        for tag in _KAL_TAG.findall(o.text):
            if tag in o.kal_provera:
                continue
            rez = o.kal_provera[tag] = self._kalendar(tag, o, probno=True)
            if rez.startswith("odbijeno"):
                o.politika = f"termin:{rez}"
                await self.ev("politika", seq=o.seq, razlog=o.politika, tekst=_TAG.sub("", o.text))
                if rez in ("odbijeno:telefon_neslaze", "odbijeno:telefon_nepotpun") and self._broj_koda(o):
                    await self._sverka_broja(o, glas, None)
                    return True
                await glas.close_ctx(o.cid, odbaci=True)
                await self._zameni(o, _fraza_odbijanja(rez))
                return True
        return False

    def _zvonjac_rekao(self, o: Odgovor) -> list[str]:
        """Everything the caller said during the call (recognised): what the number named by the assistant is
            checked against."""
        return [m["content"] for m in self.history if m["role"] == "user"] + [o.user_text]

    async def _mozak_stream(self, msgs, ctx, cid: str | None = None):
        """Turn speech from the engine (engine.Dvizhok.govor): chunks of speech text and usage; cid is the
            turn's output context."""
        async for x in self.dvizhok.govor(msgs, ctx, cid):
            yield x

    async def _citaj_glas(self, o: Odgovor, q: asyncio.Queue):
        while True:
            kind, data, t = await q.get()
            if kind == "audio":
                # after the policy trips, the utterance audio does not play (except the cut)
                if o.politika and not o.razrez:
                    continue
                if o.fraza_delova is not None and o.pocetak_nastavka is not None:
                    data = self._pocetak_nastavka(o, data)
                    if not data:
                        continue
                if "tts_prvi" not in o.t:
                    o.t["tts_prvi"] = t
                    await self.ev("tts_prvi", seq=o.seq)
                o.audio.append(data)
                if o.pusten:
                    self._oznake(o, len(o.audio) - 1)
                    self._u_red_hoda(o, data)
            elif kind == "kraj_dela":
                # the first part end in a turn with a phrase is the end of the phrase audio (it is fed with flush first)
                if o.prva and o.fraza_delova is None and (not o.politika or o.razrez):
                    self._kraj_fraze(o)
                    o.fraza_delova = len(o.audio)
                    if o.pusten:
                        self._oznake(o, len(o.audio))
            elif kind == "final":
                # a voice without a single audio frame is not whole: a read-back that is not in the audio did not finish
                # playing
                o.audio_done, o.glas_ceo = True, bool(o.audio)
                if o.pusten and o.glas_ceo:
                    self._kraj_zvuka_u_red(o)
                return
            else:
                # the voice failed inside the turn (an ElevenLabs context error): previously only an event, and the
                # caller heard a fragment or silence without a phrase, and the failure did not count. Now it is a vendor
                # failure of the turn; the replacement stops the reader (_zameni -> _ugasi_citaca), so it runs as a
                # separate task after this reader ends
                err = keys.skrij(str(data))
                await self.ev("tts_greska", seq=o.seq, err=err)
                o.audio_done = True
                if not o.otkazan and not self.ended:
                    t = self.loop.create_task(self._pad_vendora(o, f"tts: {err}"))
                    self.citaci.add(t)
                    t.add_done_callback(self.citaci.discard)
                return

    @staticmethod
    def _tih(fr: bytes) -> bool:
        return not audio.is_sound(audio.ulaw2lin(fr), SAV_TISINA_DB)

    def _kraj_fraze(self, o: Odgovor):
        """The silence tail of the first phrase beyond SAV_KRAJ_KADROVA: from the frame queue (the turn sounds) or from
        its audio (not released yet). Silence that already went to the caller does not come back."""
        if o.pusten:
            n = len(self.play)
            while n and isinstance(self.play[n - 1], bytes) and self._tih(self.play[n - 1]):
                n -= 1
            # after the last audio of the phrase (or the whole queue is quiet)
            if n == 0 or isinstance(self.play[n - 1], bytes):
                del self.play[n + SAV_KRAJ_KADROVA:]
            return
        zvuk = b"".join(o.audio)
        n = len(zvuk) // audio.FRAME
        while n and self._tih(zvuk[(n - 1) * audio.FRAME:n * audio.FRAME]):
            n -= 1
        if n:
            o.audio = [zvuk[:(n + SAV_KRAJ_KADROVA) * audio.FRAME]]

    def _pocetak_nastavka(self, o: Odgovor, data: bytes) -> bytes:
        """The start of the continuation after the phrase: quiet frames beyond SAV_POCETAK_KADROVA are trimmed
            up to the first sound."""
        k = 0
        while k + audio.FRAME <= len(data) and self._tih(data[k:k + audio.FRAME]):
            k += audio.FRAME
        tihih = k // audio.FRAME
        ostavi = max(0, min(tihih, SAV_POCETAK_KADROVA - o.pocetak_nastavka))
        o.pocetak_nastavka += ostavi
        if k < len(data):
            o.pocetak_nastavka = None  # the chunk has sound (or an incomplete frame): everything after is as is
        return data[k - ostavi * audio.FRAME:]

    def _oznake(self, o: Odgovor, i: int):
        """Seam marks into the frame queue before chunk o.audio[i] (i == len(o.audio) means no chunks after it yet):
        fraza_kraj_zvuka after the last frame of the first phrase audio, nastavak_zvuk before the first frame of the
        continuation. The player sends them as an event between frames (_posalji_kadar): the caller sees the boundary in
        its frame stream (caller_bot.sav)."""
        if o.fraza_delova != i:
            return
        for ime, uslov in (("fraza_kraj_zvuka", True), ("nastavak_zvuk", i < len(o.audio))):
            if uslov and ime not in o.oznake:
                o.oznake.add(ime)
                self.play.append((ime, o.seq))

    def _u_red_hoda(self, o: Odgovor, data: bytes):
        """The turn audio into the frame queue; before its first frame the mark zvuk_hoda: the player, on reaching it,
        decides the turn audio (_posalji_kadar). A turn whose audio is already decided gets no mark."""
        if not o.zvuk_u_redu and not o.zvuk.is_set():
            o.zvuk_u_redu = True
            self.play.append(("zvuk_hoda", o.seq))
        self._u_red(data)

    def _kraj_zvuka_u_red(self, o: Odgovor):
        """The mark zvuk_kraj into the frame queue after the last frame of a released turn whose voice arrived whole
        (o.glas_ceo): the player, on reaching it, marks the turn as played out (_posalji_kadar, Odgovor.odsviran). A
        barge-in removes it together with the unplayed audio (_ocisti_red): the turn did not finish playing."""
        if o.seq not in self.kraj_zvuka and not o.odsviran:
            self.kraj_zvuka[o.seq] = o
            self.play.append(("zvuk_kraj", o.seq))

    async def _snimi_bez_zvuka(self, o: Odgovor, razlog: str):
        """A turn the caller did not hear is dropped whole: the task stops while waiting for audio (history, segments,
        tags are not fixed), and the voice reader stops with it."""
        self.zvuk_ceka.pop(o.seq, None)
        if o.task and not o.task.done():
            o.task.cancel()
        await self.ev("snet_bez_zvuka", seq=o.seq, razlog=razlog)

    @staticmethod
    async def _ugasi_citaca(o: Odgovor):
        """The turn audio is no longer needed by the caller (turn dropped, replaced by a ready phrase, interrupted, call
        ended): its voice reader is stopped and awaited so that no late chunk enters the frame queue. The reader of a
        replaced turn (the voice context is closed before text, so "final" never comes) used to hang on q.get until the
        end of the call, and the garbage collector destroyed it with "Task was destroyed but it is pending!
        Poziv._citaj_glas"."""
        c = o.citac
        if c is None or c.done():
            return
        c.cancel()
        await asyncio.wait({c})

    def _zvuk_resen(self, seq: int):
        if (o := self.zvuk_ceka.pop(seq, None)) is not None:
            o.zvuk.set()

    def _u_red(self, data: bytes):
        for k in range(0, len(data), audio.FRAME):
            fr = data[k:k + audio.FRAME]
            if len(fr) < audio.FRAME:
                fr = fr + b"\xff" * (audio.FRAME - len(fr))
            self.play.append(fr)

    async def _pusti(self, o: Odgovor):
        if o.pusten or o.otkazan:
            return
        o.pusten = True
        o.vypusten.set()
        # a previous turn with no audio mark in the queue: if the voice finished (audio_done) there will be no audio,
        # and it is decided as played; if the voice is still going, its audio would come after this turn and its tag
        # would execute before audio: it is dropped, as on a cut
        for x in [x for x in self.zvuk_ceka.values() if not x.zvuk_u_redu]:
            if x.audio_done:
                self._zvuk_resen(x.seq)
            else:
                await self._snimi_bez_zvuka(x, "novi_izlaz")
        self.zvuk_ceka[o.seq] = o
        self.playing_reply = o
        await self.ev("pusten", seq=o.seq, ima_zvuka=bool(o.audio))
        if self.k.ack and not o.audio:  # a filler is not turn speech: it does not decide the turn audio
            self._u_red(phrase_cache.get("ack", jezik=self.jezik))
            await self.ev("ack", seq=o.seq)
        for i, a in enumerate(o.audio):
            self._oznake(o, i)
            self._u_red_hoda(o, a)
        self._oznake(o, len(o.audio))
        if o.glas_ceo:
            self._kraj_zvuka_u_red(o)

    async def _zavrsi_poziv(self, razlog: str, seq: int | None = None, tekst: str | None = None):
        """The phrase "I will pass it to a colleague" sounds last: the message to a colleague is the event poruka_kolegi
        (what the caller said and the number from their speech, as code text, without the brain: the vendor may be
        down), then the player hangs up when the phrase finished playing or was dropped (_kraj_spreman), no later than
        KRAJ_AGENTA_ROK_S. Previously the phrase promised a callback while the call went on or hung in silence."""
        if self.kraj_agenta:
            return
        self.kraj_agenta = razlog
        self.kraj_agenta_rok = time.monotonic() + KRAJ_AGENTA_ROK_S
        replike = [m["content"] for m in self.history if m["role"] == "user" and m["content"] != "(poziv je primljen)"]
        # the utterance of the turn on which the vendor failed is not fixed in the history (the turn was not spoken in
        # its own text)
        for x in (tekst, " ".join(self.segments)):
            if x and x.strip() and (not replike or replike[-1] != x):
                replike.append(x)
        brojevi = [t for x in replike for t in policy.telefoni(x)]
        await self.ev("poruka_kolegi", seq=seq, razlog=razlog, tel_poziva=self.tel, broj_iz_govora=brojevi[-1] if brojevi else "",
                      replike=replike)

    def _kraj_spreman(self) -> bool:
        """It is safe to hang up: the audio queue is empty, no turn is sounding, the last turn is released or dropped
        (its phrase does not wait for the gate), or the deadline has passed."""
        if time.monotonic() >= self.kraj_agenta_rok:
            return True
        cur = self.cur
        return not self.play and self.playing_reply is None and (cur is None or cur.otkazan or cur.pusten)

    async def _spusti_slusalicu(self):
        await self.ev("kraj_agenta", razlog=self.kraj_agenta)
        self.ended = True
        try:
            await self.ws.close(1000, "kraj_agenta")
        except Exception:
            pass

    async def _pad_vendora(self, o: Odgovor, err: str):
        """A vendor failure on a turn (brain, voice, speech-to-speech): a fallback phrase instead of the turn speech,
        the call is not lost. One turn is one failure: a voice that failed in the reader and a brain that fell right
        after on the same turn give no second phrase and no count."""
        if o.pao_vendor:
            await self.ev("greska", seq=o.seq, err=err[:300], zaredom=self.otkazi_zaredom, ponovljen=True)
            return
        o.pao_vendor = True
        self.otkazi_zaredom += 1
        await self.ev("greska", seq=o.seq, err=err[:300], zaredom=self.otkazi_zaredom)
        if self.otkazi_zaredom < OTKAZA_DO_KRAJA:
            # the call goes on: the phrase asks to repeat and does not promise a callback
            await self._zameni(o, "greska_hod")
        else:
            # the vendor is down: the promise to pass it to a colleague is kept: the message is recorded, the agent
            # hangs up
            await self._zameni(o, "greska")
            await self._zavrsi_poziv("vendor", seq=o.seq, tekst=o.user_text)

    async def _zameni(self, o: Odgovor, fraza: str):
        """Replace the utterance audio with a ready phrase (policy, vendor failure). If the utterance already sounds,
        what is unplayed is dropped and the phrase is queued at once; if not released yet, it goes out at the gate like
        an ordinary answer."""
        await self._ugasi_citaca(o)  # the turn speech will not sound: the brain voice is no longer read
        n = self._fraza(fraza)
        o.audio = [phrase_cache.get(fraza, jezik=self.jezik, n=n)]
        o.audio_done = True
        # the turn speech (and the read-back in it) will not sound: the replacement has no end-of-audio mark
        o.glas_ceo = False
        o.zamena, o.zamena_tekst = fraza, phrase_cache.tekst(fraza, self.jezik, n)
        # what the caller hears instead of the turn speech
        await self.ev("zamena", seq=o.seq, fraza=fraza, text=o.zamena_tekst)
        o.fraza_delova = None  # a ready phrase instead of the turn speech: no seam, no marks
        if o.pusten:
            self._ocisti_red()
            self._u_red_hoda(o, o.audio[0])
        elif self.sil_ms >= self.k.t_gate_ms and self.sil_ms >= self._kapija_ms():
            await self._pusti(o)

    async def _otkazi(self, o: Odgovor, razlog: str):
        o.otkazan = True
        if o.task:
            o.task.cancel()
        await self.ev("otkazano", seq=o.seq, razlog=razlog)
        # the engine speech for a dropped turn (s2s: verbatim) does not continue
        await self.dvizhok.prekini_hod(o.cid, o.seq)
        self.cur = None

    def _ocisti_red(self):
        """Unplayed audio is dropped; zvuk_hoda marks go with it, their turns place a mark again with the next audio."""
        self.play.clear()
        self.kraj_zvuka.clear()
        for x in self.zvuk_ceka.values():
            x.zvuk_u_redu = False

    async def _prekid(self, razlog: str):
        o = self.playing_reply
        self._ocisti_red()
        self.playing_reply = None
        self.barge_ms = 0
        # turns the caller did not hear (audio not decided) are dropped whole: the task stops while waiting for audio,
        # no tags
        bez_zvuka = sorted(self.zvuk_ceka)
        snjati = list(self.zvuk_ceka.values())
        for x in snjati:
            if x.task and not x.task.done():
                x.task.cancel()
        self.zvuk_ceka.clear()
        for x in snjati:
            await self.dvizhok.prekini_hod(x.cid, x.seq)
        if o is not None:
            rekla, cuo = self._prozvucalo(o)
            # the turn was dropped whole before the first sound: the caller did not hear it, there was
            # nothing to interrupt
            if rekla and o.kadrova_cuo:
                self.prekinut = (rekla, cuo)
            await self.ev("prekid", seq=o.seq, razlog=razlog, rekla=rekla, cuo=cuo,
                          **({"bez_zvuka": bez_zvuka} if bez_zvuka else {}))
            if o.task and not o.task.done():
                o.task.cancel()
            # the engine's verbatim speech (a read-back) lives in the output task, not the turn task: it is dropped
            # here, otherwise the vendor would speak it to the end and we would pay for what nobody hears
            await self.dvizhok.prekini_hod(o.cid, o.seq)
            # a heard turn whose task already ended while the voice is still going: the unplayed audio is dropped, and
            # the rest of its voice does not enter the queue (a caller who barged in would hear the rest of the answer)
            await self._ugasi_citaca(o)
        self.cur = None

    @staticmethod
    def _prozvucalo(o: Odgovor) -> tuple[str, str]:
        """(what was fed to the voice for the turn without tags, its start by the share of played turn audio frames, by
        whole words). For a replacement by a ready phrase, its wording. If the arrived turn audio is not all of it (the
        voice was still going), the share is higher than the real one: "otprilike" to the brain."""
        rekla = " ".join(_TAG.sub(" ", o.zamena_tekst if o.zamena else o.sent_tts).split())
        ukupno = sum(len(a) for a in o.audio) // audio.FRAME
        if not rekla or not ukupno or not o.kadrova_cuo:
            return rekla, ""
        reci, granica = rekla.split(), len(rekla) * min(1.0, o.kadrova_cuo / ukupno)
        k, duz = 0, 0
        while k < len(reci) and duz + len(reci[k]) <= granica:
            duz += len(reci[k]) + 1
            k += 1
        return rekla, " ".join(reci[:k])

    def _fraza(self, ime: str) -> int:
        """The wording of a ready phrase for this sounding: in turn within the call, a repeated phrase sounds
            different (phrase_cache.varijanti)."""
        n = self.fraze_n.get(ime, 0)
        self.fraze_n[ime] = n + 1
        return n

    async def _akcija(self, tag: str, o: Odgovor):
        delovi = tag.strip("[]").split("|")
        kind = delovi[0]
        if kind in ("ZAKAZI", "POMERI", "OTKAZI"):
            # a booking only for the number the caller dictated (or caller ID) and only into a free slot;
            # a refusal sounds as a ready phrase after the answer
            rez = self._kalendar(tag, o, probno=False)
            await self.ev("akcija", seq=o.seq, tag=tag, rezultat=rez)
            # the phrase has not sounded yet
            if rez.startswith("odbijeno") and not (o.politika or "").startswith("termin:"):
                fraza = _fraza_odbijanja(rez)
                n = self._fraza(fraza)
                self._u_red(phrase_cache.get(fraza, jezik=self.jezik, n=n))
                self.history.append({"role": "assistant", "content": phrase_cache.tekst(fraza, self.jezik, n)})
            return
        if self.ended:
            # a heard turn finished after hang-up (close): a calendar booking is a promise to the caller and was
            # executed above; a transfer to the on-call doctor and ending a conversation with a scammer have nobody to
            # act on
            await self.ev("tag_posle_kraja", seq=o.seq, tag=tag)
            return
        await self.ev("akcija", seq=o.seq, tag=tag)
        if kind == "PREBACI":
            # warm transfer: a brief summary for the on-call doctor by the vendor of the call's engine, then the bridge.
            # The summary only helps the doctor: its failure (key, balance, network, deadline) transfers with an empty
            # one. Live call 26.12.2026: the summary call failed, prebacivanje never came and the caller stayed in
            # silence after "prebacujem vas"
            t0 = time.monotonic()
            razgovor = "\n".join(f"{x['role']}: {x['content']}" for x in self.history[-8:])
            try:
                tekst = await asyncio.wait_for(sazetak.napisi(self.k, razgovor, self.tel), sazetak.ROK_S)
            except Exception as e:  # noqa: BLE001 - any summary failure must not keep the caller from the doctor
                tekst = ""
                await self.ev("sazetak_pao", seq=o.seq, dvizhok=self.k.dvizhok, vrsta=type(e).__name__,
                              err=keys.skrij(str(e))[:300])
            await self.ev("prebacivanje", seq=o.seq, dezurni=profile.DEZURNI, sazetak=tekst,
                          ms=round((time.monotonic() - t0) * 1000))
        elif kind == "SPAM":
            await self.ev("kraj_spam", seq=o.seq)

    # ---------- outgoing stream ----------
    async def player(self):
        t0 = time.monotonic()
        n = 0
        while not self.ended:
            n += 1
            target = t0 + n * audio.FRAME_MS / 1000
            d = target - time.monotonic()
            if d > 0:
                await asyncio.sleep(d)
            await self._posalji_kadar()
            if self.kraj_agenta and self._kraj_spreman():
                await self._spusti_slusalicu()

    async def _posalji_kadar(self):
        """One 20 ms frame to the caller. Seam marks before the frame go as an event on the same ws: the caller gets it
        exactly between the last frame of the phrase audio and the next frame."""
        while self.play and isinstance(self.play[0], tuple):
            ime, seq = self.play.pop(0)
            if ime == "zvuk_hoda":  # the next frame is the first sound of the turn: the caller hears it
                self._zvuk_resen(seq)
            # the turn voice arrived when its frames had already gone: the mark is at the head of the
            # queue
            elif ime == "zvuk_kraj":
                await self._kraj_zvuka(ime, seq)
                continue
            await self.ev(ime, seq=seq)
        if self.play:
            fr = self.play.pop(0)
            await self.ws.send(fr)
            if (o := self.playing_reply) is not None and o.zvuk.is_set():
                o.kadrova_cuo += 1
            # the last frame of the turn went out: the turn finished playing in this same tick, not a frame later
            # (odgovor_odsviran sees an empty queue)
            while self.play and isinstance(self.play[0], tuple) and self.play[0][0] == "zvuk_kraj":
                await self._kraj_zvuka(*self.play.pop(0))
            if not self.play and self.playing_reply is not None:
                o = self.playing_reply
                if o.audio_done or o.otkazan or (o.task and o.task.done() and o.audio_done):
                    self.playing_reply = None
                    self._zvuk_resen(o.seq)
                    await self.ev("odgovor_odsviran", seq=o.seq)
        else:
            await self.ws.send(SILENCE)
            o = self.playing_reply
            if o is not None and o.audio_done:
                self.playing_reply = None
                self._zvuk_resen(o.seq)  # played without audio (a turn of a single tag): fixation as before
                await self.ev("odgovor_odsviran", seq=o.seq)

    async def _kraj_zvuka(self, ime: str, seq: int):
        """The zvuk_kraj mark (_kraj_zvuka_u_red) reached the player: the last frame of the turn went to the
            caller, the turn finished playing."""
        if (x := self.kraj_zvuka.pop(seq, None)) is not None:
            x.odsviran = True
        await self.ev(ime, seq=seq)

    async def pokreni(self) -> bool:
        """Call start before the greeting: recognition and the engine are connected and warmed up. A vendor failure here
        (a wrong or revoked key, quota, network) is not silence: the caller hears the ready phrase "I will pass it to a
        colleague", the log gets start_pao with the step and the reason, the message to a colleague is poruka_kolegi,
        and the agent hangs up."""
        korak = "dvizhok"
        try:
            if self.greska_stvaranja is not None:
                raise self.greska_stvaranja
            korak = "stt"
            await self.stt.connect()
            korak = "dvizhok"
            await self.dvizhok.pripremi(self.jezik)
        except Exception as e:  # noqa: BLE001 - any start failure sounds as a phrase
            await self._start_pao(korak, e)
            return False
        if self.brzi:
            await self.brzi.warm()  # it swallows its own errors: the fast model does not hinder the call
        await self.ev("spreman", **self.snimak_dvizhka())
        return True

    async def _start_pao(self, korak: str, e: Exception):
        self.start_pao = korak
        n = self._fraza("greska")
        await self.ev("start_pao", korak=korak, dvizhok=self.k.dvizhok, vrsta=type(e).__name__,
                      err=keys.skrij(f"{type(e).__name__}: {e}")[:300], text=phrase_cache.tekst("greska", self.jezik, n))
        self.history.append({"role": "assistant", "content": phrase_cache.tekst("greska", self.jezik, n)})
        # the phrase from the cache (cache/): the voice of the vendor that failed is not needed; if it is not in the
        # cache and ElevenLabs is unavailable, the call closes with the start_pao reason, and the call page shows the
        # phrase text (the event above)
        try:
            self._u_red(phrase_cache.get("greska", jezik=self.jezik, n=n))
        except Exception as g:  # noqa: BLE001
            await self.ev("start_pao_fraza", err=keys.skrij(f"{type(g).__name__}: {g}")[:300])
        await self._zavrsi_poziv("start_pao")

    async def pozdrav(self):
        a = phrase_cache.get("pozdrav", self.k.tts_model if self.k.tts_model.startswith("eleven_v4") else "eleven_v4_turbo")
        self.history.append({"role": "user", "content": "(poziv je primljen)"})
        self.history.append({"role": "assistant", "content": phrase_cache.tekst("pozdrav")})
        self._u_red(a)
        await self.ev("pozdrav", ms=len(a) * 1000 // audio.SR)

    async def close(self):
        self.ended = True
        # the call is over: the voice is needed by nobody, the readers of all turns stop first, no frame enters the
        # queue any more
        for c in list(self.citaci):
            c.cancel()
        if self.citaci:
            await asyncio.wait(set(self.citaci))
        # a turn the caller did not hear (audio not decided: released without audio in zvuk_ceka, not yet released
        # self.cur) is dropped: it used to live after the end of the call, waiting for silence in _cekaj_tts forever or
        # releasing itself. A heard turn (audio decided) is finished to fixation without voice: the caller heard "Booked
        # you...", and the booking tag at the start of the answer (profile.PRAVILA) is executed while the brain writes
        # the tail; _cekaj_tts does not wait when ended is set, and the voice gets no text. close used to drop it too: a
        # booking the caller had heard about was not made. The wait limit is DOVRSI_POSLE_KRAJA_S
        hodovi = {x for x in (self.cur, self.playing_reply, *self.zvuk_ceka.values())
                  if x is not None and x.task is not None and not x.task.done()}
        snimi = {x.task for x in hodovi if not x.zvuk.is_set()}
        for t in snimi:
            t.cancel()
        if snimi:
            await asyncio.wait(snimi)
        self.zvuk_ceka.clear()
        cuveni = sorted((x for x in hodovi if x.zvuk.is_set()), key=lambda x: x.seq)
        if cuveni:
            _, ostali = await asyncio.wait({x.task for x in cuveni}, timeout=DOVRSI_POSLE_KRAJA_S)
            for t in ostali:
                t.cancel()
            if ostali:
                await asyncio.wait(ostali)
            for x in cuveni:
                await self.ev("posle_kraja", seq=x.seq, ishod="rok" if x.task in ostali else "dovrsen")
        if self.ceka_potvrdu:
            # the call ended (the caller hung up or was silent to the end) after a code read-back without an answer:
            # nothing was executed, the pending tag is dropped, and an event goes to the log. After finishing the heard
            # turns: the read-back may have sounded as the last of them
            culo = self.sverka_hod is not None and self.sverka_hod.odsviran
            # seq is the turn in which the read-back sounded: the counter and the analysis link the event to the turn
            await self.ev("sverka_bez_odgovora" if culo else "sverka_prekinuta", tag=self.ceka_potvrdu,
                          seq=self.sverka_hod.seq if self.sverka_hod is not None else None, razlog="kraj_zvonka")
            self.ceka_potvrdu = self.sverka_koda = self.sverka_hod = None
        if self.stt_obnova is not None:
            self.stt_obnova.cancel()
        await self.stt.close()
        if self.brzi:
            await self.brzi.close()
        # the engine was not created (a failure in the constructor): there are no connections; after a pripremi failure
        # those that managed to open (the ElevenLabs voice, recognition) are closed: close used to not be called, and
        # sockets lived to the end of the process
        await self.ev("tts_chars", chars=await self.dvizhok.zatvori() if self.dvizhok is not None else 0)


def audio_tekst(t: str) -> str:
    """Scribe sometimes inserts Cyrillic lookalike letters into Latin text: fixed word by word."""
    lat = str.maketrans("аеорсхуАЕОРСХ", "aeopcxyAEOPCX")
    out = []
    for w in t.split(" "):
        has_lat = any("a" <= c.lower() <= "z" for c in w)
        out.append(w.translate(lat) if has_lat else w)
    return " ".join(out)


async def handler(ws):
    start = json.loads(await ws.recv())
    # as bytes: compare_digest of strings with non-ASCII raises TypeError (as in the bridge): a foreign token closes the
    # connection, not crashes it
    if not hmac.compare_digest(str(start.get("token", "")).encode(), os.environ["SEKRETAR_TOKEN"].encode()):
        await ws.close(1008, "token")
        return
    p = Poziv(ws, start)
    play = None
    try:
        # the start is under the same finally as the call: a vendor failure at start closes the open connections
        ok = await p.pokreni()
        play = asyncio.create_task(p.player())  # after a start failure the player gives the phrase and hangs up
        if ok:
            await p.pozdrav()
        async for msg in ws:
            if isinstance(msg, bytes):
                # the call did not start: the caller's speech is not recognised (otherwise _stt_obnovi
                # would bring STT up)
                if not p.start_pao:
                    await p.on_frame(msg)
            else:
                m = json.loads(msg)
                if m.get("type") == "kraj":
                    break
                if m.get("type") == "kraj_govora" and not p.start_pao:
                    await p.kraj_govora()
    finally:
        await p.close()
        if play is not None:
            play.cancel()
        try:
            await ws.close()
        except Exception:
            pass


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18765)
    a = ap.parse_args()
    if not os.environ.get("SEKRETAR_TOKEN"):
        raise SystemExit("SEKRETAR_TOKEN is not set: the agent will not start without a run token (run_web_phone.sh sets it)")
    # origins=[None]: only connections without an Origin (a script) are accepted; any browser gets HTTP 403
    async with websockets.serve(handler, "127.0.0.1", a.port, max_size=2**22, origins=[None]):
        print(f"agent spreman ws://127.0.0.1:{a.port}", flush=True)
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
