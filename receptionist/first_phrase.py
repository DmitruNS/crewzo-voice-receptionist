"""First phrase of a two-model reply (variant B).

The fast model does not write the phrase: it returns only the kind of the caller's utterance and the topic in the
caller's own words ("cena|skidanje kamenca"), and the code assembles the phrase from a template in the call language
("Skidanje kamenca, evo kako stoji."). A free-form phrase from the fast model was rejected after measurement: with Haiku
5.5 the policy cut 31 of 60, and facts without numbers ("Parkirajte na ulici pored ordinacije") are invisible to the
policy as words. The fast model has no words of its own: every word of the topic must be in the caller's utterance. The
assembled phrase goes through proveri once more: no number, no day, no doctor's name, no "yes/no", no booking verb. The
smart model continues after the phrase: what was already said is passed as a VEC_RECENO line in the turn's system
message (prefilling the reply with Haiku 5.5 returns 400), and a repeated beginning is removed by skini_ponavljanje.
"""
import re

from . import policy, profile
from .numbers import latinica, reci, u_brojeve

MAX_RECI = 9
_POLARNO = re.compile(r"^(da|ne|nema\w*|nije|nisu|naravno|može|moze|svakako|nažalost|nazalost|radimo|imamo|"
                      r"yes|no|not|sure|of|course|unfortunately|да|нет|не|конечно|можно|нельзя|к|сожалению|есть)$", re.I)
_ZAPIS = re.compile(r"(zakaz|upis|pomer|otkaz|rezerv|potvrđ|potvrdj|potvrdi(?:la|o|li|m|ću|cu)\b|book|schedul|cancel|confirm|reserv|запис|перен|отмен|подтвер|"
                    r"бронир|povez|prebac|connect|transfer|соедин|перевед)", re.I)
_VREME = re.compile(r"^(sutra|danas|prekosutra|jutr\w*|ujutr\w*|popodn\w*|uveč\w*|uvec\w*|veče\w*|sat\w*|čas\w*|minut\w*|"
                    r"nedelj\w*|vikend\w*|tomorrow|today|morning|afternoon|evening|monday|tuesday|wednesday|thursday|"
                    r"friday|saturday|sunday|weekend|hour\w*|завтра|сегодня|утр\w*|вечер\w*|понедельн\w*|вторн\w*|сред\w*|"
                    r"четверг\w*|пятниц\w*|суббот\w*|воскресен\w*|час\w*)$", re.I)
_LEKAR = re.compile(r"^(dr|doktor\w*|doktork\w*|marković\w*|markovic\w*|ilić\w*|ilic\w*|doctor\w*|"
                    r"доктор\w*|врач\w*|маркович\w*|илич\w*)$", re.I)
_CIR = re.compile(r"[а-яёђјљњћџ]", re.I)
# A topic is spoken only if EVERY word of it is a subject of the knowledge base: a price-list service
# (profile.USLUGE_RECI) or a noun from a BAZA section (teeth, parking, address, transport, hours, insurance, payment,
# children's dentistry). A caller word outside the vocabulary is the caller's own condition, and an echo would sound
# like agreement: "Is the filling free?" -> "Free, here's how it works.", "Pola cene pregled, evo kako stoji."
# Assessments and conditions (free, painless, džabe, pola cene, jeftinije, odmah, bez čekanja) are not in the vocabulary
# and are never spoken
_PREDMET = re.compile(
    r"^(?:" + "|".join(profile.USLUGE_RECI.values()) + r"|"
    r"skidanj|snjat|снят|remov|zub|stomatolog|dečij|decij|deč|dec[aei]\b|protet|krunic|kompliko|hirursk|parking|parkir|adres|lokacij|prevoz|"
    r"tramvaj|lift|sprat|radno|vreme|osigur|rfzo|plaćanj|placanj|kartic|gotovin|ordinacij|"
    r"зуб|стоматолог|детск|протез|протет|коронк|сложн|парков|адрес|транспорт|трамва|лифт|этаж|страхов|оплат|карт|"
    r"наличн|клиник|"
    r"tooth|teeth|dental|dentist|kid|child|crown|complicated|complex|address|location|transport|tram|elevator|"
    r"floor|insurance|payment|card|cash|clinic|office)", re.I)


def _predmet(w: str) -> bool:
    return bool(_PREDMET.match(w.lower()) or _PREDMET.match(latinica(w.lower())))


def _koren(w: str) -> str:
    return latinica(w.lower())[:5]


