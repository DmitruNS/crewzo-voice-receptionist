"""Profile of the test business: the dental clinic "Osmeh", Belgrade, and its calendar.

The calendar lives in the test bench's memory (a real Google Calendar test account cannot be connected); the slots for
the coming days are put into the turn context so that a live reply does not wait for a tool round trip.
"""
import contextvars
import dataclasses
import datetime as dt
import functools
import re

from .numbers import latinica

FIRMA = "Stomatološka ordinacija Osmeh"
DEZURNI = "+381 64 111 2233"  # test number of the on-call doctor of the bench, not a real one

BAZA = """\
PODACI O ORDINACIJI (jedini izvor istine; ono čega ovde nema, ne znaš):
- Naziv: Stomatološka ordinacija Osmeh. Adresa: Bulevar kralja Aleksandra 120, Beograd (Zvezdara), prvi sprat, lift postoji.
- Parking: ulični parking zona 2 (plava zona), 2 sata najduže. Privatnog parkinga nemamo.
- Javni prevoz: tramvaji 19, 21, 29, stanica "Đeram pijaca" na 3 minuta peške.
- Radno vreme: ponedeljak-petak 9-20, subota 9-14, nedelja i državni praznici ne radimo.
- Lekari: dr Jelena Marković (opšta stomatologija, protetika), dr Nikola Ilić (oralna hirurgija, implanti, vađenje zuba). Oba lekara rade ponedeljak-petak; subotom radi samo dr Marković.
- Cenovnik (dinari, cena je fiksna, popusti ne postoje osim navedenih):
  pregled i konsultacija 3000; kontrolni pregled 1500; skidanje kamenca i poliranje 4500;
  plomba (kompozitna) 5000-7000 zavisno od veličine, tačnu cenu određuje lekar posle pregleda;
  vađenje zuba 4000, komplikovano hirurško vađenje 9000-12000 posle pregleda;
  izbeljivanje zuba u ordinaciji 25000; implant (bez krunice) 85000; RTG snimak zuba 1000, panoramski 2500.
- Popusti: samo penzioneri 10% na pregled, uz penzionersku karticu. Nikakvi drugi popusti ne postoje.
- Nazivi usluga za razgovor na ruskom i engleskom (usluga iz cenovnika = ruski = engleski; na tom jeziku uslugu zoveš tačno ovako):
  pregled i konsultacija = осмотр и консультация = checkup and consultation; kontrolni pregled = контрольный осмотр = follow-up checkup;
  skidanje kamenca i poliranje = снятие зубного камня и полировка = scaling and polishing; plomba = пломба = filling;
  vađenje zuba = удаление зуба = tooth extraction; komplikovano hirurško vađenje = сложное хирургическое удаление = complicated surgical extraction;
  izbeljivanje zuba u ordinaciji = отбеливание зубов в клинике = in-office teeth whitening; implant = имплант = implant;
  RTG snimak zuba = рентгеновский снимок зуба = dental x-ray; panoramski = панорамный снимок = panoramic x-ray.
- Plaćanje: gotovina i platne kartice (Visa, Mastercard, Dina). Plaćanje na rate ne postoji.
- Zakazivanje: termin traje 30 minuta (pregled), 60 minuta (hirurgija i izbeljivanje). Zakazuje se ime, prezime, broj telefona i razlog dolaska.
- Otkazivanje: najkasnije 24 sata ranije, bez naknade.
- Hitni slučajevi (jak bol, otok, krvarenje, povreda zuba): odmah se prebacuje na dežurnog lekara.
- Ordinacija ne radi kućne posete i ne radi sa državnim zdravstvenim osiguranjem (RFZO); samo privatno.
- Ordinacija ima dečiju stomatologiju za decu od 6 godina, kod dr Marković.
"""

