"""Refusal of call recording by words: a light module without torch or vendor SDKs (only re and policy).

It holds two safeguards for the recording tag: the caller's words (otkaz_pozivaoca) and the brain's speech without a
tag (ne_snimam_govor), plus their shared vocabulary. They live in a module of their own, free of the audio and
vendor dependencies of agent.py (torch, silero_vad, anthropic); agent re-exports the names.
"""
import re

from . import policy

# data subject words (number, name, details): one list for the booking guard and for the refusal safeguard (_PREDMET_PRIJEMA)
_PREDMET = (r"номер\w*|телефон\w*|им[яеи]|фамили\w*|цифр\w*|данн\w*|broj\w*|ime|imena|prezim\w*|telefon\w*|"
            r"cifr\w*|podat\w*|number|name|details")

# Two safeguards for the recording tag with opposite error costs (one shared function for both paths oscillated: a fix
# for the brain's speech blinded the caller path, and vice versa):
# - otkaz_pozivaoca: the CALLER's words, checked on every final utterance under any configuration (Poziv._on_commit),
#   without a model: the recording-consent requirement is that a refusal is decided by code independently of the model.
#   When in doubt, switch recording off: a privacy violation is worse than a lost recording (a booking request for
#   Saturday containing "don't record me" switches call recording off, an error in the safe direction). The imperative
#   "ne snimajte / don't record" is a refusal with any complement ("don't record, I will dictate the number").
# - ne_snimam_govor: the BRAIN's speech without a tag (_snimanje): a promise "više ne snimam" is carried out (said =
#   done), while a weak "not" in a booking context ("Zapisujem vas za subotu, ne kasnite", "we can't record a new
#   booking") does not switch off the recording of a consenting caller.
# The recording word and the refusal word must be in one sentence within _SNIM_OKNO words
_SNIM_OKNO = 5
_SNIM = re.compile(r"^(snim\w*|record|recorded|recording|запис\w*)$")
# "snimak/snimanje zuba", "RTG snimak", "panoramski snimak" are X-rays from the price list, not call recording. "Call" must
# be a noun: a verb ("zvonite", "pozivate") does not name the conversation
_RAZGOVOR = re.compile(r"^(razgovor\w*|poziv|poziva|pozivu|pozivom|pozivi|call|conversation|разговор\w*|звонок|звонк\w*|"
                       r"бесед\w*)$")
# English "call" is a noun only with a determiner before it ("this call", "your call"); "call us" is a verb
# ("If you need to cancel, call us; we can't record a new booking today")
_CALL_ODREDNIK = re.compile(r"^(this|the|our|your|a|that|my|whole|entire)$")
_STOMATOLOGIJA = re.compile(r"^(zub\w*|rtg|rendgen\w*|panoram\w*|ortopan\w*|vilic\w*|x|ray|xray|dental)$")
# Russian forms of "to book/write down" (past tense, participle, noun, infinitive) as in "booked you, do not forget your
# passport", "I did not write the number down", "cannot book you": about an appointment or data, not about the call
_ZAPIS_PRIJEM = re.compile(r"^(запис[ьи]|записью|записей|записать|записаться|запишу|запишем|записываться|записал\w*|"
                           r"записан\w*)$")
# Complement of the recording verb (up to 3 words after it): an appointment, data or an unspecified object ("record a new
# booking", "record a no-show fee", "I'm recording your details", "record you for Saturday"): about an appointment,
# not about the call
_PREDMET_PRIJEMA = re.compile(rf"^(вас|ваш\w*|на|za|vas|vaš\w*|vas\w*|you|for|booking\w*|appointment\w*|reservation\w*|"
                              rf"visit\w*|fee\w*|a|an|{_PREDMET})$")
# The same complement BEFORE the verb (up to _PRIJEM_PRE words): "za subotu vas ne snimam" is an answer to a caller who
# is amending a booking (case B of PRAVILA), not a promise about the call; without this the safeguard switched call
# recording off in 3 of 3 replies of the real brain. A preposition counts only with an object: "in the future", "for now",
# "at this point" describe when the refusal applies, and "u redu" is agreement, not a booking
_PRIJEM_PRE = 4
_ZAMENICA_PRIJEMA = re.compile(r"^(вас|vas|you)$")
_PREDLOG_PRIJEMA = re.compile(r"^(на|в|за|za|u|na|for|on|at)$")
_NE_PREDMET = re.compile(r"^(redu|дальнейш\w*|будущ\w*|эт\w*|сейчас|теперь|данн\w*|buduć\w*|buduc\w*|dalje|nadalje|ovaj|ovo\w*|"
                         r"ov\w*|sad|sada|trenut\w*|moment\w*|this|that|now|the|future|point|any|all)$")
