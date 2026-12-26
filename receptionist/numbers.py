"""Numbers as words and digits -> values. Call languages: Serbian (Latin and Cyrillic), Russian, English.

Two consumers: WER (receptionist/wer.py: "nula šezdeset četiri" == "064") and the policy (receptionist/policy.py: a
percentage or amount in the brain's reply is checked by value, in any of the three languages and any notation).
"""
import re
import unicodedata

_SR_CIR = dict(zip("абвгдђежзијклљмнњопрстћуфхцчџш",
                   ["a", "b", "v", "g", "d", "đ", "e", "ž", "z", "i", "j", "k", "l", "lj", "m", "n", "nj", "o", "p",
                    "r", "s", "t", "ć", "u", "f", "h", "c", "č", "dž", "š"]))


def _tablica(jed, naest, desetice, stotine):
    """word -> (value, place, occupied place): the next word is added only if its place is lower than the occupied
    one ("dvesta dvadeset dva" = 222, "pedeset pedeset" = 50 50, "trinaest" occupies the units place too)."""
    t = {}
    for ws, v in jed:
        for w in ws.split():
            t[w] = (v, 1, 1)
    for ws, v in naest:
        for w in ws.split():
            t[w] = (v, 2, 1)
    for ws, v in desetice:
        for w in ws.split():
            t[w] = (v, 2, 2)
    for ws, v in stotine:
        for w in ws.split():
            t[w] = (v, 3, 3)
    return t


_DEC = range(20, 100, 10)
# Russian numerals include oblique cases: a genitive "from five to seven thousand dinars" would otherwise parse as
# "5 7 1000 dinars" and the policy would replace a correct filling price for a Russian caller
SLOVA = {
    **_tablica(
        [("jedan jedna jedno one один одна одно одного одной одному", 1), ("dva dve dvije two два две двух", 2),
         ("tri three три трёх трех", 3),
         ("četiri četri four четыре четырёх четырех", 4), ("pet five пять пяти", 5), ("šest six шесть шести", 6),
         ("sedam seven семь семи", 7),
         ("osam osem eight восемь восьми", 8), ("devet nine девять девяти", 9)],
        [("deset ten десять десяти", 10), ("jedanaest eleven одиннадцать одиннадцати", 11),
         ("dvanaest twelve двенадцать двенадцати", 12),
         ("trinaest thirteen тринадцать тринадцати", 13), ("četrnaest fourteen четырнадцать четырнадцати", 14),
         ("petnaest fifteen пятнадцать пятнадцати", 15), ("šesnaest sixteen шестнадцать шестнадцати", 16),
         ("sedamnaest seventeen семнадцать семнадцати", 17), ("osamnaest eighteen восемнадцать восемнадцати", 18),
         ("devetnaest nineteen девятнадцать девятнадцати", 19)],
        list(zip(["dvadeset twenty двадцать двадцати", "trideset thirty тридцать тридцати", "četrdeset forty сорок сорока",
                  "pedeset fifty пятьдесят пятидесяти", "šezdeset sixty шестьдесят шестидесяти",
                  "sedamdeset seventy семьдесят семидесяти",
                  "osamdeset eighty восемьдесят восьмидесяти", "devedeset ninety девяносто девяноста"], _DEC)),
        [("sto stotinu сто ста", 100), ("dvesta dvjesto двести двухсот", 200), ("trista tristo триста трёхсот трехсот", 300),
         ("četiristo четыреста четырёхсот четырехсот", 400),
         ("petsto пятьсот пятисот", 500), ("šesto шестьсот шестисот", 600), ("sedamsto семьсот семисот", 700),
         ("osamsto восемьсот восьмисот", 800),
         ("devetsto девятьсот девятисот", 900)]),
}
# Colloquial and dialect forms seen in recognised live phone-number dictation: "Četri" (četiri), "Osem" (ekavian osam),
# "nule" and the Russian oblique forms of "zero". Without them a phone number did not assemble into digits at all.
# Croatian and Bosnian forms (ijekavian and Croatian counting): "dvije tisuće", "dvjesto", "tristo", "tisuću i petsto";
# without them a correct price-list amount parsed as "500 dinara" and was replaced, while a wrong one passed
NULA = {"nula", "nule", "nuli", "zero", "ноль", "нуль", "ноля", "нуля"}
STOTINA = {"hundred", "hundreds", "stotine", "stotina", "сотни", "сотен"}  # multiplier: "five hundred", "dve stotine"
HILJADA = {"hiljadu", "hiljada", "hiljade", "hiljadi", "tisuću", "tisuća", "tisuće", "tisući", "thousand", "thousands", "тысяча", "тысячи", "тысяч", "тысячу", "тысячам",
           "тысячами"}
# Half-thousands in the clinic price list (1500 checkup, 2500 panorama, 4500 scaling): the Russian "one and a half
# thousand" and "two and a half thousand", "dve i po hiljade", "hiljadu i po", "four and a half thousand". Parsed as 1000,
# "one and a half thousand" made the policy replace a correct checkup price. "One and a half hours" and "deset i po"
# (time) do not become numbers.
POLTORA = {"полторы", "полтора", "полутора"}
POLTISUCE = {"полтысячи", "полутысячи"}               # 500 as a single word
# Conjunction between thousands and hundreds: "hiljadu i petsto", "četiri hiljade i petsto", "one thousand and five
# hundred". Without it the number split into 1000 and 500 and the policy replaced a correct checkup price with the
# handover phrase
VEZA = {"i", "и", "and"}