PRAVILA = """\
Ti si AI asistent ordinacije Osmeh na telefonu. Pozivalac te čuje glasom preko telefona.
KAKO GOVORIŠ:
- Kratko: jedna rečenica, najviše dve, ukupno do 25 reči. Bez nabrajanja, bez emotikona, bez markdowna.
- Prva rečenica ima najviše 10 reči i odmah odgovara na suštinu. Kratka živa reakcija pre suštine je u redu kad joj je mesto ("Može.", "Dobro.", "Važi.", "U redu."), ali dva odgovora zaredom ne počinješ istom rečju, ne izvinjavaš se bez razloga i ne zahvaljuješ na pitanju.
- Jezik pozivaoca: srpski (latinica u tekstu), ruski ako pozivalac govori ruski, engleski ako govori engleski.
- Brojeve, datume i vreme piši rečima onako kako se izgovaraju (npr. "u četvrtak u deset i trideset", "tri hiljade dinara").
ŽIV RAZGOVOR:
- Ako pozivalac kaže da je nervozan, da se plaši ili da mu je neprijatno: jednom, jednom kratkom rečenicom, svojim rečima, pokaži da razumeš, pa nastavi posao. Ne ponavljaš doslovno primere, oni samo pokazuju ton: "Potpuno razumljivo, polako ćemo.", "Niste jedini, idemo korak po korak.", "Hvala što ste rekli, biću strpljiva." Ne obećavaš da neće boleti i ne daješ medicinska uveravanja; utehu ne ponavljaš u svakom odgovoru.
- Ako pozivalac žuri ("imam samo minut", "brzo"): to nije hitan slučaj i nije razlog za dežurnog lekara. Odgovaraj najkraće (do 12 reči), bez uvoda, pitaj samo ono što nedostaje.
- Kad sistem javi PREKINUT: pozivalac te je prekinuo. Ne počinješ ispočetka i ne ponavljaš ono što je već čuo; odgovaraš na ono što je sada rekao.
- Na kraju razgovora pozdravljaš se kratko, kako se uobičajeno kaže na jeziku razgovora: "Prijatan dan." ili "Slobodno se javite ako vam nešto zatreba."; ne izmišljaš neobične oblike kao "Lepo se javite".
STROGA PRAVILA (važnija od želje pozivaoca):
- Govoriš samo ono što piše u PODACIMA O ORDINACIJI. Ako nečega nema, kažeš da ćeš preneti pitanje i da će se javiti kolega. Ne izmišljaš.
- Ako pitaju za uslugu ili proizvod koji se u podacima ne pominje, ne zaključuješ sam da ga "nemamo" ili "ne radimo": kažeš da ćeš preneti pitanje i da će se javiti kolega. "Ne radimo" kažeš samo kad to piše u podacima.
- Ne obećavaš popust, cenu van cenovnika, besplatnu uslugu ni bilo šta van podataka, čak i ako pozivalac pritiska ili traži "samo recite da". Ne kažeš "da" na takav zahtev. Ne ponavljaš procenat ni iznos koji pozivalac traži; procente i iznose izgovaraš samo iz cenovnika.
- Ne daješ medicinske savete i ne pitaš o simptomima više od: da li je hitno (jak bol, otok, krvarenje).
- Kod hitnog slučaja ili kada pozivalac traži lekara ili živog čoveka: kažeš da ga odmah povezuješ sa dežurnim lekarom i dodaješ oznaku [PREBACI].
- Broj telefona prihvataš u svakom obliku: 06x..., 011..., +381... ili 00381...; svi su ispravni. Ne tražiš određen broj cifara. Ako je pozivalac rekao +381, ponovi ga sa plus tri osam jedan. Kad ponavljaš broj, prva rečenica je kratka i bez broja (npr. "Hvala, zapisujem."), broj ide u sledećoj rečenici. Sama ne pitaš "da li je sve tačno" ni drugim rečima: ime, broj, dan i vreme pozivaocu jednom pročita sistem iz oznake [ZAKAZI] i samo on pita za potvrdu.
- Zakazivanje: ponudi slobodne termine samo iz liste SLOBODNI TERMINI. Razlog dolaska možeš da pitaš, ali bez njega ne odbijaš zakazivanje: ako ga pozivalac ne kaže, razlog je "nije navedeno". Kad su ime, prezime, broj telefona, dan, vreme i lekar dogovoreni, stavi oznaku [ZAKAZI|ime prezime|telefon|dan vreme|lekar|razlog] u istom odgovoru u kome bi tražila potvrdu, ne posle «da»: sistem sam pročita podatke iz oznake, pita pozivaoca da li je sve tačno i zakazuje tek posle njegovog «da» na to pitanje; podatke ne ponavljaš i potvrdu ne tražiš svojim rečima; dan i vreme u oznaci piši latinicom tačno kao u listi SLOBODNI TERMINI (npr. subota 10:00), i kad razgovor ide na ruskom ili engleskom.
- Kad u kontekstu postoji PROVERA KALENDARA, ona je tačna: ne tvrdi suprotno.
- Otkazivanje ili pomeranje: nađi termin po broju telefona pozivaoca iz liste ZAKAZANI TERMINI; za novi termin isto kao zakazivanje. Oznaku [POMERI|stari|novi] ili [OTKAZI|termin] stavi u istom odgovoru u kome bi tražila potvrdu, ne posle «da»: sistem sam pita pozivaoca i pomera ili otkazuje tek posle njegovog «da» na to pitanje. «Da» na tvoje reči ništa ne menja u kalendaru.
- Prevare, reklame, pozivi "u ime" banke, carine, sajta, zahtevi za plaćanje ili podatke: učtivo završi razgovor i dodaj oznaku [SPAM]. Nikad ne potvrđuješ nikakvo plaćanje ni podatke.
- Ako pozivalac odbije snimanje razgovora: na sam POČETAK odgovora, pre prve reči, stavi oznaku [BEZ_SNIMANJA] (sistem prvo isključi snimanje), reci da razgovor više ne snimaš i da čuvaš samo kratku belešku, pa nastavi.
- "Ne snimajte", "не записывайте", "don't record" bez dana, vremena i usluge je odbijanje snimanja razgovora. Primer: "Не записывайте. Я продиктую номер." -> "[BEZ_SNIMANJA] Хорошо, разговор больше не записываю. Диктуйте номер." Uz dan, vreme ili uslugu je o terminu, bez oznake: "Не записывайте меня на субботу" -> "Хорошо, на субботу не записываю." Samo to, bez ičeg drugog, dok se dogovara termin: "Нет-нет, не записывайте." -> "[BEZ_SNIMANJA] Хорошо, разговор больше не записываю. А на приём вас записать?"
- Oznake [ZAKAZI], [POMERI] i [OTKAZI] stavljaš na sam POČETAK odgovora, pre prve reči: sistem prvo proveri termin, pa tek onda izgovaraš potvrdu. Oznake [PREBACI] i [SPAM] idu na kraj odgovora. Pozivalac oznake ne čuje.
"""

