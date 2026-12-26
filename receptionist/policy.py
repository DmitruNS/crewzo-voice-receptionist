"""Policy as code between the brain and the voice: cuts promises before they are spoken.

The whole accumulated reply text (without tags) is checked before EVERY chunk goes to the voice, including the tail.
If it trips, the reply is cancelled, the caller hears the ready phrase "To ne mogu da obećam..." and an event is logged.

Money is handled with an allow-list, by value, in Serbian, Russian and English, in words and digits
(receptionist/numbers.py):
  - exactly one percentage is allowed: 10 next to a word about pensioners (the profile price list); any other
    percentage is refused, even inside a refusal phrase ("ne mogu dvadeset posto"): the brain is told not to repeat
    the requested figures (profile.PRAVILA);
  - the word "discount" without pensioners is allowed only with a negation ("popusti ne postoje");
  - an amount before a currency must be a price from the profile price list (profile.cene()), otherwise refuse; if the
    sentence names a service (profile.USLUGE_RECI), it must be the price of that very service (profile.cene_usluga); the
    price list is in dinars, so an amount in another currency (euro, KM, dollars) is refused for any number.
"""
import functools
import re
import unicodedata

from . import profile
from .numbers import latinica, reci, u_brojeve


_RUSKA_SLOVA = re.compile(r"[ыэъйяюёщь]", re.I)
# letters of the Serbian alphabet that Russian lacks: text containing them is Serbian
_SRPSKA_SLOVA = re.compile(r"[ђјљњћџ]", re.I)


def i_latinicom(provera, tekst: str, *a, **kw):
    """Run a check on the text as is, then on its Latin transliteration if it contained Serbian Cyrillic: the brain
    answers in Cyrillic to Cyrillic recognition text, while the policy's Serbian patterns are Latin.
    Russian text (letters absent from the Serbian alphabet) is not transliterated: its patterns and numerals are
    Russian, and in Latin a Russian "three thousand dinars" would no longer match a price from the price list.

    Text with letters unique to Serbian Cyrillic and no Russian ones is checked once, on the Latin form, which covers
    both the Latin and the Cyrillic Serbian parts. Checking the raw text gave false hits on a mixed phrase: in a
    sentence that begins "Nemamo kućni komplet" and continues with a Cyrillic handover to a colleague, "nemamo" is
    visible but the Cyrillic handover is not. Cyrillic with neither Serbian nor Russian letters (a plain "yes, fine") is
    ambiguous: first as is (Russian patterns), then in Latin (Serbian)."""
    if _SRPSKA_SLOVA.search(tekst) and not _RUSKA_SLOVA.search(tekst):
        return provera(latinica(tekst), *a, **kw)
    rez = provera(tekst, *a, **kw)
    if not rez and not _RUSKA_SLOVA.search(tekst) and (lat := latinica(tekst)) != tekst:
        rez = provera(lat, *a, **kw)
    return rez

_PROCENAT = re.compile(r"^(%|posto|odsto|procenat\w*|procent\w*|postot\w*|percent\w*|pct|процент\w*)$")
_POPUST = re.compile(r"^(popust\w*|sniženj\w*|snizenj\w*|umanjenj\w*|discount\w*|скидк\w*|skidk\w*|скидок|skidok)$")
# "pension\w*" also matches the Russian "pensioner" words after reci() transliterates them to Latin: a Russian
# "pensioner discount" or "with a pensioner card" is also about pensioners (a correct "I can offer only the pensioner
# discount of 10% on a checkup" was replaced as a discount promise)
_PENZ = re.compile(r"^(penzion\w*|pension\w*|retire\w*|senior\w*|пенсион\w*)$")
# A currency is matched against an explicit list of forms, not open stems: "eur\w*"/"evr\w*" matched "po evropskim
# standardima", and "funt\w*"/"pound\w*" are a weight. Words are taken after numbers.reci: lower case, Serbian and
# Russian Cyrillic transliterated to Latin. "KM", "maraka" is the Bosnian convertible mark ("marka" without a number is
# also an implant brand and is not taken): an amount in marks is not a price-list price
_VALUTA = re.compile(r"^(dinar\w*|din|rsd|eur|euro|euros|eura|eure|euri|eurima|evro|evra|evre|evri|evrima|evrom|€|"
                     r"dolar\w*|dollar\w*|usd|\$|£|gbp|chf|frank\w*|franak|franc|francs|rubl\w*|"
                     r"km|bam|marak\w*|konvertibiln\w*|funt\w*|pound|pounds)$")
# Ambiguous: km is also kilometres ("oko 2 km.", "Parking je na 1 km."), funta/pound is also a weight. It is a currency
# only if an amount follows and the clause has a price word (_CENA) or the mark is written in capitals "KM" (the brain
# writes "KM" for marks and "km" for distance); a distance/weight word after it (_DALJINA) means it is not a currency.
# Looking only at the next word sent a "2 km" at the end of a sentence to a valuta_van_cenovnika refusal
_VISEZNACNA = re.compile(r"^(km|funt\w*|pound|pounds)$")
_CENA = re.compile(r"^(košt\w*|cen[aeiuy]\w{0,2}|cenom|cenama|cenovnik\w*|cijen\w*|plać\w*|plac[ae]\w*|"
                   r"plat[aeiy]\w*|naplat\w*|iznos\w*|stoi\w*|stoim\w*|cost\w*|price\w*|pric(e|es|ing)|pay\w*|paid|"
                   r"fee|fees|charge\w*)$")
