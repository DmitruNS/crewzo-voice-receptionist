"""Speech-to-speech actions as function calls: the brain rules are the same for all engines (profile.sistem() with
tags), but a speech-to-speech engine does not speak tags, it calls functions with the same fields. The adapter turns a
call back into a tag string, and the turn (agent.Poziv) handles it like a cascade tag: trial calendar check,
confirmation read-back, the caller's "yes" to it, history.

The order of tags in the speech of a turn follows PRAVILA: ZAKAZI/POMERI/OTKAZI/BEZ_SNIMANJA at the start of the
reply, PREBACI/SPAM at the end (agent._tag_ne_vazi: a [PREBACI] that is not at the end is tag_ignorisan). So the
adapter returns "start" tags at once and "end" tags after the reply transcript (kraj_odgovora).
"""
import json
import re

# function name -> (tag, fields in tag order, tag goes at the end of the reply)
ALATI: dict[str, tuple[str, tuple[str, ...], bool]] = {
    "zakazi": ("ZAKAZI", ("ime_prezime", "telefon", "termin", "lekar", "razlog"), False),
    "pomeri": ("POMERI", ("stari_termin", "novi_termin"), False),
    "otkazi": ("OTKAZI", ("termin",), False),
    "bez_snimanja": ("BEZ_SNIMANJA", (), False),
    "prebaci": ("PREBACI", (), True),
    "spam": ("SPAM", (), True),
}

_OPIS = {
    "zakazi": "Zakazivanje (oznaka [ZAKAZI|ime prezime|telefon|dan vreme|lekar|razlog] iz pravila).",
    "pomeri": "Pomeranje termina (oznaka [POMERI|stari|novi] iz pravila).",
    "otkazi": "Otkazivanje termina (oznaka [OTKAZI|termin] iz pravila).",
    "bez_snimanja": "Pozivalac odbija snimanje razgovora (oznaka [BEZ_SNIMANJA] iz pravila).",
    "prebaci": "Prebacivanje na dežurnog lekara (oznaka [PREBACI] iz pravila).",
    "spam": "Prevara ili reklama (oznaka [SPAM] iz pravila).",
}

_POLJE = {
    "ime_prezime": "ime i prezime pozivaoca",
    "telefon": "broj telefona pozivaoca, ciframa",
    "termin": "dan i vreme latinicom tačno kao u listi (npr. subota 10:00)",
    "lekar": "lekar",
    "razlog": "razlog dolaska ili «nije navedeno»",
    "stari_termin": "postojeći termin (dan vreme)",
    "novi_termin": "novi termin (dan vreme)",
}

# preface to the rules for s2s: the same rules, tags as functions (one source of rules, profile.PRAVILA)
UVOD_S2S = (
    "GLASOVNI REŽIM: oznake iz pravila ([ZAKAZI|...], [POMERI|...], [OTKAZI|...], [BEZ_SNIMANJA], [PREBACI], [SPAM]) "
    "nikad ne izgovaraš i ne pišeš. Umesto oznake pozoveš istoimenu funkciju (zakazi, pomeri, otkazi, bez_snimanja, "
    "prebaci, spam) sa istim podacima, u istom odgovoru u kome bi stavila oznaku. Sve ostalo iz pravila važi isto.\n\n"
)


def opisi_funkcija() -> list[dict]:
    """Function descriptions in a common JSON Schema form (name, description, parameters); each adapter wraps them for
    its vendor."""
    out = []
    for ime, (_, polja, _) in ALATI.items():
        out.append({"name": ime, "description": _OPIS[ime],
                    "parameters": {"type": "object",
                                   "properties": {p: {"type": "string", "description": _POLJE[p]} for p in polja},
                                   "required": list(polja)}})
    return out


# write functions: change the calendar only after the caller's "yes" to a read-back that the code builds from the tag
# fields
ZAPIS = frozenset({"zakazi", "pomeri", "otkazi"})


def u_tag(ime: str, argumenti: str | dict) -> tuple[str, bool] | None:
    """Function call -> (tag string, at end of reply). Unknown function or non-JSON arguments give None (the call goes
    to the log, no tag). A field without a value stays an empty slot in the tag: the turn rejects such a tag by its own
    rules (tag_prazan, number), as in the cascade."""
    if ime not in ALATI:
        return None
    if isinstance(argumenti, str):
        try:
            argumenti = json.loads(argumenti or "{}")
        except ValueError:
            return None
    if not isinstance(argumenti, dict):
        return None
    tag, polja, na_kraju = ALATI[ime]
    vrednosti = [str(argumenti.get(p, "")).replace("|", "/").replace("]", ")").strip() for p in polja]
    return ("[" + "|".join([tag, *vrednosti]) + "]" if polja else f"[{tag}]"), na_kraju


def bez_oznaka(tekst: str) -> str:
    """Assistant speech from the turn history for s2s: tags of past turns become a system note, not a tag. The s2s
    model then never sees tags in its own past speech and does not start speaking them; if the model does say the
    "(sistem: ...)" note anyway, the guard cuts it out of the speech (agent._SLUZBENO)."""
    return re.sub(r"\[([A-ZČĆŠŽĐ_]+)((?:\|[^\]]*)?)\]",
                  lambda m: f"(sistem: izvršena funkcija {m.group(1).lower()}{(' ' + m.group(2)[1:]) if m.group(2) else ''})",
                  tekst)