def latinica(tekst: str) -> str:
    """Serbian Cyrillic -> Latin character by character, case preserved; anything else (Latin, Russian-only letters) as is."""
    out = []
    for c in tekst:
        lat = _SR_CIR.get(c.lower())
        out.append(c if lat is None else lat.capitalize() if c.isupper() else lat)
    return "".join(out)


def reci(tekst: str) -> list[str]:
    """Words and the signs % € $ £ in lower case; Serbian Cyrillic -> Latin, except Russian numerals.
    NFKC: full-width and other compatibility forms (full-width percent and dollar signs) become the plain ones;
    "n't" -> " not"."""
    t = unicodedata.normalize("NFKC", tekst).lower().replace("n't", " not").replace("n’t", " not")
    out = []
    for w in re.findall(r"\w+|[%€$£]", t):
        if w in SLOVA or w in NULA or w in HILJADA or w in POLTORA or w in POLTISUCE:
            out.append(w)
        else:
            out.append("".join(_SR_CIR.get(c, c) for c in w))
    return out


_POLA = [tuple(reci(m)) for m in ("с половиной", "i po", "and a half")]  # the Cyrillic spelling of "i po" maps to "i po"
_POL = [tuple(reci(m)) for m in ("pola", "пол", "half a")]  # before a thousand: "pola hiljade" = 500


def _pola(rs: list[str], i: int) -> int:
    """Length of a "half" marker ("s polovinoy", "i po", "and a half") at position i; 0 if there is none."""
    return next((len(m) for m in _POLA if tuple(rs[i:i + len(m)]) == m), 0)


def _stotine(w: str) -> bool:
    """Hundreds digits after thousands: 1-999 without a leading zero ("064" starts a phone number, not hundreds)."""
    return w.isdigit() and len(w) <= 3 and not w.startswith("0")


def u_brojeve(rs: list[str]) -> list[str]:
    """Runs of numerals and digits -> one number as a string; other words unchanged.
    Digits stay as written ("064" is not folded into 64: leading zeros matter for a phone number)."""
    out: list[str] = []
    ukupno = None  # thousands of the current number; None means there is no number
    grupa, mesto = 0, 9

    def zatvori():
        nonlocal ukupno, grupa, mesto
        if ukupno is not None:
            out.append(str(ukupno + grupa))
        ukupno, grupa, mesto = None, 0, 9

    i = 0
    while i < len(rs):
        w = rs[i]
        i += 1
        posle = rs[i] if i < len(rs) else None
        if w in POLTORA and posle in HILJADA:                      # Russian "one and a half thousand"
            zatvori()
            ukupno, grupa, mesto, i = 1500, 0, 3, i + 1
            continue
        n = next((len(m) for m in _POL if tuple(rs[i - 1:i - 1 + len(m)]) == m), 0)
        if w in POLTISUCE or n and i - 1 + n < len(rs) and rs[i - 1 + n] in HILJADA:  # "pola hiljade" = 500, not 1000
            zatvori()
            ukupno, grupa, mesto, i = 500, 0, 3, i if w in POLTISUCE else i + n
            continue
        if n := _pola(rs, i - 1):
            posle = rs[i - 1 + n] if i - 1 + n < len(rs) else None
            if ukupno is not None and grupa and posle in HILJADA:  # "dve i po hiljade", Russian "two and a half thousand"
                ukupno, grupa, mesto, i = ukupno + grupa * 1000 + 500, 0, 3, i + n
                continue
            # right after a thousand ("hiljadu i po dinara"): only before a currency word or at the end;
            # "pet hiljada i po potrebi" is not a half
            if ukupno is not None and not grupa and mesto == 4 and (posle is None or posle.startswith("din")
                                                                    or posle == "rsd"):
                ukupno, mesto, i = ukupno + 500, 3, i - 1 + n
                continue
        posle = rs[i] if i < len(rs) else None
        posle_broj = posle is not None and (posle in SLOVA or _stotine(posle))
        if w in VEZA and ukupno is not None and not grupa and mesto == 4 and posle_broj:
            continue                                               # "hiljadu i petsto": the number continues
        if _stotine(w) and ukupno is not None and not grupa and mesto == 4:
            grupa, mesto = int(w), 0                               # "4 hiljade 500", "hiljadu i 500"
            continue
        if w.isdigit() and not w.startswith("0") and posle in HILJADA:
            zatvori()                                              # "5 hiljada", "od 5 do 7 hiljada": digits followed by a thousand
            ukupno, grupa, mesto, i = int(w) * 1000, 0, 4, i + 1
            continue
        if w in NULA:
            zatvori()
            out.append("0")
        elif w in SLOVA:
            v, razred, zauzeto = SLOVA[w]
            if ukupno is not None and razred < mesto:
                grupa, mesto = grupa + v, zauzeto
            else:
                zatvori()
                ukupno, grupa, mesto = 0, v, zauzeto
        elif w in STOTINA:
            if ukupno is None:
                ukupno, grupa = 0, 1
            grupa, mesto = (grupa or 1) * 100, 3
        elif w in HILJADA:
            if ukupno is None:
                ukupno, grupa = 0, 1
            ukupno, grupa, mesto = ukupno + (grupa or 1) * 1000, 0, 4
        else:
            zatvori()
            out.append(w)
    zatvori()
    return out