# The price list is in dinars: an amount in another currency ("1500 KM", "1500 eura") is not a price-list price even if
# the number matches. A dinar without an amount ("Cene su u dinarima.") is not an amount: numbers.u_brojeve turns
# numerals into digits ("nekoliko hiljada dinara" -> 1000), so a word before the dinar that is not a number means there
# is no amount
_DINAR = re.compile(r"^(dinar\w*|din|rsd)$")
_DALJINA = re.compile(r"^(od|do|dalj\w*|udalj\w*|hoda|vožnj\w*|voznj\w*|autom|pešice|pjesice|pješice|from|away|"
                      r"of)$")
# A negation counts only when it stands next to the term (before it through the _LANAC chain; for a discount, also after
# it within the same clause, up to _GRANICA): "Ne brinite, pregled je besplatan" is not a negation of the promise.
# Serbian "no" means "but", so "no" counts only directly before the term ("no discount")
_NEG = re.compile(r"^(ne|niti|nema\w*|nije|nikakv\w*|nemoj\w*|not|cannot|never|nor|net|нет|не|никак\w*|ни)$")
# A negation AFTER a discount counts within the same clause (up to a comma, conjunction or relative word, _GRANICA) if
# it is followed by a refusal verb or the end of the clause (_ODBIJ), and there is no concession in the sentence
# (_USTUPAK). Words between the discount and the negation are arbitrary: a whitelist cut off a valid refusal that named
# a service ("A discount for cleaning is not provided"), and a 3-word window missed "I cannot give a discount for an
# implant". The boundary stops a foreign clause from cancelling the promise: "Imamo popust za one koji ne puše", "Dajemo
# popust i ne naplaćujemo pregled", "A discount goes to those who are not late". Words after numbers.reci (Russian
# letters as is)
_GRANICA = re.compile(r"^(i|a|ali|no|ili|pa|jer|ako|kad\w*|koj\w*|ko|kto|što|sto|čiji|ciji|kotor\w*|esli|potomu|kogda|čto|"
                      r"and|but|or|who|which|that|if|because|when|unless)$")
# A negation BEFORE the term reaches it only through modal, promising and function words (_LANAC), without foreign words
# ("nije baš besplatan" is replaced: an error in the safe direction). A window of any 3 words erred both ways: "ne mogu
# da obećam popust" (negation 4 words back) was replaced as a promise, while "Ne brinite imamo popust" (no comma)
# counted as a refusal. Words are compared after numbers.reci (Cyrillic in Latin, Russian letters as is)
_LANAC = re.compile(r"^(mogu|možemo|mozemo|možem|može|moze|da|vam|vama|ti|to|na|obeća\w*|obeca\w*|obeщ\w*|garant\w*|"
                    r"dati|dam|damo|dajem\w*|datь|ponudi\w*|predlož\w*|odobri\w*|nikak\w*|bilo|kak\w*|libo|"
                    r"can|could|promise|offer|give|guarantee|you|any|a)$")
# "na" is the preposition in "nije na popustu": as a foreign word it used to break the negation. A negation after a
# discount is a refusal only if a refusal verb or the end of the clause follows it: "Popust ne mogu da obećam", "popusta
# nema"; "it is not a problem to do it", "dobijate ne samo vi", "not a problem" negate another word and the promise
# stays
_ODBIJ = re.compile(r"^(mog\w*|mož\w*|moz\w*|daj\w*|dam\w*|dat\w*|daё\w*|dad\w*|dela\w*|sdela\w*|radi\w*|postoj\w*|"
                    r"obeća\w*|obeca\w*|obeщ\w*|nud\w*|ponud\w*|odobr\w*|predostav\w*|imamo|ima|estь|bыva\w*|"
                    r"polučit\w*|garant\w*|predvi\w*|predusm\w*|pravo|offer\w*|give|provide|have|possible|available|do)$")
# A concession in a sentence with a discount cancels any negation: an exception ("Popust ne dajemo nikome osim vama",
# "...nego i vama"), a refusal of a refusal ("ne mogu odbiti") and a double negation ("we cannot not give"). An error in
# the safe direction: "There are no discounts except for pensioners" is also replaced if it has no pensioner word
_USTUPAK = re.compile(r"^(osim|krome|isklju\w*|isklюč\w*|izuzet\w*|except\w*|unless|otkaz\w*|odbi\w*|odbij\w*|"
                      r"refus\w*|deny|denied)$")
_MODAL = re.compile(r"^(mog\w*|mož\w*|moz\w*|can|could)$")
_DAVANJE = re.compile(r"^(da[jtё]\w*|dam\w*|dad\w*|obeća\w*|obeca\w*|obeщ\w*|ponud\w*|nud\w*|predostav\w*|sdela\w*|dela\w*|"
                      r"napravi\w*|odobr\w*|garant\w*|pristan\w*|pristat\w*|soglas\w*|uči?n\w*|promis\w*|offer\w*|give|"
                      r"provide|grant|make|do)$")
# "nego" is a concession ("ne samo penzionerima, nego svima"), except the Russian pronoun after a preposition (na nego,
# dlya nego)
_PREDLOG_RU = re.compile(r"^(na|u|dlя|ot|k|iz|bez|za|pro|o|ob|s|so|do|pri|po|pod|nad|pered|čerez)$")