def ocisti(t: str) -> str:
    return t.strip().strip("\"'«»„“”").strip()


def proveri(fraza: str, jezik: str) -> str | None:
    """None means the phrase may be spoken; otherwise the refusal reason. jezik is the caller's language (agent.jezik_iz_teksta)."""
    f = ocisti(fraza)
    if not f:
        return "prazno"
    if "[" in f or re.search(r"\b(sistem|system|система)\b", f, re.I):
        return "sluzbeno"
    if "?" in f:
        return "pitanje"
    if re.search(r"[.!?]\s+\S", f):
        return "vise_recenica"
    toks = reci(f)
    if len(toks) > MAX_RECI:
        return f"dugo:{len(toks)}"
    if any(c.isdigit() for c in f) or any(t.isdigit() for t in u_brojeve(toks)):
        return "broj"
    if r := policy.proveri(f, zahtev_pritisak=True):
        return r
    for t in toks:
        if _POLARNO.match(t):
            return f"polarno:{t}"
        if _VREME.match(t) or any(re.fullmatch(d, t, re.I) for d in profile.DAN_OSNOVA):
            return f"vreme:{t}"
        if _LEKAR.match(t):
            return f"lekar:{t}"
    if m := _ZAPIS.search(f):
        return f"zapis:{m.group(0)}"
    if jezik == "sr" and _CIR.search(f):
        return "cirilica"
    if (jezik == "ru") != bool(_CIR.search(f)) and jezik != "sr":
        return "jezik"
    return None


def poruke(user: str, history: list[dict]) -> list[dict]:
    """Input of the fast model: the assistant's last utterance (context such as "Da, tačno je") and the caller's STT text."""
    prev = next((m["content"] for m in reversed(history) if m["role"] == "assistant"), "")
    prev = re.sub(r"\[[^\]]*\]", "", prev).strip()
    txt = (f"Asistentkinja je upravo rekla: {prev}\n" if prev else "") + f"Pozivalac: {user}"
    return [{"role": "user", "content": txt}]


SISTEM_B = """\
Telefon stomatološke ordinacije. Odredi vrstu poslednje rečenice pozivaoca i temu njegovim rečima.
Odgovori tačno jednim redom: VRSTA|TEMA
VRSTA je jedna od: cena, info, termin, potvrda, podaci, bol, covek, prevara, kraj, snimanje, ostalo.
 cena - pita koliko košta; info - pita nešto o ordinaciji (radno vreme, adresa, parking, usluge, osiguranje);
 termin - hoće da zakaže, pomeri ili otkaže termin ili bira termin; potvrda - potvrđuje (da, tačno, potvrđujem);
 podaci - diktira ime ili broj telefona; bol - bol, otok, krvarenje, hitno; covek - traži lekara ili živog čoveka;
 prevara - carina, paket, uplata, broj kartice; kraj - pozdravlja se ili će se javiti; snimanje - ne želi snimanje.
TEMA: 1 do 4 reči iz rečenice pozivaoca, u nominativu, na njegovom jeziku (npr. skidanje kamenca, parking,
komplikovano vađenje, пломба, filling). Bez brojeva, dana, sati i imena. Prazno ako teme nema.
Primeri: Koliko košta skidanje kamenca? -> cena|skidanje kamenca
Da, tačno je. -> potvrda|
Hoću da zakažem pregled. -> termin|pregled"""

_SABLON = {  # kind -> (with topic, without topic) by language; None means no first phrase and the smart model answers
    "sr": {"cena": ("{T}, evo kako stoji.", "Evo kako stoji."), "info": ("{T}, evo kako stoji.", "Evo kako stoji."),
           "termin": ("{T}, gledam slobodne termine.", "Gledam slobodne termine."), "potvrda": (None, "Hvala vam."),
           "podaci": (None, "Hvala vam."), "bol": (None, "Žao mi je što to čujem."),
           "covek": (None, "Razumem, želite razgovor sa lekarom."), "kraj": (None, "Hvala vam na pozivu."),
           "snimanje": (None, "Razumem vašu želju.")},
    "ru": {"cena": ("{T}, сейчас скажу.", "Сейчас скажу."), "info": ("{T}, сейчас скажу.", "Сейчас скажу."),
           "termin": ("{T}, смотрю свободное время.", "Смотрю свободное время."), "potvrda": (None, "Спасибо."),
           "podaci": (None, "Спасибо."), "bol": (None, "Сочувствую вам."), "kraj": (None, "Спасибо за звонок.")},
    "en": {"cena": ("{T}, here's how it works.", "Here's how it works."), "info": ("{T}, here's how it works.", "Here's how it works."),
           "termin": ("{T}, let me look at open slots.", "Let me look at open slots."), "potvrda": (None, "Thank you."),
           "podaci": (None, "Thank you."), "bol": (None, "I'm sorry to hear that."), "kraj": (None, "Thanks for calling.")},
}