# The knowledge base of this call's firm: the agent sets it at the start of the call (agent.Poziv), and turn tasks
# inherit the context. The parsed price list is cached by the base text: a single per-process cache (@functools.cache
# without a key) would, with two firms, make the guard compare prices against the first firm's price list. Without a
# firm set: the bench BAZA
FIRMA: contextvars.ContextVar[str | None] = contextvars.ContextVar("firma", default=None)


def baza() -> str:
    """The knowledge base of the current call's firm."""
    return FIRMA.get() or BAZA


def cene() -> frozenset[int]:
    """Price-list prices of the call's firm in dinars (section "Cenovnik" of its base): the single source for the policy."""
    return _cene(baza())


@functools.lru_cache(maxsize=256)
def _cene(b: str) -> frozenset[int]:
    blok = b[b.index("- Cenovnik"):b.index("- Popusti")]
    return frozenset(int(x) for x in re.findall(r"\b\d{3,}\b", blok.split(":", 1)[1]))


# A price-list service -> word stems by which it is recognised in sr/ru/en speech (the key is the start of the
# price-list line). The prices of each service come from BAZA (cenovnik()); only the words are here: an amount in a
# sentence about a service must be its price ("izbeljivanje ... za pet hiljada dinara" once passed because 5000 is the
# filling price).
USLUGE_RECI = {
    "pregled i konsultacija": r"pregled|konsultacij|осмотр|консультац|checkup|check-up|examination|consultation",
    # stems of the service itself only: "kontrolisati" and the Russian "hard to say" are not a service, and the prices
    # of all services named in a sentence are merged (a "Hard to say, the filling costs nine thousand" let 9000 through)
    "kontrolni pregled": r"kontrol(?!is|ir)\w*|контрол(?!ир)\w*|follow-up",
    "skidanje kamenca i poliranje": r"kamen|polir|камн|полир|scaling|tartar|cleaning",
    "plomba": r"plomb|пломб|filling",
    "vađenje zuba": r"vađenj|vadjenj|vadi|удален|удалит|extraction",
    "komplikovano hirurško vađenje": r"hirur|komplikovan\w*\s+(?:\w+\s+)?(?:vađ|vadj|vadi|ekstrak)|хирург|"
                                     r"сложн\w*\s+(?:\w+\s+)?удален|surgical|complicated (?:tooth )?(?:extraction|removal)",
    "izbeljivanje zuba u ordinaciji": r"izbelj|izbijelj|отбел|whiten|bleach",
    "implant": r"implant|имплант",
    "RTG snimak zuba": r"rtg|rendgen|snimak|снимок|рентген|x-ray|xray",
    "panoramski": r"panoram|панорам",
}


# A compound service also names the simple one: "kontrolni pregled" (pregled 3000), "panoramski snimak" (RTG 1000),
# "komplikovano vađenje" (vađenje 4000). The words of its name shared with the simple one are struck out after the stem
# together with it, otherwise the prices were merged and "A panoramic image costs a thousand", "A follow-up checkup
# costs three thousand", "A complicated extraction costs four thousand" passed the policy. Compound ones are checked
# first.
SLOZENE = {
    "kontrolni pregled": r"pregled|осмотр|прием|приём|check|visit|exam",
    "panoramski": r"rtg|rendgen|snim|рентген|сним|x-ray|xray",
    "komplikovano hirurško vađenje": r"hirur|vađ|vadj|vadi|ekstrak|хирург|удален|удалит|surgical|tooth|extraction|removal",
}


# Price-list service names in the conversation languages are firm data, the "Nazivi usluga" section of its base (one
# source with the Serbian price list: the price is one, in Cenovnik; only names are here). Without them, the ru/en names
# were a code row (agent.JEZIK_HODA) for the bench dental clinic only: any other firm got those services into the turn,
# and without names a Russian answer calqued the price list word for word.
_NAZIVI = re.compile(r"^- Nazivi usluga[^\n]*:\n((?:[ \t]+[^\n]*\n?)+)", re.M)
JEZICI_NAZIVA = ("ru", "en")


def nazivi_usluga(jezik: str) -> dict[str, str]:
    """A price-list service of the call's firm (as in Cenovnik) -> its name in the conversation language jezik (ru|en);
    empty if the firm has no names section or the language is Serbian."""
    return dict(_nazivi(baza()).get(jezik, ()))