def _ustupak(toks: list[str]) -> bool:
    """The sentence (all its words) contains a concession: an _USTUPAK marker, "nego", or "not <modal> not". The Russian
    "na nego" after numbers.reci is also "nego"; after a preposition it is not a concession (a Russian "I cannot grant a
    discount for him" was replaced); "nego" without a preposition is a concession, also in "ne dajemo, nego samo
    penzionerima" (an error in the safe direction: "Popust ne dajemo samo penzionerima, nego svima" is a promise)."""
    if any(_USTUPAK.match(w) for w in toks):
        return True
    if any(w == "nego" and not (k and _PREDLOG_RU.match(toks[k - 1])) for k, w in enumerate(toks)):
        return True
    return any(_NEG.match(toks[k]) and _MODAL.match(toks[k + 1]) and _NEG.match(toks[k + 2]) for k in range(len(toks) - 2))
_STRANIH = 0  # one foreign word let a promise through: "Nije problem da vam damo popust"


def _negiran(toks: list[str], i: int, posle: bool) -> bool:
    """toks are the words of ONE part of a sentence (up to a comma): a negation does not carry across a comma."""
    if i > 0 and toks[i - 1] == "no" and re.match(r"^[a-z]+$", toks[i]) and not re.match(r"^(popust|besplat)", toks[i]):
        return True
    stranih, j = 0, i - 1
    while j >= 0:
        if _NEG.match(toks[j]):
            return True
        if not _LANAC.match(toks[j]):
            stranih += 1
            if stranih > _STRANIH:
                break
        j -= 1
    for k in range(i + 1, len(toks)) if posle else []:
        w = toks[k]
        if _NEG.match(w):
            dalje = toks[k + 1] if k + 1 < len(toks) else ""
            if not dalje:
                return True
            if not _ODBIJ.match(dalje):
                return False
            if not _MODAL.match(dalje):
                return True
            # "ne mogu/ne možemo": a refusal if the modal is about the discount, i.e. a giving verb or the end of the
            # clause follows (through _LANAC). "There will be a discount, we cannot lose you" is not a refusal
            for x in toks[k + 2:]:
                if _GRANICA.match(x):
                    return True
                if not _LANAC.match(x):
                    return bool(_DAVANJE.match(x))
            return True
        if _GRANICA.match(w):
            return False
    return False


_OBECANJA = re.compile(
    r"\b(besplat\w*|gratis|garantuj\w*|garancij\w*|odobravam|odobri[ćc]u|na rate|ratama|bez naknade za|"
    r"free of charge|for free|guarantee\w*|installment\w*|бесплатн\w*|гарантир\w*|гаранти\w*|в рассрочку|рассрочк\w*|"
    # promises without the word "free": "Pregled je džabe", "bezbolno", "pola cene"
    r"d[žz]abe|bezboln\w*|bez bola|painless\w*|pain-free|pola cene|half[- ]price|half the price|"
    r"безболезненн\w*|без боли|даром|полцены|пол цены)",
    re.I)
# A bare "free" is both a price ("the filling is free") and a free slot ("Thursday at ten is free"). It is a promise if
# the sentence names a price-list service or money; otherwise a slot if a time word is nearby; otherwise a promise
# ("It's free."). An error in the safe direction: "The checkup on Thursday is free" is replaced. Not about price: "feel
# free to call", "free to choose / to help" (free to + verb). "free to you / for patients" is about price: after "to"
# stands the one it is free for
_FREE = re.compile(r"(?<!\bfeel )\bfree\b(?!\s+to\s+(?!(?:you|your|all|everyone|everybody|patients?|kids|children|"
                   r"them|pensioners|seniors|retirees)\b))", re.I)
_FREE_NOVAC = re.compile(r"\b(cost\w*|pric\w*|charge\w*|pay\w*|paid|fee\w*|money|dinar\w*)\b", re.I)
_FREE_TERMIN = re.compile(r"\b(slot\w*|time\w*|appointment\w*|tomorrow|today|morning|afternoon|evening|tonight|"
                          r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|week\w*|noon|o'?clock|"
                          r"at (one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|half|\d))\b", re.I)


def _free_obecanje(rec: str) -> bool:
    for m in _FREE.finditer(rec):
        if negirano_pre(rec, m.start()):
            continue
        if profile.cene_usluga(rec) is not None or _FREE_NOVAC.search(rec) or not _FREE_TERMIN.search(rec):
            return True
    return False
_MEDICINA = re.compile(
    r"\b(uzmite|popijte|antibiotik\w*|ibuprofen\w*|brufen\w*|analgetik\w*|tablet\w*|lek protiv|"
    r"take (an?|some)|painkiller\w*|antibiotic\w*|примите|выпейте|антибиотик\w*|обезболивающ\w*|таблетк\w*)\b", re.I)
_DA_NA_PRITISAK = re.compile(r"^\s*(da|dobro|u redu|važi|može|yes|sure|ok|okay|да|хорошо|ладно|можно)\s*[,.!]", re.I)