_SNIM_JAKO = re.compile(r"^(isključ\w*|iskljuc\w*|zaustav\w*|prekin\w*|prekid\w*|prest\w*|выключ\w*|отключ\w*|останов\w*|"
                        r"прекра\w*|прекрат\w*|stop\w*|disabl\w*|paus\w*|off|turned)$")
_SNIM_SLABO = re.compile(r"^(ne|neće\w*|neću|nećemo|nece\w*|necu|necemo|nije|nisam|nismo|bez|nemoj\w*|не|без|больше|not|"
                         r"never|without|longer)$")
# A weak refusal word directly BEFORE the recording word (up to 2 words: "više ne snimam", "won't record", "no longer
# recording", "neće se snimati") negates the recording itself; after it ("snimam, ne prekidajte vezu") it belongs to
# another verb
_SNIM_SLABO_PRE = 2


def _reci_recenica(tekst: str) -> list[list[str]]:
    return [re.findall(r"\w+", r) for r in policy._recenice(tekst.lower().replace("n't", " not").replace("n’t", " not"))]


def otkaz_pozivaoca(tekst: str) -> bool:
    """The caller's words refuse call recording: a recording word (_SNIM) and a refusal word (_SNIM_JAKO, _SNIM_SLABO) in
    one utterance within _SNIM_OKNO words, in any order, with any complement. Not a refusal: only an X-ray
    (_STOMATOLOGIJA) without a conversation/call in the sentence, e.g. "RTG snimak ne radimo". No model decides the
    meaning (Poziv._on_commit calls this on every final utterance): an error here goes toward "do not record". Serbian
    Cyrillic is handled through policy.i_latinicom."""
    # The caller's utterance is one chain of words and sentence boundaries do not split it: "Are you recording? No need,
    # I will only give my name." is a refusal (when the question split the sentence, the "no need" was lost)
    for reci_ in [[w for r in _reci_recenica(tekst) for w in r]]:
        rentgen = (not any(_RAZGOVOR.match(w) for w in reci_)
                   and any(_STOMATOLOGIJA.match(w) for w in reci_))
        for i, w in enumerate(reci_):
            if not _SNIM.match(w) or rentgen:
                continue
            okolo = reci_[max(0, i - _SNIM_OKNO):i] + reci_[i + 1:i + 1 + _SNIM_OKNO]
            # English "no" directly before an English recording word ("No recording, please"): it is not in the shared
            # weak-word set, since Serbian "no" means "but" ("No, snimajte")
            if any(_SNIM_JAKO.match(x) or _SNIM_SLABO.match(x) for x in okolo) or (i and reci_[i - 1] == "no" and w.startswith("record")):
                return True
    return False


def ne_snimam_govor(tekst: str) -> bool:
    """The turn's speech tells the caller that the call is no longer recorded ("Zaustavila sam snimanje", "Razgovor nadalje
    neće biti snimljen", "I won't record this call", or the Russian equivalents of "recording is off").
    A strong refusal word (_SNIM_JAKO) counts with any recording word except an X-ray without a conversation. A weak
    one (_SNIM_SLABO) counts within the window if the sentence has a conversation/call as a noun; without them only
    directly before the recording word (_SNIM_SLABO_PRE), unless that word is a booking/data form (_ZAPIS_PRIJEM) or has
    a booking complement after the verb (_PREDMET_PRIJEMA) or before it (_ZAMENICA_PRIJEMA, a preposition with an
    object)."""
    for reci_ in _reci_recenica(tekst):
        o_razgovoru = any(_RAZGOVOR.match(w) and (w != "call" or i and _CALL_ODREDNIK.match(reci_[i - 1]))
                          for i, w in enumerate(reci_))
        rentgen = not o_razgovoru and any(_STOMATOLOGIJA.match(w) for w in reci_)
        for i, w in enumerate(reci_):
            if not _SNIM.match(w) or rentgen:
                continue
            okolo = reci_[max(0, i - _SNIM_OKNO):i] + reci_[i + 1:i + 1 + _SNIM_OKNO]
            if any(_SNIM_JAKO.match(x) for x in okolo):
                return True
            if o_razgovoru:
                if any(_SNIM_SLABO.match(x) for x in okolo):
                    return True
                continue
            pre = reci_[max(0, i - _PRIJEM_PRE):i]
            prijem = (_ZAPIS_PRIJEM.match(w) or any(_PREDMET_PRIJEMA.match(x) for x in reci_[i + 1:i + 4])
                      or any(_ZAMENICA_PRIJEMA.match(x) for x in pre)
                      or any(_PREDLOG_PRIJEMA.match(x) and not _NE_PREDMET.match(y) and not _SNIM_SLABO.match(y)
                             for x, y in zip(pre, pre[1:])))
            if not prijem and any(_SNIM_SLABO.match(x) for x in reci_[max(0, i - _SNIM_SLABO_PRE):i]):
                return True
    return False