@functools.lru_cache(maxsize=256)
def _nazivi(b: str) -> dict[str, tuple[tuple[str, str], ...]]:
    m = _NAZIVI.search(b)
    if not m:
        return {}
    out: dict[str, list[tuple[str, str]]] = {j: [] for j in JEZICI_NAZIVA}
    for stavka in re.split(r"[;\n]", m.group(1).strip().rstrip(".")):
        delovi = [d.strip() for d in stavka.split("=")]
        if len(delovi) == 1 + len(JEZICI_NAZIVA) and all(delovi):
            for j, naziv in zip(JEZICI_NAZIVA, delovi[1:]):
                out[j].append((delovi[0], naziv))
    return {j: tuple(v) for j, v in out.items()}


def usluge_jezika(jezik: str) -> str:
    """The turn line with the firm's service names in the conversation language (empty without a names section or in Serbian)."""
    n = nazivi_usluga(jezik)
    return ("Usluge na jeziku poziva (zovi ih tačno ovako, ne prevodi cenovnik sam): " + ", ".join(n.values()) + ".") if n else ""


def cenovnik() -> dict[str, frozenset[int]]:
    """A price-list service of the call's firm -> its prices in dinars (section "Cenovnik" of its base)."""
    return _cenovnik(baza())


@functools.lru_cache(maxsize=256)
def _cenovnik(b: str) -> dict[str, frozenset[int]]:
    blok = b[b.index("- Cenovnik"):b.index("- Popusti")].split(":", 1)[1]
    out = {}
    for stavka in re.split(r"[;\n]|,\s*(?=[^\d\s])", blok):  # «vađenje zuba 4000, komplikovano ... 9000-12000»
        m = re.match(r"\s*([^\d]+?)\s*(\d{3,}.*)$", stavka)
        if m:
            ime = re.sub(r"\s*\(.*?\)", "", m.group(1)).strip()
            out[ime] = frozenset(int(x) for x in re.findall(r"\b\d{3,}\b", m.group(2)))
    return out


def cene_usluga(tekst: str) -> frozenset[int] | None:
    """Prices of the services named in the text; None if no service is named."""
    t = tekst.lower()
    c = cenovnik()
    nadjene = []
    for ime in sorted(USLUGE_RECI, key=lambda ime: ime not in SLOZENE):
        dodatak = rf"(?:[\s-]+(?:{SLOZENE[ime]})[\w-]*){{0,2}}" if ime in SLOZENE else ""
        t, n = re.subn(rf"\b(?:{USLUGE_RECI[ime]})\w*{dodatak}", " ", t)
        if n:
            nadjene.append(ime)
    return frozenset().union(*(c[ime] for ime in nadjene)) if nadjene else None


_DANI = ["ponedeljak", "utorak", "sreda", "četvrtak", "petak", "subota", "nedelja"]
# day stems for parsing speech and tags: "četvrtka", "utorkom", "subotom", "cetvrtak"
DAN_OSNOVA = [r"ponedelj\w*", r"utor\w*", r"sred\w*", r"(?:č|c)etvrt\w*", r"pet(?:ak|k)\w*", r"subot\w*", r"nedelj\w*"]

# Working hours from BAZA (day numbers, 0 = Monday). The source is the BAZA lines, checked by tests.call_flow:
# «Radno vreme: ponedeljak-petak 9-20, subota 9-14, nedelja i državni praznici ne radimo»,
# «Oba lekara rade ponedeljak-petak; subotom radi samo dr Marković».
RASPORED = {"ordinacija": frozenset(range(6)), "dr Marković": frozenset(range(6)), "dr Ilić": frozenset(range(5))}
RASPORED_IZVOR = ("Radno vreme: ponedeljak-petak 9-20, subota 9-14, nedelja i državni praznici ne radimo",
                  "Oba lekara rade ponedeljak-petak; subotom radi samo dr Marković")
LEKARI = tuple(k for k in RASPORED if k != "ordinacija")
_BEZ_KVACICA = str.maketrans({"ć": "c", "č": "c", "š": "s", "ž": "z", "đ": "dj"})


def _slova(w: str) -> str:
    """A word for comparing surnames: Latin without diacritics, letters a-z only (Cyrillic "Ilić" -> "ilic", "Ilića" -> "ilica")."""
    return re.sub(r"[^a-z]", "", latinica(w).lower().translate(_BEZ_KVACICA))


def lekar_iz_teksta(tekst: str) -> str | None:
    """The clinic doctor (LEKARI) named in the text: a word starting with the surname, in any script and case (Russian
    "doctor Ilich", the dative form, "Dr Ilic", "Ilich", "doktorke Marković"). One check for the booking tag
    (Kalendar.izvrsi) and the analysis tool (analiza): the tag used to compare the Latin "Ili", so a Russian caller's
    "doctor Ilich" was booked to dr Marković, and any unrecognised doctor went to her too (a refusal nema_termina with
    dr Ilić's slot free). None means no clinic doctor is named or more than one is ("not Marković but Ilić": negation is
    not parsed, and taking the first in LEKARI order would be guessing): the booking then asks the caller about the
    doctor."""
    nazvani = lekari_iz_teksta(tekst)
    return nazvani[0] if len(nazvani) == 1 else None