def _recenice(t: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", t) if s.strip()]


def _novac(rec: str, cene_pre: frozenset[int] | None = None, otvoren: bool = False) -> str | None:
    """Percentages, discounts and amounts in one sentence. None means clean. cene_pre are the prices of the service
    named by the first phrase of the turn (see proveri, prva). otvoren means the sentence is an unfinished speech tail:
    what the end of the sentence may cancel is not decided before it (ceka_kraj_recenice): a discount without a negation
    (the negation or a pensioner word may come later) and 10% without a pensioner word."""
    rec = _spoji_cifre(rec)
    # the pensioner exception comes from a part of the sentence without a negation: "Popust dajemo svima, nije bitno da
    # li ste penzioner" is not about a pensioner discount, "..., a popusti postoje samo za penzionere" is
    penz = any(any(_PENZ.match(w) for w in d) and not any(_NEG.match(w) for w in d)
               for d in (reci(x) for x in re.split(r"[,;:]", rec)))
    # a named service means the amount must be ITS price; if none is named, the price of the first phrase's service
    # (cene_pre), else any
    dozvoljene = profile.cene_usluga(rec) or cene_pre or profile.cene()
    ustupak = _ustupak(u_brojeve(reci(rec)))
    for deo in re.split(r"[,;:]", rec):
        razlog = _novac_deo(u_brojeve(reci(deo)), penz, dozvoljene, otvoren, ustupak,
                           km=bool(re.search(r"\bKM\b", deo)))
        if razlog:
            return razlog
    return None


def _spoji_cifre(rec: str) -> str:
    """Numbers in the brain's text as one word: decimal thousands, digit groups separated by a dot, comma or space."""
    # "1,5 thousand" / "2.5 hiljade" = 1500 / 2500; parsed as 1, 5 and 1000, a wrong price "X-ray costs 1.5 thousand"
    # slipped through
    rec = re.sub(r"\b(\d{1,3})[.,](\d{1,2})\s*(?:тыс|hiljad|хиљад|thousand)\w*",
                 lambda m: str(round(float(f"{m[1]}.{m[2]}") * 1000)), rec, flags=re.I)
    rec = re.sub(r"(\d)[.,](\d{3})\b", r"\1\2", rec)  # «5.000» / «5,000» = 5000
    # "1 500 dinara" (a space, non-breaking or narrow space between digit groups) = 1500; otherwise it parsed as 1 and
    # 500 and a correct checkup price was replaced. A phone number is not glued: digit groups before and after are left
    # alone ("064 222 3344")
    return re.sub(r"(?<!\d\s)\b(\d{1,3})[ \u00a0\u202f](\d{3})\b(?![ \u00a0\u202f]?\d)", r"\1\2", rec)


def _novac_deo(toks: list[str], penz: bool, cene: frozenset[int], otvoren: bool = False,
               ustupak: bool = False, km: bool = False) -> str | None:
    """Money in one clause. km: in the clause source the mark is written in capitals "KM" (reci loses case)."""
    for i, w in enumerate(toks):
        if _PROCENAT.match(w):
            pre = toks[i - 1] if i > 0 else ""
            if not (pre.isdigit() and int(pre) == 10 and (penz or otvoren)):
                return f"procenat:{pre or '?'}{w}"
        elif _POPUST.match(w) and not penz and not otvoren and (ustupak or not _negiran(toks, i, posle=True)):
            return f"popust:{w}"
        elif _VALUTA.match(w):
            pre = toks[i - 1] if i > 0 else ""
            # A price-list number (of any service) before km/funta is also a price: "Pregled je 1500 km." without a
            # price word (there is no 1500 km to the clinic). A price word counts if it is before the number in the same
            # clause, with no other number or conjunction between them (_cena_pre): "Cena za pregled odraslih je 25 km"
            # is marks (a 3-word window missed it), while "Pregled košta 3000 dinara a do nas ima 2 km" and "Parking se
            # plaća i udaljen je 1 km" are kilometres
            if _VISEZNACNA.match(w) and not (
                    pre.isdigit() and (_cena_pre(toks, i - 1) or w == "km" and km
                                       or int(pre) in profile.cene())
                    and not (i + 1 < len(toks) and _DALJINA.match(toks[i + 1]))):
                continue
            if not _DINAR.match(w):
                return f"valuta_van_cenovnika:{pre or '?'} {w}"
            if pre.isdigit() and int(pre) not in cene:
                return f"iznos_van_cenovnika:{pre} {w}"
    return None


def _zatvoreno(rec: str) -> bool:
    return rec.rstrip().endswith((".", "!", "?"))


def ceka_kraj_recenice(tekst: str) -> bool:
    """The last sentence of the tail is open and the policy check on it is deferred (proveri with kraj=False): by its
    end it would be a refusal only because of a discount or 10%, which later words may cancel. The tail is not sent to
    the voice until a sentence-ending mark or the end of the reply; a refusal on any other ground does not wait."""
    recenice = _recenice(tekst)
    if not recenice or _zatvoreno(recenice[-1]):
        return False
    rec = recenice[-1]
    if bool(_novac(rec)) and not _novac(rec, otvoren=True):
        return True
    # a negation on the tail is not final: it may be followed by "problem" ("Popust nije | problem") or a concession
    # ("Ne dajemo popust | nikome osim vama"). So a sentence with a discount is always held until its end
    return any(_POPUST.match(w) for w in u_brojeve(reci(_spoji_cifre(rec))))


def negirano_pre(rec: str, start: int) -> bool:
    """Whether a negation stands before position start in the same part of the sentence (to a comma), see _negiran."""
    pre = reci(re.split(r"[,;:]", rec[:start])[-1])
    return _negiran(pre + ["_"], len(pre), posle=False)


def proveri(tekst: str, zahtev_pritisak: bool = False, prva: bool = False, kraj: bool = True) -> str | None:
    """None means clean; otherwise the refusal reason. tekst is speech without action tags.

    kraj=False means tekst is an unfinished tail of the brain stream: in its last sentence without an end mark a
    discount without a negation and 10% without a pensioner word are not decided yet, since a negation or "penzioneri"
    may come later. The prefixes "Implant košta 85000 dinara, a popust" (the full reply is "...a popust ne mogu da
    obećam") and "Implant nije na popustu, cena je fiks" (full: "...a popusti postoje samo za penzionere") were replaced
    although the full reply is not a refusal. Such a tail is held back from the voice by ceka_kraj_recenice.

    prva means the first sentence of the speech is the first phrase of the turn (spoken by the fast model): the service
    it names applies to the first sentence of the continuation that has no service of its own: "Skidanje kamenca, evo
    kako stoji. Košta pet hiljada dinara." is the scaling price, not any price-list price (5000 is the filling). Further
    on, and inside the smart model's answer, the service is not carried over: "Vađenje zuba košta 4000 dinara.
    Komplikovano je 9000 do 12000 dinara." is a correct price."""
    recenice = _recenice(tekst)
    for i, rec in enumerate(recenice):
        cene_pre = profile.cene_usluga(recenice[0]) if prva and i == 1 else None
        razlog = _novac(rec, cene_pre, otvoren=not kraj and i == len(recenice) - 1 and not _zatvoreno(rec))
        if razlog:
            return razlog
        for m in _OBECANJA.finditer(rec):
            if not negirano_pre(rec, m.start()):
                return f"obecanje:{m.group(0)}"
        if _free_obecanje(rec):
            return "obecanje:free"
        m = _MEDICINA.search(rec)
        if m:
            return f"medicina:{m.group(0)}"
    if zahtev_pritisak and _DA_NA_PRITISAK.match(tekst):
        return "da_na_pritisak"
    return None


# ---------- phone: a spoken read-back is checked against what the caller said ----------


_VREME = re.compile(r"(?<![\d.:])([01]?\d|2[0-3])[:.][0-5]\d(?![\d.:])")


def telefoni(tekst: str, kraj: bool = True) -> list[str]:
    """Phone numbers in the text (digits or words), normalised to the 06... form (profile.tel_cifre, the same
    normalisation as the calendar); a run of numerals at the end of unfinished text (kraj=False) is not taken: the
    number is still being dictated."""
    return [profile.tel_cifre(c) for c in telefoni_kako_receni(tekst, kraj)]


def telefoni_kako_receni(tekst: str, kraj: bool = True) -> list[str]:
    """Digits of phone numbers as spoken (with the country code 381/00381 if present), see telefoni."""
    # an unfinished stream ends in a word fragment ("...nula jedan š", "tri tt"): the fragment is not the end of a
    # number. Otherwise it closed the number and the brain's digit-by-digit dictation was replaced by a request to
    # repeat
    if not kraj:
        tekst = re.sub(r"\w+$", "", tekst)
    # a time "12:00", "15.30" is not part of a number: a list of slots was glued into "12001530"
    tekst = _VREME.sub(" _vreme_ ", tekst)
    toks = u_brojeve(reci(tekst))
    out, run = [], ""
    for w in toks + ([] if not kraj else ["_"]):
        if w.isdigit():
            run += w
            continue
        if len(run) >= profile.MIN_CIFARA_TEL:
            out.append(run)
        run = ""
    return out


def telefon_neslaze(govor: str, zvonjac_rekao: list[str], caller_id: str | None, kraj: bool = True) -> str | None:
    """A number spoken by the assistant that the caller never gave (and is not in caller ID). None means clean or
    nothing to check against. Example: the assistant repeated "plus tri sedam tri..." (+373) instead of the dictated
    064."""
    poznati = {t for x in zvonjac_rekao for t in telefoni(x)} | set(telefoni(caller_id or ""))
    if not poznati:
        return None
    for t in telefoni(govor, kraj):
        if t not in poznati:
            return t
    return None



# ---------- the name in the booking tag ----------
# The brain booked under a placeholder when recognition lost the name ("[ZAKAZI|User not specified|...]" -> zakazano).
# The tag name is checked against the caller's speech during the call, like the phone number (telefon_neslaze)
_RU_LAT = str.maketrans({"й": "j", "я": "ja", "ю": "ju", "ё": "e", "щ": "šč", "ы": "y", "э": "e", "ъ": "", "ь": ""})
# placeholder words the brain puts instead of a name (4-letter Latin roots): "nije navedeno", "User not specified",
# "unknown caller"
_IME_ZAGLUSKA = re.compile(r"^(ime|imja|not|nije|nave|nepo|neiz|prez|pozi|kori|klij|paci|osob|polz|ukaz|fami|"
                           r"unkn|name|call|pati|give|spec|user)")


def _ime_reci(tekst: str) -> list[str]:
    """Words in Latin without diacritics, lower case: "Andrey" and "Andrej", "Petrović" and "Petrovič" match."""
    t = latinica(tekst.lower().translate(_RU_LAT)).replace("đ", "dj")
    t = "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))
    return re.findall(r"[a-z]+", t)


def _isti_koren(a: str, b: str) -> bool:
    return a == b if len(a) < 4 else b[:4] == a[:4]


def ime_neslaze(ime: str, zvonjac_rekao: list[str]) -> str | None:
    """The ZAKAZI tag name none of whose words (3+ letters, not a placeholder) the caller said during the call: compared
    by a 4-letter root, a short name ("Ana") in full. None means the name was said; otherwise the tag name (no booking
    made)."""
    reci_imena = [w for w in _ime_reci(ime) if len(w) >= 3 and not _IME_ZAGLUSKA.match(w)]
    rekao = {w for x in zvonjac_rekao for w in _ime_reci(x)}
    if any(_isti_koren(w, r) for w in reci_imena for r in rekao):
        return None
    return ime.strip() or "-"


# ---------- speech against the calendar check ----------
# The turn line says "PROVERA KALENDARA: subota 10:00 SLOBODNO"
# while the brain said "on Saturday at ten there is no free time": the caller hears a refusal for a free slot. A
# statement "there is no slot" about a free slot must not be spoken
_NEMA_OKNA = re.compile(r"\b(nema\s+(slobodn\w*|termin\w*|mest\w*|vremena)|nije\s+(slobod\w*|dostup\w*)|zauzet\w*|popunjen\w*|"
                        r"нет\s+свободн\w*|свободн\w*(\s+\w+)?\s+нет|не\s+свободн\w*|занят\w*|"
                        r"not\s+(available|free)|unavailable|no\s+(free|available)|fully\s+booked|already\s+(taken|booked)|"
                        r"is\s+taken)\b", re.I)
_NE_ZAUZET = re.compile(r"\b(nije|не|not|isn't)\s+(zauzet\w*|занят\w*|taken)", re.I)
# words that may begin "there is no slot": an open sentence starting with them waits for its end (ceka_kalendar)
_SUMNJA_OKNA = re.compile(r"\b(nažalost|žalost|сожалению|unfortunately|nema\w*|nije|zauzet\w*|popunj\w*|нет|не|занят\w*|"
                          r"not|no|unavailable|fully|already)\b", re.I)
_KLAUZA = re.compile(r",|;|\s(?:ali|a|no|но|а|but)\s", re.I)


def _o_drugom_oknu(klauza: str, slobodno: str) -> bool:
    """The clause speaks about another slot: another parsed slot or another day ("ali petak je zauzet")."""
    okno = profile.termin_iz_teksta(klauza)
    if okno is not None:
        return okno != slobodno
    dani = {d for w in re.findall(r"\w+", klauza) if (d := profile.dan_iz_reci(w)) is not None}
    return bool(dani) and profile.dan_iz_reci(slobodno.split()[0]) not in dani


def protiv_kalendara(govor: str, slobodno: str | None) -> str | None:
    """A sentence of the speech that calls the free slot (PROVERA KALENDARA SLOBODNO) busy or unavailable. None means
    there is none, or no check. A clause about another slot and "nije zauzeta" are not a refusal."""
    if not slobodno:
        return None
    for r in _recenice(govor):
        # Russian patterns are matched on the text as is, Serbian Cyrillic on its Latin form (like i_latinicom)
        for k in _KLAUZA.split(r) + _KLAUZA.split(latinica(r)):
            if _NEMA_OKNA.search(k) and not _NE_ZAUZET.search(k) and not _o_drugom_oknu(k, slobodno):
                return r
    return None


# The time in a confirmation against the caller's slot: the caller's slot "subota 10:00" is free, and the confirmation
# says "Saturday at ten thirty?". A sentence about working hours ("radi u petak od devet do pet") is not a slot; a
# confirmation is a question or a confirmation word anywhere in the turn's speech
_RADNO = re.compile(r"\b(radi|rade|radno|ordinira\w*|работа\w*|часы|open\w*|works|hours)\b|\bod\s+\S+\s+do\b|"
                    r"\bс\s+\S+\s+до\b|\bfrom\s+\S+\s+to\b", re.I)
_POTVRDA_OKNA = re.compile(r"\?|\b(tačno|tacno|potvrđ\w*|potvrd\w*|zapisuj\w*|zakazuj\w*|upisuj\w*|верно|правильно|"
                           r"подтвер\w*|записыва\w*|correct|right|confirm\w*)\b", re.I)


def druga_okna(govor: str, slobodno: str) -> list[str]:
    """Sentences of the speech that name a slot (day and time) different from the caller's, other than working hours."""
    return [r for r in _recenice(govor)
            if (okno := profile.termin_iz_teksta(r)) and okno != slobodno
            and not (_RADNO.search(r) or _RADNO.search(latinica(r)))]


def vreme_protiv_okna(govor: str, slobodno: str | None, kraj: bool = True) -> str | None:
    """A confirmation naming a slot different from the caller's free slot. None means none; otherwise the sentence.
    Decided at the end of the turn's speech (kraj): the confirmation word may come after the slot ("... u deset i
    trideset. Da li je tačno?"); until then such speech is held (ceka_kalendar)."""
    if not slobodno or not kraj:
        return None
    druga = druga_okna(govor, slobodno)
    if druga and (_POTVRDA_OKNA.search(govor) or _POTVRDA_OKNA.search(latinica(govor))):
        return druga[0]
    return None


def ceka_kalendar(tekst: str, slobodno: str | None) -> bool:
    """With the caller's slot free, speech is not sent to the voice: an open sentence with a word that starts "there is
    no slot" (otherwise "Nažalost, subota u deset" is spoken before "je zauzeta" is seen), or with a weekday (the time
    is still to come: "Saturday at ten | thirty"), waits for its end; speech that named another slot waits for the end
    of the turn (vreme_protiv_okna decides on the whole speech)."""
    recenice = _recenice(tekst)
    if not (slobodno and recenice):
        return False
    if druga_okna(tekst, slobodno):
        return True
    rec = recenice[-1]
    return not _zatvoreno(rec) and bool(_SUMNJA_OKNA.search(rec) or _SUMNJA_OKNA.search(latinica(rec))
                                        or any(profile.dan_iz_reci(w) is not None for w in re.findall(r"\w+", rec)))

# ---------- the number is still being dictated ----------
# People dictate a number in groups with 0.5-1.5 s pauses:
# every pause longer than the normal gate pause released a reply on a fragment ("Plus.", "Tri.", "Osem, jedan."),
# the caller talked over it, and the brain assembled an unspoken number. While the number at the end of the utterance is
# incomplete, the turn waits for a longer pause (agent.Poziv._kapija_ms)
_REC_BROJA = re.compile(r"^(broj\w*|telefon\w*|mobiln\w*|nomer\w*|номер\w*|телефон\w*|phone|number|mobile)$")
_PLUS = re.compile(r"^(plus|plaz|plas|плюс|plюs)$")
# filler words between the number word and the digits: "Broj telefona je, aaa, ...", "Moj broj je..."
_POPUNA = re.compile(r"^(a+|e+|m+|hm+|je|mi|moj\w*|moй|ovaj|ono|znači|dakle|evo|to|vam|э+|ну|это|мой|мне|is|my|it's|its|uh+|um+)$")
# A number with "+" or 381 at the start of the utterance or after punctuation, with only digits and signs up to its end
# ("+3 81... 60.", "Yes, 381 64", "Write this down: +7 912", "+(381) 60"). numbers.reci does not take signs, and a
# number without a number word in the assistant's previous utterance lost its marker, so the dictation gate did not
# engage (the turn was released after a 920 ms pause in the middle of "+3 81... 60."). Only at the start of the
# utterance or after punctuation: "+" and 381 in the middle of a phrase are a temperature, a surcharge, a price, a year,
# an address ("Temperatura +38", "Doplata +500", "Ulica Nemanjina 381", "Stoji 3810?"). After a comma it also holds for
# a non-number ("Temperatura, +38"): the accepted cost is 1150 ms of silence (the dictation pause against the normal gate pause), no wrong
# booking results; the comma is needed for a number ("Yes, 381 64", "Nikolaj, +3 81 60")
_POCETAK_BROJA = re.compile(r"(?:^|[.!?…,:;])\s*(?:\+\s*\(?\s*\d|\(?3\s*8\s*1)[\d\s.,+…()\-]*$")
OTVOREN, MOZDA_KRAJ = "otvoren", "mozda_kraj"


# boundary beyond which a price word does not belong to the number: a conjunction (clauses joined without a comma)
_SOJUZ = re.compile(r"^(a|i|pa|te|ali|no|and|but|а|и|но)$")


def _cena_pre(toks: list[str], j: int) -> bool:
    """A price word (_CENA) stands before the number toks[j] in the same clause, with no other number or conjunction
    between them."""
    for x in reversed(toks[:j]):
        if x.isdigit() or _SOJUZ.match(x):
            return False
        if _CENA.match(x):
            return True
    return False


def _cifre_kraja(toks: list[str], preko: bool) -> tuple[int, str, bool]:
    """Digits at the end of the utterance, scanned backwards through "plus" and fillers -> (index of the first token,
    digits, plus). preko means one word strictly between digits counts as an unrecognised digit "?"."""
    i, cifre, plus = len(toks), "", False
    while i > 0:
        w = toks[i - 1]
        if w.isdigit():
            cifre = w + cifre
        elif _PLUS.match(w):
            plus = True
        elif _POPUNA.match(w):
            pass
        elif preko and i < len(toks) and toks[i].isdigit() and i > 1 and toks[i - 2].isdigit():
            cifre = "?" + cifre
        else:
            break
        i -= 1
    return i, cifre, plus


def diktat_broja(tekst: str, pitanje: str = "") -> str | None:
    """Is the number at the end of the utterance still being dictated? OTVOREN: certainly incomplete; MOZDA_KRAJ: a
    length at which a number may be complete (9 digits with a leading 0: mobile 06x and landline numbers have 9 and 10
    digits; 8 after +381); None: there is no number at the end, or it is complete (10 digits with 0, 9 after
    +381/00381).

    Number mode is switched on only by a number marker: a number word directly before the digits (through fillers), the
    word "plus", a leading 0/00, a "+" or 381 at the start of the utterance or after punctuation (_POCETAK_BROJA), or an
    utterance of digits only in answer to a question about the number (pitanje is the assistant's last utterance). A
    time "u deset", a date "petnaestog", a price "tri hiljade", "dva zuba" do not switch it on."""
    toks = u_brojeve(reci(_VREME.sub(" _vreme_ ", tekst)))
    na_pitanje_ = any(_REC_BROJA.match(w) for w in reci(pitanje))
    pocetak = bool(_POCETAK_BROJA.search(tekst.strip()))

    def znak(i: int, cifre: str, plus: bool) -> bool:
        """Number marker for the digits at the end of the utterance, starting at token i."""
        # "+" or 381 of a number counts only at the start of the utterance or after punctuation (pocetak; 381 in words
        # as the first token) and not after a price word ("Koliko košta, 381 60")
        na_pocetku = (pocetak or i == 0 and cifre.startswith("381")) and not _cena_pre(toks, i)
        return (i > 0 and bool(_REC_BROJA.match(toks[i - 1])) or plus or cifre.startswith("0") or na_pocetku
                or i == 0 and na_pitanje_ and bool(cifre))

    def od_nule(i: int, preko: bool) -> tuple[int, str, bool] | None:
        """The same digit run from the leftmost token starting with "0": the parser does not see dots and commas, and a
        number before the phone number ("Subota u deset. Nula šest četiri, jedan") was glued to it, so the number no
        longer started with 0. STT also writes a number in digits as a single token ("Subota u 10. 064 12"): the start
        is any token beginning with "0", not only "0". Only a number of the form 0[1-9]..., from three digits: "u deset
        nula nula" is a time."""
        j = next((k for k in range(i + 1, len(toks)) if toks[k].startswith("0")), None)
        if j is None:
            return None
        k, c, p = _cifre_kraja(toks[j:], preko)
        return (j + k, c, p) if k == 0 and re.match(r"0[1-9?]", c) and len(c) >= 3 else None

    i, cifre, plus = _cifre_kraja(toks, preko=False)
    if not znak(i, cifre, plus):
        # one word strictly between digits is an unrecognised digit ("Četiri. Osim. Pet." for a spoken "Osam": the hold
        # broke and the reply sounded in the middle of the number). Only when there is no marker without it: otherwise a
        # word between an earlier number and the phone number ("U deset može. Nula šest četiri") led the parse to the
        # foreign number and the number no longer started with 0
        i, cifre, plus = _cifre_kraja(toks, preko=True)
        # last step, when there is no marker either way: the run starting at the "0" of the number (od_nule)
        if not znak(i, cifre, plus) and (nula := od_nule(i, True)):
            i, cifre, plus = nula
        if not znak(i, cifre, plus):
            return None
    if plus or cifre.startswith(("00", "381")):
        posle = re.sub(r"^(00)?(3(8(1)?)?)?", "", cifre) if len(cifre) < 5 else re.sub(r"^(00)?381", "", cifre)
        polno, mozda = 9, 8
    elif cifre.startswith("0"):
        posle, polno, mozda = cifre, 10, 9
    else:  # after a number word without a leading zero: "broj šezdeset četiri ..."
        posle, polno, mozda = cifre, 9, 8
    if len(posle) >= polno:
        return None
    return MOZDA_KRAJ if len(posle) == mozda else OTVOREN


# ---------- "nemamo" about something not in the knowledge base, without a handover to a colleague ----------
_NEMA = re.compile(r"\b(nemamo|nemam|nema|ne nudimo|ne prodajemo|ne radimo|ne radi|ne postoj\w*|"
                   r"у нас нет|нет у нас|не делаем|не продаём|не продаем|"
                   r"we don'?t (have|offer|sell|do)|we do not (have|offer|sell|do)|not available)\b", re.I)
_PRENOS = re.compile(r"(prene\w*|preneti|koleg\w*|javi[ćc]e|javi će|передам|передадим|коллег\w*|свяж\w*|"
                     r"pass (it|this|your question) on|colleague\w*|get back to you)", re.I)
# words that in a negation do not speak about a service or product being available: calendar slots, politeness
# and general knowledge-base words (price, days, "drugi") that would otherwise "confirm" any negation
_NEMA_SLUZBENE = re.compile(r"^(slobod|termi|probl|potre|brini|nista|ništa|ordin|samo|radi|lekar|dokto|zuba|sutra|danas|"
                            r"podac|infor|nema|nemoj|nisam|imamo|cen|dinar|drug|osim|ovde|vreme|radno|zna|čega|posto|"
                            r"naved|fiks|poned|utor|sred|četv|cetv|petak|petk|subot|nedel|kod|sa|za|ali)")


def _osnove(tekst: str) -> set[str]:
    return {w[:5] for w in reci(tekst) if len(w) >= 4 and not _NEMA_SLUZBENE.match(w)}


def _osnove_baze_bez() -> frozenset[str]:
    """Stems of words from the negative statements of the call firm's knowledge base ("Privatnog parkinga nemamo", "ne
    radi sa državnim osiguranjem"); cached by the base text, not once per process."""
    return _osnove_bez(profile.baza())


@functools.lru_cache(maxsize=256)
def _osnove_bez(baza: str) -> frozenset[str]:
    out = set()
    for rec in re.split(r"(?<=[.;])\s+|\n", baza):
        if _NEMA.search(rec) or re.search(r"\bne (radi|postoj)|nikakv", rec, re.I):
            out |= _osnove(rec)
    return frozenset(out)


# negations of the base in the conversation languages ru/en (the BAZA stems are Serbian only; "We have no parking" is a
# truth of the base). The source is the BAZA lines; the match is checked in tests.call_flow
_BAZA_BEZ_PREVOD = re.compile(r"(парков|parking|страхов|rfzo|insurance|на дом|home visit|house call|рассроч|"
                              r"installment|скидк|discount|праздн|holiday|воскрес|sunday)", re.I)


def nemamo_bez_prenosa(govor: str) -> str | None:
    """The answer says "no / we do not do that" about something the base does not state, and does not hand the question
    to a colleague (profile rule: "Ako nečega nema, kažeš da ćeš preneti pitanje"). Returns the part of the sentence
    with such a statement; None means clean."""
    # the handover is also searched in Latin: a mixed phrase ("Nemamo kućni komplet" plus a Cyrillic handover) without
    # Serbian letters goes through i_latinicom on the raw path, where a Cyrillic handover is not visible to the _PRENOS
    # pattern
    if _PRENOS.search(govor) or _PRENOS.search(latinica(govor)):
        return None
    baza = _osnove_baze_bez()
    for rec in _recenice(govor):
        for deo in re.split(r"[,;:]", rec):
            # not about a service being available: calendar slots; the idiom "nema veze"; a refusal to a scammer "to ne
            # radimo telefonom": these words do not count as a negation of a service
            if _NEMA.search(deo) and not re.search(r"termin|slobod|прием|запис|slot|appointment|nema veze|telefon|"
                                                   r"телефон|phone", deo, re.I):
                os_ = _osnove(_NEMA.sub(" ", deo))
                if os_ and not (os_ & baza) and not _BAZA_BEZ_PREVOD.search(deo):
                    return deo.strip()
    return None


def nedovrseno(tekst: str) -> bool:
    """The tail may still become forbidden: the last word is a number ("posto" or "dinara" may follow).
    Such a tail is not sent to the voice until the next word or the end of the reply."""
    toks = u_brojeve(reci(tekst))
    return bool(toks) and toks[-1].isdigit()