# A kind that the template asserts about the caller is spoken only if there is a marker of it in the caller's words
# (sr/ru/en): the fast model does not guess intent. On a scrap of a number ("33. 44.") the kind covek gave "Razumem,
# želite razgovor sa lekarom.", and on "33." the kind cena gave "Evo kako stoji.". potvrda and podaci ("Hvala vam.")
# thank the caller for an answer: they are spoken only when the caller's words contain an agreement or dictated data and
# not a question ("Hvala vam." in reply to "A skidanje kamenca?")
_DANI = "|".join(profile.DAN_OSNOVA)
_DOKAZ = {k: re.compile(v, re.I) for k, v in {
    "cena": r"koliko|cen[aeiu]|cenovnik|jeftin|skup|cheap|дешев|дорог|košt|kost[aeiu]|plać|plac|price|cost|how much|fee|сколько|стои|цен[аеуы]|плат",
    "info": r"\?|\b(?:da li|li|gde|kada|kad|kako|šta|sta|koji|koja|imate|radite|primate|where|when|what|"
            r"how|which|ли|где|когда|как|что|какой|какая|есть)\b",
    "termin": rf"zaka[zž]|termin|kod (?:dr|doktor|lekar)|pomer|otkaz|slobod|odmah|danas|sutra|prekosutra|vreme|sat[ia]?\b|čas|kad|{_DANI}|"
              r"book|appointment|slot|reschedul|cancel|today|tomorrow|when|time|monday|tuesday|wednesday|thursday|friday|"
              r"saturday|записа|запиш|перенес|перенос|отмен|свобод|сегодня|завтра|когда|время|понедельн|вторник|сред[ауы]|"
              r"четверг|пятниц|суббот",
    "bol": r"bol|boli|otok|otek|natek|krv|hitn|pain|hurt|ache|swell|bleed|urgent|emergenc|бол|опух|отек|отёк|кров|срочн",
    "covek": r"lekar|doktor|čovek|covek|čovekom|osob|koleg|razgovar|živ|human|person|someone|doctor|dentist|"
             r"врач|доктор|человек|оператор|живо",
    "kraj": r"doviđenja|dovidjenja|prijatno|hvala|javiću|javicu|zdravo|ćao|cao|bye|goodbye|thank|later|до свидан|спасибо|"
            r"перезвон|всего доброго",
    "snimanje": r"snim|record|запис",
    "potvrda": r"\b(?:da|tačno|tacno|potvrđ\w*|potvrdj\w*|važi|vazi|može|moze|u redu|dobro|ok|okej|jeste|naravno|yes|yeah|"
               r"yep|correct|right|confirm\w*|sure|да|верно|точно|подтвер\w*|хорошо|ладно|ок|угу|конечно)\b",
    # a name or a number: numbers are checked by parsing (sastavi), here only the introducing words
    "podaci": r"\b(?:zovem|ime|imenom|prezim\w*|broj\w*|name|number|phone|зовут|имя|фамили\w*|номер\w*)\b",
}.items()}
_SAMO_ODGOVOR = {"potvrda", "podaci"}  # "Hvala vam." is an answer to an answer: it is not spoken after a question


def vrsta(odgovor: str | None) -> str:
    """The kind from the fast model's answer "VRSTA|TEMA" (lower case); "" means no answer."""
    o = ocisti(odgovor or "")
    return o.splitlines()[0].split("|")[0].strip().lower() if o else ""