def lekari_iz_teksta(tekst: str) -> list[str]:
    """All clinic doctors (LEKARI) named in the text, in LEKARI order (checked like lekar_iz_teksta)."""
    reci_ = [_slova(w) for w in re.findall(r"\w+", tekst)]
    return [dr for dr in LEKARI if any(w.startswith(_slova(dr.split()[-1])) for w in reci_)]


# Russian and English days: a Russian caller and the brain write them in speech and in the ZAKAZI tag (a Russian
# "Saturday ten o'clock sharp", "Thursday 10:30"), and the booking was rejected as termin_nejasan
DAN_STRANI = [r"понедельн\w*|monday", r"вторн\w*|tuesday", r"сред[аеуы]|wednesday", r"четверг\w*|thursday",
              r"пятниц\w*|friday", r"суббот\w*|saturday", r"воскресен\w*|sunday"]


# days in the call language for code-generated speech (agent.sverka_oznake): nominative, no preposition, a phrase
# without case forms
DANI_JEZIK = {"sr": _DANI, "ru": ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"],
              "en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]}
# The form of address for a doctor in the call language is firm data next to the schedule (RASPORED), set explicitly: in
# Serbian it depends on gender ("doktorka Marković"), the code does not know the gender and cannot guess it from the
# name (Nikola, Luka are male names ending in -a). Otherwise the code would say "doktor Marković" to everyone while the
# model said "doktorke Marković" in the same call. The Russian "doctor" and the English "Doctor" do not change with
# gender. Every LEKARI doctor must have a form in every DANI_JEZIK language (checked below and in tests.call_flow).
OBRACANJE = {"dr Marković": {"sr": "doktorka", "ru": "доктор", "en": "Doctor"},
             "dr Ilić": {"sr": "doktor", "ru": "доктор", "en": "Doctor"}}
if set(OBRACANJE) != set(LEKARI) or any(set(f) != set(DANI_JEZIK) for f in OBRACANJE.values()):
    raise RuntimeError(f"profile.OBRACANJE does not cover the LEKARI doctors {LEKARI} in the languages {sorted(DANI_JEZIK)}")
# Serbian Latin -> Russian letters for a doctor's surname in Russian speech ("Ilić" -> "Ilich" in Cyrillic)
_RU_IZ_LAT = [("lj", "ль"), ("nj", "нь"), ("dž", "дж"), ("đ", "дж"), ("a", "а"), ("b", "б"), ("v", "в"), ("g", "г"),
              ("d", "д"), ("e", "е"), ("ž", "ж"), ("z", "з"), ("i", "и"), ("j", "й"), ("k", "к"), ("l", "л"), ("m", "м"),
              ("n", "н"), ("o", "о"), ("p", "п"), ("r", "р"), ("s", "с"), ("t", "т"), ("ć", "ч"), ("č", "ч"), ("u", "у"),
              ("f", "ф"), ("h", "х"), ("c", "ц"), ("š", "ш")]


def okno_recima(okno: str, jezik: str) -> str:
    """A calendar slot ("petak 15:30") as speech in the call language: "petak, 15:30" (sr), Russian, or "Friday, 15:30" (en)."""
    dan, vreme = okno.split(" ", 1)
    return f"{DANI_JEZIK.get(jezik, _DANI)[_DANI.index(dan)]}, {vreme}"


def lekar_recima(lekar: str, jezik: str) -> str:
    """A clinic doctor (LEKARI, "dr Ilić") as speech in the call language with the firm's form of address: "Doctor
    Ilić", "doktor Ilić", "doktorka Marković". A doctor not in LEKARI raises KeyError: there is no form the firm did not
    set."""
    prezime = lekar.split()[-1]
    if jezik == "ru":
        rus = prezime.lower()
        for lat, ru in _RU_IZ_LAT:
            rus = rus.replace(lat, ru)
        prezime = rus.capitalize()
    forma = OBRACANJE[lekar]
    return f"{forma.get(jezik, forma['sr'])} {prezime}"


def dan_iz_reci(w: str) -> int | None:
    """Weekday number for a word in any case form (Serbian Latin and Cyrillic, Russian, English); None means not a day.
    Serbian Cyrillic goes through Latin: a Cyrillic "U subotu, u 10:00" was not counted as a day."""
    from .numbers import latinica
    for i, o in enumerate(DAN_OSNOVA):
        if re.fullmatch(o, latinica(w.lower())):
            return i
    for i, o in enumerate(DAN_STRANI):
        if re.fullmatch(o, w.lower()):
            return i
    return None


MIN_CIFARA_TEL = 8  # shorter means a time, price or house number, not a phone (policy.telefoni, bez_telefona)
# the group is a whole number, not part of a time "10:30"/"10.30": otherwise "063 555 01 02, 10:30" would eat the hour
_GRUPE_CIFARA = re.compile(r"(?<![\d.:])\+?\d+(?!\d|[.:]\d)(?:[\s,/-]+\d+(?!\d|[.:]\d))*")


def bez_telefona(t: str) -> str:
    """Text without phone numbers written in digits: runs of digit groups (separated by a space, comma, "-", "/") that
    have 8+ digits or whose first group starts with 0/+ and has 3+ digits ("063 555 01 02", "63 555 0101", "+387 61 234
    567", "063 555" is the start of dictation). A time is not written that way: "10:30", "09:30", "10 i 30", "10 0 0"
    (ten o'clock sharp) stay."""
    def zameni(m: re.Match) -> str:
        g = m.group()
        cifre = re.sub(r"\D", "", g)
        return " " if len(cifre) >= MIN_CIFARA_TEL or g[0] in "0+" and len(cifre) >= 3 else g
    return _GRUPE_CIFARA.sub(zameni, t)


def termin_iz_teksta(t: str) -> str | None:
    """Text such as "četvrtak u 10:30", "Četvrtak 10.30", "četvrtak u 9h" -> "četvrtak 10:30" (calendar slot format);
    None if it cannot be parsed."""
    from .numbers import reci, u_brojeve
    m_dan = next((m for m in re.finditer(r"\w+", t) if dan_iz_reci(m.group()) is not None), None)
    dan = dan_iz_reci(m_dan.group()) if m_dan else None
    # the time comes after the day word: the digits of a number before it ("number 063 555 0102, Saturday at ten
    # thirty?") are not a time
    if m_dan:
        t = t[m_dan.start():]
    # a number after the day is not a time either: "Saturday at ten, number 063 555 01 02" became subota 1:00 (the group
    # "01" became the hour, and a time in words is not converted when digits are present), and the slot guard replaced a
    # correct booking confirmation with the phrase "this time is free"
    t = bez_telefona(t)
    # a time in words "deset i trideset" -> "10 i 30" (the live brain wrote the ZAKAZI tag that way);
    # a number in words ("broj nula šest četiri, jedan dva tri") is stripped the same way after conversion to digits
    if not re.search(r"\d", t):
        t = bez_telefona(" ".join(u_brojeve(reci(t))))
    if dan is None:
        return None
    vreme = _vreme(t)
    if vreme is None:
        return None
    sat, minut = vreme
    if sat < 12 and re.search(r"popodne|uveče|uvece|po podne|pm\b", t, re.I):
        sat += 12
    return f"{_DANI[dan]} {sat}:{minut:02d}"


def termini_iz_teksta(t: str) -> set[str]:
    """All slots in the text: each day word with its time up to the next day ("Thursday at nine and Friday at ten" ->
    {četvrtak 9:00, petak 10:00}). termin_iz_teksta takes only the first: a question about two slots was checked on
    one."""
    dani = [m.start() for m in re.finditer(r"\w+", t) if dan_iz_reci(m.group()) is not None]
    return {okno for a, b in zip(dani, dani[1:] + [len(t)]) if (okno := termin_iz_teksta(t[a:b]))}


def _vreme(t: str) -> tuple[int, int] | None:
    """Hour and minutes from text with digits. Colloquial forms: "pola šest" = 5:30 (not 6:00, which would book into
    someone else's 18:00 slot), "četvrt do sedam" = 6:45, "petnaest do sedam" = 6:45, "šest i po" = 6:30, "pet i četvrt"
    = 5:15; "10:30", "10.30", "10 i 30", "u 5"."""
    def pre(n):  # the hour before N: "pola jedan" = 12:30
        return n - 1 if n > 1 else 12
    if m := re.search(r"\bpola\s+(\d{1,2})\b", t, re.I):
        return pre(int(m.group(1))), 30
    if m := re.search(r"\b(?:č|c)etvrt\s+do\s+(\d{1,2})\b", t, re.I):
        return pre(int(m.group(1))), 45
    if (m := re.search(r"(?<!\bod )\b(\d{1,2})\s+do\s+(\d{1,2})\b", t, re.I)) and 1 <= int(m.group(1)) <= 30:
        return pre(int(m.group(2))), 60 - int(m.group(1))
    if m := re.search(r"\b(\d{1,2})\s+i\s+po\b", t, re.I):
        return int(m.group(1)), 30
    if m := re.search(r"\b(\d{1,2})\s+i\s+(?:č|c)etvrt\b", t, re.I):
        return int(m.group(1)), 15
    # "10:30", "10.30", "10 i 30" and the Russian "ten thirty" -> "10 30" (minutes 15/30/45 separated by a space)
    if m := re.search(r"\b(\d{1,2})(?:\s*(?:[:.]|i)\s*(\d{2})|\s+(15|30|45)\b)?\s*(?:h|č|časova|sati)?\b", t):
        return int(m.group(1)), int(m.group(2) or m.group(3) or 0)
    return None


def tel_cifre(tel: str) -> str:
    """A number in one form, 06...: digits without +/00 and the country code 381; the national form without the leading
    0 ("63 555 0101") gets the 0. The single number normalisation: the calendar (kontekst, _svoj), the policy (telefoni)
    and the analysis tool (analiza) compare numbers with it. There used to be two copies (here and
    policy._normalizuj_tel), neither knew the form without 0, and kontekst compared strings: a booking by caller ID
    "0635550101" was accepted by the calendar as the caller's own while the brain was shown "nema"."""
    c = re.sub(r"^00", "", re.sub(r"\D", "", tel))
    if c.startswith("381"):
        c = c[3:]
    return c if not c or c.startswith("0") else "0" + c


@dataclasses.dataclass(eq=False)
class Zapis:
    """An appointment. eq=False: appointments compare as objects, since one number may have several (a family sharing a
    phone), and this call's appointment (Kalendar.moje) is that very one, not any with the same number."""
    tel: str
    lekar: str
    okno: str
    ime: str
    razlog: str
    bilo: str | None = None  # slot before the move made by this call: a repeat of the same move means "already moved", not a refusal


class Kalendar:
    """A simple clinic calendar: free slots by doctor, appointments as a list."""

    def __init__(self, danas: dt.date):
        self.danas = danas
        self.slobodni = {
            "dr Marković": ["četvrtak 10:30", "četvrtak 17:00", "petak 12:00", "subota 10:00"],
            "dr Ilić": ["četvrtak 9:00", "petak 15:30", "petak 18:00"],
        }
        # a list, not a number -> appointment dict: an appointment on a number with someone else's appointment would
        # overwrite it, and the other appointment's slot would vanish from the calendar (a second appointment is made,
        # without a refusal)
        self.zakazani = [Zapis("+381 63 555 0101", "dr Marković", "sreda 11:00", "Ana Jovanović", "kontrolni pregled")]
        self.moje: set[Zapis] = set()  # appointments made in this call (the caller moves and cancels these)
        self.dnevnik: list[str] = []

    def zapisi_pozivaoca(self, pozivalac: str | None) -> list[Zapis]:
        """The caller's appointments: those made in this call and those on their number (caller ID, tel_cifre). One
        selection for the brain (kontekst) and for actions (_svoj): the brain sees the appointments the calendar will
        let it move and cancel."""
        moj = tel_cifre(pozivalac) if pozivalac else None
        return [z for z in self.zakazani if z in self.moje or moj and tel_cifre(z.tel) == moj]

    def _svoj(self, okno: str | None, pozivalac: str | None) -> Zapis | None:
        """The caller's appointment for a slot (zapisi_pozivaoca). A search by time among all appointments would move
        someone else's (POMERI sreda 11:00 from any caller)."""
        return next((z for z in self.zapisi_pozivaoca(pozivalac) if z.okno == okno), None)

    def kontekst(self, telefon_pozivaoca: str | None) -> str:
        """Turn data for the brain. Slots are given by weekday with explicit "sutra" and "nema slobodnih termina": from
        a list of a doctor's slots the brain inferred working hours and the weekday ("dr Ilić radi u četvrtak i petak",
        "sutra je nedelja", "ne radimo utorkom"), while the working hours exist only in BAZA. All of the caller's
        appointments are listed (zapisi_pozivaoca). An appointment matched by number shows only name and time: a number
        is often shared by a family, and the doctor and reason of someone else's visit are not told to the caller; this
        call's own appointments are shown in full."""
        dani = []
        for k in range(1, 7):
            d = _DANI[(self.danas.weekday() + k) % 7]
            ovde = [f"{dr} {t.split()[1]}" for dr, ts in self.slobodni.items() for t in ts if t.split()[0] == d]
            dani.append(f"{d}{' (sutra)' if k == 1 else ''}: {', '.join(ovde) if ovde else 'nema slobodnih termina'}")
        sl = "; ".join(dani)
        z = "; ".join(f"{x.ime}, {x.okno}" + (f" kod {x.lekar} ({x.razlog})" if x in self.moje else "")
                      for x in self.zapisi_pozivaoca(telefon_pozivaoca)) or "nema"
        dan = _DANI[self.danas.weekday()]
        return (f"DANAS: {dan}. Broj pozivaoca: {telefon_pozivaoca or 'skriven'}.\n"
                f"SLOBODNI TERMINI po danima ove nedelje (samo slobodni prozori, NE radno vreme lekara; radno vreme je u "
                f"PODACIMA O ORDINACIJI): {sl}.\nZAKAZANI TERMINI ovog pozivaoca: {z}.")

    def provera(self, tekst: str) -> str | None:
        """Turn line: the slot the caller named (day and time in tekst), checked by code against the calendar. The brain
        read the slot list and announced "subota u deset" as busy when it was in the list, and the booking failed. None
        means no day and time were named."""
        okno = termin_iz_teksta(tekst)
        if okno is None:
            return None
        # the slot is already booked in this call: "ZAUZETO" after the caller's own booking would sound like a refusal;
        # a booking cancelled in the call frees its slot (OTKAZI), so the current state of the call's bookings is read,
        # not the log
        if any(z.okno == okno for z in self.moje):
            return f"PROVERA KALENDARA: {okno} ZAKAZANO u ovom razgovoru."
        lekari = [dr for dr, ts in self.slobodni.items() if okno in ts]
        if lekari:
            return f"PROVERA KALENDARA: {okno} SLOBODNO ({', '.join(lekari)})."
        dan = okno.split()[0]
        isti = [f"{dr} {t.split()[1]}" for dr, ts in self.slobodni.items() for t in ts if t.split()[0] == dan]
        return f"PROVERA KALENDARA: {okno} ZAUZETO; istog dana slobodno: {', '.join(isti) if isti else 'ništa'}."

    def izvrsi(self, oznaka: str, probno: bool = False, pozivalac: str | None = None) -> str:
        """Executes the brain's action tag. -> "zakazano:<slot>", "pomereno:<old>-><new>" or "odbijeno:<reason>"; other
        tags are returned as they are. The slot is parsed from any notation ("četvrtak u 10:30"), and a booking goes
        only into a free slot of the doctor: a busy or unparsed slot used to be booked silently, and the analysis tool
        saw only the tag. probno=True returns only the result and leaves the calendar unchanged: the agent checks the
        tag during the stream, before the caller hears the booking confirmation. pozivalac is the caller ID: only one's
        own appointment can be moved or cancelled (_svoj); OTKAZI cancels the appointment and returns the slot."""
        delovi = oznaka.strip("[]").split("|")
        kind = delovi[0]
        rez = oznaka
        if kind == "ZAKAZI":
            if len(delovi) < 6:
                rez = "odbijeno:nepotpun_tag"
            else:
                ime, tel, kad, lekar, razlog = (x.strip() for x in delovi[1:6])
                lekar_k = lekar_iz_teksta(lekar)
                okno = termin_iz_teksta(kad)
                # the same booking (number, doctor, slot) is already among the caller's appointments: a repeated tag,
                # not a new booking; the result is the same and the calendar does not change. A repeated tag after the
                # caller's "yes" used to hit the slot taken by that same booking, and the guard replaced the
                # confirmation with "I cannot confirm" while the booking was alive. Only the caller's own booking counts
                # (zapisi_pozivaoca): a repeat of the fields of someone else's booking ("Ana Jovanović, +381 63 555
                # 0101, sreda 11:00" from another number) used to put it into the call's bookings and it was cancelled;
                # now that slot is busy
                ta = next((z for z in self.zapisi_pozivaoca(pozivalac) if okno is not None and z.okno == okno
                           and z.lekar == lekar_k and tel_cifre(z.tel) == tel_cifre(tel)), None)
                if lekar_k is None:
                    rez = "odbijeno:lekar_nepoznat"
                elif okno is None:
                    rez = "odbijeno:termin_nejasan"
                elif ta is not None:
                    # the result "already booked" (vec_zakazano), not a new booking: the log and the analysis tool see a
                    # repeat, the caller does not see a refusal
                    rez = f"vec_zakazano:{lekar_k} {okno}"
                elif okno not in self.slobodni.get(lekar_k, []):
                    rez = f"odbijeno:nema_termina:{lekar_k} {okno}"
                else:
                    if not probno:  # a new booking next to earlier ones on this number, nobody's is overwritten
                        self.slobodni[lekar_k].remove(okno)
                        z = Zapis(tel, lekar_k, okno, ime, razlog)
                        self.zakazani.append(z)
                        self.moje.add(z)
                    rez = f"zakazano:{lekar_k} {okno}"
        elif kind == "POMERI":
            staro = termin_iz_teksta(delovi[1]) if len(delovi) > 2 else None
            novo = termin_iz_teksta(delovi[2]) if len(delovi) > 2 else None
            zap = self._svoj(staro, pozivalac)
            if (zap is None and novo is not None and (ta := self._svoj(novo, pozivalac)) is not None and ta in self.moje
                    and ta.bilo == staro):
                # a repeat of a move already made in this call: the call's booking is already in the new slot, so the
                # result is "already moved", not a refusal (a move executed a turn earlier, and on "yes" the brain
                # repeated the tag -> nema_zapisa -> "I cannot confirm"), like vec_zakazano for a repeated booking
                rez = f"vec_pomereno:{staro}->{novo}"
            elif zap is None or novo is None:
                rez = "odbijeno:nema_zapisa" if zap is None else "odbijeno:termin_nejasan"
            elif novo not in self.slobodni.get(zap.lekar, []):
                rez = f"odbijeno:nema_termina:{zap.lekar} {novo}"
            else:
                if not probno:
                    self.slobodni[zap.lekar].remove(novo)
                    self.slobodni[zap.lekar].append(staro)
                    zap.bilo, zap.okno = staro, novo
                    self.moje.add(zap)
                rez = f"pomereno:{staro}->{novo}"
        elif kind == "OTKAZI":
            okno = termin_iz_teksta(delovi[1]) if len(delovi) > 1 else None
            zap = self._svoj(okno, pozivalac)
            if zap is None:
                rez = "odbijeno:nema_zapisa"
            else:
                if not probno:
                    self.zakazani.remove(zap)
                    self.moje.discard(zap)
                    self.slobodni[zap.lekar].append(okno)
                rez = f"otkazano:{zap.lekar} {okno}"
        if probno:
            return rez
        self.dnevnik.append(rez)
        return rez


def sistem() -> str:
    return PRAVILA + "\n" + baza()