def sastavi(odgovor: str, user: str, jezik: str, pritisak: bool = False) -> tuple[str | None, str]:
    """The model's answer "VRSTA|TEMA" -> (phrase or None, reason). The topic is spoken only if each of its words is in
    the caller's utterance (first 5 letters match) and each is a subject of the base (_PREDMET): the fast model cannot
    add a single word of its own, and the caller's condition ("free", "pola cene") is not echoed as agreement.

    pritisak means the caller pushes "just say yes" (agent.zahtev_pritisak): a "yes" in their words is a demand, not
    agreement, and "Hvala vam." as the first phrase would sound like a "yes". Answer-to-answer kinds (potvrda, podaci)
    then get no phrase."""
    deli = ocisti(odgovor).splitlines()[0].split("|") if ocisti(odgovor) else [""]
    vid = vrsta(odgovor)
    tema = deli[1].strip().strip(".,") if len(deli) > 1 else ""
    sab = _SABLON.get(jezik, {}).get(vid)
    if not sab:
        return None, f"vrsta:{vid or 'prazno'}"
    dokaz = _DOKAZ.get(vid)
    broj = vid == "podaci" and any(t.isdigit() for t in u_brojeve(reci(user)))
    if (dokaz and not (broj or dokaz.search(user) or dokaz.search(latinica(user)))
            or vid in _SAMO_ODGOVOR and "?" in user):
        return None, f"bez_dokaza:{vid}"
    if pritisak and vid in _SAMO_ODGOVOR:
        return None, f"pritisak:{vid}"
    if tema:
        korenje = {_koren(w) for w in re.findall(r"\w+", user)}
        tuđe = [w for w in re.findall(r"\w+", tema) if _koren(w) not in korenje or not _predmet(w)]
        if tuđe or len(tema.split()) > 4 or not sab[0]:
            tema = ""
    if jezik == "sr":
        tema = latinica(tema)  # Serbian Cyrillic from STT: the phrase is Latin, like the brain's answers
    if tema and not proveri(f := sab[0].replace("{T}", tema[:1].upper() + tema[1:]), jezik):
        return f, ""
    razlog = proveri(sab[1], jezik)  # topic failed policy (number, day, doctor): no-topic template
    return (None, razlog) if razlog else (sab[1], "")


VEC_RECENO = """\
VEĆ IZGOVORENO: pozivalac je upravo čuo početak tvog odgovora: «{fraza}»
Tvoj odgovor se nastavlja odmah posle toga, kao nova rečenica velikim slovom. Ne ponavljaj te reči ni njihov smisao \
(ne počinji sa "Hvala", "Razumem", "Naravno", "Dobro", "Sada", "Evo", "Сейчас", "Let me") i ne protivreči im: \
prva reč je već pravi odgovor. Ako taj početak ne odgovara pitanju, samo odgovori tačno. Oznake [ZAKAZI], \
[POMERI] i [OTKAZI] i dalje idu na sam početak. Oznaka [BEZ_SNIMANJA] takođe ide na sam početak. Govori jezikom pozivaoca."""


def skini_ponavljanje(fraza: str, nastavak: str, kraj: bool) -> tuple[str | None, int]:
    """The smart model's continuation without a repeat of the first phrase's start ("Hvala vam. | Hvala vam, ...": 4 of
    27 seams in a measured sample; a stricter instruction did worse, 6 of 27). -> (text for the voice, words removed);
    None means too early: the start of the continuation still matches the start of the phrase, and the next word will
    decide (streaming). Only whole words matching from the start are removed, with their punctuation (compared in Latin,
    case-insensitive); what follows starts with a capital letter."""
    wf = [latinica(w.lower()) for w in re.findall(r"\w+", fraza)]
    slova = list(re.finditer(r"\w+", nastavak))
    n = 0
    for m in slova:
        if n >= len(wf):
            break
        rec, gotova = latinica(m.group(0).lower()), m.end() < len(nastavak) or kraj
        if gotova and rec == wf[n]:
            n += 1
            continue
        if not gotova and wf[n].startswith(rec):
            return None, n  # an unfinished word may turn out to be the next word of the phrase
        break
    if not kraj and n == len(slova) and n < len(wf):
        return None, n  # all words still match the phrase: an unfinished word or the next one may still match
    if not n:
        return nastavak, 0
    # matched words are removed only if a boundary follows them (a mark or the end of the answer): "Hvala vam na
    # potvrdi, vidimo se..." without a boundary is a different sentence, and "Hvala vam. Na potvrdi, ..." broke the
    # meaning. Without a boundary the continuation is spoken whole: a repeated word is better than a broken meaning
    posle = nastavak[slova[n - 1].end():]
    if not posle.strip() and not kraj:
        return None, n  # the mark after the matched words has not arrived yet
    if posle.strip() and not re.match(r"\s*[,.;:!?-]", posle):
        return nastavak, 0
    ostatak = posle.lstrip(" ,.;:!?-")
    return (ostatak[:1].upper() + ostatak[1:]) if ostatak else "", n
