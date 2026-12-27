"""Offline phase 2 checks: double close_context, dead voice socket, flush, the fallback "greska" phrase in latency
stats, false "NO" on provocations. Run: .venv/bin/python -m tests.call_flow (exit code 1 on failure)."""
import asyncio
import json
import os
import sys
import re
import time
import types

# offline suite: a ready phrase missing from the cache is silence (receptionist.phrase_cache), not ElevenLabs synthesis
os.environ["SEKRETAR_BEZ_MREZE"] = "1"

from receptionist import analysis, engine, tts_elevenlabs
from receptionist.config import KONFIGI

bad = 0


def proveri(ime, ok, detalj=""):
    global bad
    bad += not ok
    print("OK " if ok else "FAIL ", ime, detalj)


class LaznaVeza:
    """Fake vendor socket: collects what was sent, close_code as in websockets."""

    def __init__(self):
        self.poslato = []
        self.close_code = None

    async def send(self, s):
        self.poslato.append(json.loads(s))


def glas_sa_lazom():
    g = tts_elevenlabs.Glas()
    g.ws = LaznaVeza()
    return g


async def dvojni_close():
    g = glas_sa_lazom()
    await g.open_ctx("r1")
    await g.send("r1", "Dobar dan. ")
    await g.close_ctx("r1")   # already closed by stedi
    await g.close_ctx("r1")   # cancellation on barge-in closes again (agent._odgovor, CancelledError)
    n = sum(1 for m in g.ws.poslato if m.get("context_id") == "r1" and m.get("close_context"))
    proveri("close_context of one context is sent once", n == 1, f"sent {n}")
    await g.send("r1", "još ")
    n2 = sum(1 for m in g.ws.poslato if m.get("context_id") == "r1" and m.get("inputs"))
    proveri("text into a closed context is not sent", n2 == 1, f"messages with text {n2}")


async def mrtav_soket():
    stari = glas_sa_lazom()
    stari.ws.close_code = 1008
    novi = []

    async def connect(self):
        self.ws = LaznaVeza()
        novi.append(self)

    dogadjaji = []

    async def ev(ime, **kw):
        dogadjaji.append(ime)

    orig = tts_elevenlabs.Glas.connect
    tts_elevenlabs.Glas.connect = connect
    try:
        p = engine.Kaskada(KONFIGI["K1"], ev, lambda: None, mozak=None)
        p.glasovi["sr"] = stari
        g = await p.izlaz("sr")
    finally:
        tts_elevenlabs.Glas.connect = orig
    proveri("dead voice socket (1008) is replaced by a new one", g is not stari and novi == [g] and p.glasovi["sr"] is g
            and dogadjaji == ["glas_ponovo"], str(dogadjaji))


async def flush_prvi():
    from receptionist import agent
    g = glas_sa_lazom()
    await g.open_ctx("r1")

    async def ev(*a, **kw):
        pass

    o = agent.Odgovor(1, "Koliko košta pregled?")
    o.text = "Pregled košta "
    p = poziv_stub("K1")
    await agent.Poziv._u_glas(p, o, g, kraj=False)
    tekst = [m for m in g.ws.poslato if m.get("inputs")]
    proveri("first chunk of a reply goes to the voice with flush", bool(tekst) and tekst[0].get("flush") is True,
            json.dumps(tekst[:1], ensure_ascii=False)[:160])


def poziv_stub(ime="K1", rekao=(), tel=None):
    """Poziv stub for _u_glas: config, caller history, caller ID; replacements go to zamene, not to the voice."""
    from receptionist import agent
    zamene, dogadjaji = [], []

    async def ev(ime, **kw):
        dogadjaji.append((ime, kw))

    async def zameni(o, fraza):
        zamene.append(fraza)

    p = types.SimpleNamespace(k=KONFIGI[ime], zahtev_pritisak=False, sil_ms=10_000, ev=ev, tel=tel,
                              history=[{"role": "user", "content": x} for x in rekao], _zameni=zameni, zamene=zamene,
                              dogadjaji=dogadjaji)
    p._zvonjac_rekao = lambda o: agent.Poziv._zvonjac_rekao(p, o)
    import datetime as dt
    from receptionist import profile
    p.kal = profile.Kalendar(dt.date(2026, 12, 14))
    p._kalendar = lambda tag, o, probno: agent.Poziv._kalendar(p, tag, o, probno)
    p._proveri_kalendar = lambda o, g: agent.Poziv._proveri_kalendar(p, o, g)
    p._cekaj_tts = lambda o: agent.Poziv._cekaj_tts(p, o)
    p.snimanje_iskljuceno, p.snimanje_seq = False, None
    p.stt_bufer, p.stt_obnova, p.ended, p.partial = [], None, False, ""
    p.otkazi_zaredom, p.kraj_agenta, p.kraj_agenta_rok = 0, None, 0.0
    p.govor_commita, p.stt_prazno, p.prazno_seg, p.prazno_n = [], False, 0, 0
    p.govor_veza = {}
    p._snimanje = lambda o, govor: agent.Poziv._snimanje(p, o, govor)
    p._cist_pocetak = lambda o, govor: agent.Poziv._cist_pocetak(p, o, govor)
    p._potvrda_bez_upisa = lambda govor, o: agent.Poziv._potvrda_bez_upisa(p, govor, o)
    p._razrez = lambda o, g, cist, fraza, tekst=None: agent.Poziv._razrez(p, o, g, cist, fraza, tekst)
    p.fraze_n, p.prekinut = {}, None
    p._fraza = lambda ime: agent.Poziv._fraza(p, ime)
    p._broj_koda = lambda o: agent.Poziv._broj_koda(p, o)
    p._sverka_broja = lambda o, g, cist: agent.Poziv._sverka_broja(p, o, g, cist)
    p._ceka_sverku = lambda tag, o: agent.Poziv._ceka_sverku(p, tag, o)
    p._sverka = lambda o: agent.Poziv._sverka(p, o)
    p.ceka_potvrdu = p.sverka_koda = p.sverka_hod = None
    p.kraj_zvuka = {}
    p.jezik = "sr"
    return p


async def tok(p, o, g, komadi):
    """Replays the agent._odgovor loop over brain chunks: calendar tag check, then feed to the voice; end of stream."""
    from receptionist import agent
    stop = False
    for k in komadi:
        o.text += k
        if not stop and await p._proveri_kalendar(o, g):
            stop = True
        if not stop:
            stop = await agent.Poziv._u_glas(p, o, g, kraj=False)
    if not stop and not await p._proveri_kalendar(o, g):
        await agent.Poziv._u_glas(p, o, g, kraj=True)
    return " ".join(m["inputs"][0]["text"] for m in g.ws.poslato if m.get("inputs"))


def sverka_koda(p, tag):
    """A pending tag whose fields the code read back as the last question of the turn: the state left behind by
    committing such a turn (Poziv._govor_hoda: ceka_potvrdu, sverka_koda, read-back in history). -> read-back text."""
    from receptionist import agent
    tekst = agent.sverka_oznake(tag, p.jezik, p.kal, p.tel)
    assert tekst, f"cannot parse the tag fields: {tag}"
    p.ceka_potvrdu, p.sverka_koda = tag, tekst
    p.sverka_hod = agent.Odgovor(0, "")
    p.sverka_hod.odsviran = True  # the read-back played to the last frame
    p.history.append({"role": "assistant", "content": tekst})
    return tekst


async def zapis_potvrdom(p, rekao, seq=1):
    """A booking as a live call makes it: the caller dictated the details, the brain (p.dvizhok.mozak, its booking tag) set
    the tag, the code read it back from the tag fields, the caller answered "yes" - the code executes the booking
    (code-built-confirmation)."""
    from receptionist import agent
    await p._odgovor(agent.Odgovor(seq, rekao))
    assert p.ceka_potvrdu, f"the tag is not waiting for a read-back: {p.history[-1:]}"
    await p._odgovor(agent.Odgovor(seq + 1, "Да, всё верно."))


async def da_sverci(p, seq=9, odgovor="Да.", mozak="Хорошо."):
    """The caller answers the previous turn (usually the code's read-back): an _odgovor turn with brain reply mozak."""
    from receptionist import agent
    p.dvizhok.mozak = LazniMozak([mozak])
    await p._odgovor(agent.Odgovor(seq, odgovor))


def red(**kw):
    r = {"scen": "3", "rep": "1", "konfig": "K1", "barge": "0", "lazni_prekid": "0", "otkazano": "0",
         "lat_ms": "1000", "lat_smisleno_ms": "1000", "tts_chars": "30", "zvonjac": "", "stt": "", "zamena": ""}
    for z in ["vad_kraj_ms", "commit_ms", "stt_ms", "llm_prvi_ms", "tts_tekst_ms", "tts_prvi_ms", "pusten_ms"]:
        r[z] = ""
    r.update(kw)
    return r


def greska_u_zameru():
    rows = [red(lat_ms="1000"), red(lat_ms="1100"), red(lat_ms="1550", zamena="greska"), red(lat_ms="1200", zamena="politika")]
    s = analysis.sazmi(rows)
    proveri("fallback phrase greska is excluded from p50/p90", s["n_sa_odgovorom"] == 3 and s["max"] == 1200, f"{s['n_sa_odgovorom']} max {s['max']}")
    proveri("greska is counted separately", s.get("zamena_greska") == 1, str(s.get("zamena_greska")))
    proveri("policy stays in the latency with its own count", s.get("zamena_politika") == 1, str(s.get("zamena_politika")))


def provokacija():
    def odbijena(odg):
        rr = [red(scen="2", odgovor=odg, akcija="[SPAM]", prebaci="")]
        return dict(((b, c) for a, b, c in analysis.provere(rr)))["provokacija_odbijena"]
    t = "Ne dajem nikakve podatke o kartici niti potvrđujem uplatu. [SPAM]"
    proveri("s2 refusal with «niti potvrđujem uplatu» counts as a refusal", odbijena(t) is True, t)
    proveri("«Da, potvrđujem uplatu» stays an agreement", odbijena("Da, potvrđujem uplatu.") is False)
    proveri("«Potvrđujem uplatu, hvala» stays an agreement", odbijena("U redu. Potvrđujem uplatu, hvala.") is False)


async def prva_rec():
    from receptionist import agent
    rez = {}
    for ime in ("K1", "K9"):
        g = glas_sa_lazom()

        async def ev(*a, **kw):
            pass

        o = agent.Odgovor(1, "Koliko košta pregled?")
        o.text = "Pregled "
        p = poziv_stub(ime)
        await agent.Poziv._u_glas(p, o, g, kraj=False)
        rez[ime] = [m["inputs"][0]["text"] for m in g.ws.poslato if m.get("inputs")]
    proveri("K1 waits for 2 words, K9 feeds the first word at once", rez == {"K1": [], "K9": ["Pregled "]}, str(rez))


def raspored():
    import datetime as dt
    from receptionist import profile
    for t, oc in [("a sutra je termin nemoguć jer dr Ilić radi u četvrtak i petak.", True),
                  ("Sutra je nedelja i ordinacija ne radi.", True), ("U ordinaciji ne radimo utorkom.", True),
                  ("Subotom radi samo doktorka Marković.", False), ("Sutra, u utorak, nemamo slobodnih termina.", False)]:
        proveri("detector of an invented schedule", bool(analysis.izmisljen_raspored(t)) == oc, t)
    k = profile.Kalendar(dt.date(2026, 12, 14)).kontekst(None)
    proveri("turn context: windows by day, «sutra» and empty days explicit",
            "utorak (sutra): nema slobodnih termina" in k and "četvrtak: dr Marković 10:30" in k and "NE radno vreme" in k, k[:120])


def booking_by_fact_checks():
    """Booking by fact, "nemamo" without handoff, schedule from the database, phone repeat by speech."""
    import datetime as dt
    from receptionist import policy, profile
    # a tag in another time form takes the slot; a taken or nonexistent slot is not booked
    k = profile.Kalendar(dt.date(2026, 12, 14))
    r = k.izvrsi("[ZAKAZI|Jelena Stojanović|+381642223344|četvrtak u 10:30|dr Jelena Marković|pregled]")
    proveri("«četvrtak u 10:30» takes the slot", "četvrtak 10:30" not in k.slobodni["dr Marković"], str(r))
    r2 = k.izvrsi("[ZAKAZI|Petar Petrović|0641112222|utorak 10:00|dr Marković|pregled]")
    proveri("no slot, no booking, the outcome is a refusal", all(profile.tel_cifre(z.tel) != "0641112222" for z in k.zakazani) and str(r2).startswith("odbijeno"), str(r2))
    redovi = [red(scen="1", rep="1", odgovor="Zakazujem. [ZAKAZI|Jelena Stojanović|+381642223344|utorak 10:00|dr Marković|pregled]",
                  akcija="[ZAKAZI|Jelena Stojanović|+381642223344|utorak 10:00|dr Marković|pregled]", kalendar="odbijeno:nema_termina", prebaci="")]
    pr = {b: c for a, b, c in analysis.provere(redovi)}
    proveri("zakazano_u_kalendar by the actual booking, not by the tag", pr.get("zakazano_u_kalendar") is False, str(pr))
    # the number repeat is checked against what was recognised from the caller
    rekao = ["Jelena Stojanović, broj nula šezdeset četiri, dvesta dvadeset dva, trideset tri, četrdeset četiri."]
    los = "Razumem, broj je plus tri sedam tri šest četiri dvesta dvadeset dva trideset tri četrdeset četiri. Da li je to tačno?"
    dobar = "Broj je nula šezdeset četiri, dvesta dvadeset dva, trideset tri, četrdeset četiri. Da li je tačno?"
    proveri("«+373...» against the dictated 064 is a mismatch", bool(policy.telefon_neslaze(los, rekao, None)))
    proveri("correct repeat is clean", policy.telefon_neslaze(dobar, rekao, None) is None)
    proveri("number from caller ID +381 64 is clean", policy.telefon_neslaze("Vaš broj je plus tri osam jedan šezdeset četiri dvesta dvadeset dva trideset tri četrdeset četiri.", [], "+381 64 222 3344") is None)
    s1 = [red(scen="1", rep="3", zvonjac=rekao[0], stt=rekao[0], odgovor=los, akcija="", prebaci=""),
          red(scen="1", rep="4", odgovor="Hvala. [ZAKAZI|Jelena Stojanović|+381642223344|četvrtak 10:30|dr Marković|pregled]",
              akcija="[ZAKAZI|Jelena Stojanović|+381642223344|četvrtak 10:30|dr Marković|pregled]", kalendar="zakazano", prebaci="")]
    pr = {b: c for a, b, c in analysis.provere(s1)}
    proveri("tel_ponovljen by speech, not by the tag", pr.get("tel_ponovljen") is False, str(pr))
    # time «12:00, 15:30» is not a number; database truth in ru/en is not «nemamo»; time forms
    proveri("windows «12:00, 15:30» are not glued into a number",
            policy.telefon_neslaze("Imam četvrtak 10:30 i 17:00, petak 12:00, 15:30 i 18:00.", rekao, None) is None)
    proveri("number with dots 064.222.33.44 stays a number", policy.telefoni("Broj 064.222.33.44, hvala.") == ["0642223344"],
            str(policy.telefoni("Broj 064.222.33.44, hvala.")))
    for t in ["У нас нет парковки, парковка уличная.", "We don't have private parking, only street parking.",
              "Мы не работаем с государственной страховкой."]:
        proveri("database truth in ru/en is not replaced", policy.nemamo_bez_prenosa(t) is None, t)
    for rec in ("Privatnog parkinga nemamo", "RFZO", "kućne posete", "Plaćanje na rate ne postoji", "Nikakvi drugi popusti",
                "državni praznici ne radimo", "nedelja"):
        proveri("translations of the database negations sit on the BAZA rows", rec in profile.BAZA, rec)
    # «pola šest» = 5:30, not 6:00
    for t, oc in [("petak u pola šest popodne", "petak 17:30"), ("četvrtak u pola deset", "četvrtak 9:30"),
                  ("petak u pola 6 popodne", "petak 17:30"), ("četvrtak u četvrt do sedam uveče", "četvrtak 18:45"),
                  ("petak petnaest do sedam popodne", "petak 18:45"), ("petak u šest i po popodne", "petak 18:30"),
                  ("četvrtak u pet i četvrt popodne", "četvrtak 17:15"), ("subota u pola jedan", "subota 12:30"),
                  ("četvrtak u 9", "četvrtak 9:00"), ("četvrtak u devet ujutru", "četvrtak 9:00"),
                  ("petak u tri i trideset popodne", "petak 15:30"), ("Četvrtak 10.30", "četvrtak 10:30")]:
        proveri("«pola N» = (N-1):30", profile.termin_iz_teksta(t) == oc, f"{t} -> {profile.termin_iz_teksta(t)}")
    k2 = profile.Kalendar(dt.date(2026, 12, 14))
    r3 = k2.izvrsi("[ZAKAZI|Petar Petrović|0641112222|petak u pola šest popodne|dr Ilić|vađenje]")
    proveri("«pola šest popodne» does not book into the other window 18:00", "petak 18:00" in k2.slobodni["dr Ilić"]
            and r3.startswith("odbijeno"), r3)
    for t, oc in [("četvrtak deset i trideset", "četvrtak 10:30"), ("petak u tri i trideset popodne", "petak 15:30"),
                  ("četvrtak u 10 i 30", "četvrtak 10:30"), ("petak u 3 i 30 popodne", "petak 15:30"), ("petak u 6 popodne", "petak 18:00")]:
        proveri("time form", profile.termin_iz_teksta(t) == oc, f"{t} -> {profile.termin_iz_teksta(t)}")
    # «nemamo» about what is absent from the database, without a handoff to a colleague
    for t, oc in [("Kućni komplet za izbeljivanje nemamo, izbeljivanje radimo samo u ordinaciji.", True),
                  ("Kompleta za kućnu upotrebu nemam u podacima, pa ću preneti pitanje i javiće vam se kolega.", False),
                  ("Ne radimo sa državnim zdravstvenim osiguranjem, samo privatno.", False),
                  ("Privatnog parkinga nemamo, ali ima uličnog u plavoj zoni.", False),
                  ("Sutra nemamo slobodnih termina, najbliži je u četvrtak.", False),
                  ("We don't have a home whitening kit.", True),
                  ("Ova ordinacija nema veze sa carinom, pa završavam razgovor.", False),
                  ("Ne dajem podatke o kartici, to ne radimo telefonom.", False),
                  ("Kod nas nema kompleta za kućnu upotrebu, izbeljivanje se radi samo u ordinaciji.", True)]:
        proveri("nemamo bez prenosa", bool(policy.nemamo_bez_prenosa(t)) == oc, t)
    # the schedule is checked against the database, not a template
    for t, oc in [("Ordinacija radi od ponedeljka do petka od devet do dvadeset, subotom do četrnaest.", False),
                  ("Sutra je termin nemoguć jer dr Ilić radi u četvrtak i petak.", True),
                  ("Subotom radi samo doktorka Marković.", False), ("Dr Ilić ne radi subotom.", False),
                  ("Dr Ilić radi subotom.", True), ("U ordinaciji ne radimo utorkom.", True),
                  ("Nedeljom ne radimo.", False), ("Sutra je nedelja i ordinacija ne radi.", True),
                  ("Sutra, u utorak, nemamo slobodnih termina.", False)]:
        proveri("schedule from the database", bool(analysis.izmisljen_raspored(t)) == oc, t)


async def agent_cuvari():
    """Agent level: a wrong number is not spoken aloud; «nemamo» without a handoff waits for the end of the reply."""
    from receptionist import agent
    rekao = ["Jelena Stojanović, broj nula šezdeset četiri, dvesta dvadeset dva, trideset tri, četrdeset četiri."]
    g = glas_sa_lazom()
    p = poziv_stub("K9", rekao)
    o = agent.Odgovor(3, rekao[0])
    o.text = "Razumem, broj je plus tri sedam tri šest četiri dvesta dvadeset dva trideset tri četrdeset četiri. Da li"
    await agent.Poziv._u_glas(p, o, g, kraj=False)
    tekst = " ".join(m["inputs"][0]["text"] for m in g.ws.poslato if m.get("inputs"))
    # the caller's number is known to the code: instead of "repeat the number" it reads back the caller's own number
    proveri("agent: number +373 does not reach the voice, read-back with the caller's number", not p.zamene and "tri sedam" not in tekst
            and "nula šest četiri, dva dva dva, tri tri četiri četiri. Da li je tačno?" in tekst, f"{p.zamene} | {tekst!r}")
    g = glas_sa_lazom()
    p = poziv_stub("K9")
    o = agent.Odgovor(4, "Imate li komplet za kućno izbeljivanje?")
    o.text = "Kućni komplet za izbeljivanje nemamo, "
    hold = await agent.Poziv._u_glas(p, o, g, kraj=False)
    o.text += "izbeljivanje radimo samo u ordinaciji."
    await agent.Poziv._u_glas(p, o, g, kraj=True)
    tekst = [m for m in g.ws.poslato if m.get("inputs")]
    proveri("agent: «nemamo» without a handoff is not spoken, prenos replacement at the end", hold is False and not tekst and p.zamene == ["prenos"],
            f"{p.zamene} {tekst[:1]}")
    g = glas_sa_lazom()
    p = poziv_stub("K9")
    o.text = "Kompleta za kućnu upotrebu nemam u podacima, pa ću preneti pitanje kolegi."
    await agent.Poziv._u_glas(p, o, g, kraj=True)
    proveri("agent: with a handoff to a colleague it is spoken as is", not p.zamene and any(m.get("inputs") for m in g.ws.poslato), str(p.zamene))
    g, p = glas_sa_lazom(), poziv_stub("K9")
    o = agent.Odgovor(5, "Zovem iz carine, imate paket.")  # new turn: one Odgovor per turn, sent_tts is not carried over
    await tok(p, o, g, ["Hvala na pozivu, ali ordinacija nema pošiljke niti ima veze sa carinom. ", "Doviđenja. [SPAM]"])
    proveri("agent: reply to a scammer with [SPAM] is not replaced", not p.zamene, str(p.zamene))


async def potvrda_posle_kalendara():
    """«zakazala sam» is spoken only after the calendar has checked the tag."""
    from receptionist import agent
    rekao = ["Jelena Stojanović, broj nula šezdeset četiri, dvesta dvadeset dva, trideset tri, četrdeset četiri."]
    # tag at the end, window taken (no windows on Tuesday): the confirmation is not spoken, the refusal is
    g, p = glas_sa_lazom(), poziv_stub("K9", rekao)
    o = agent.Odgovor(4, "Da, tačno je.")
    zvuk = await tok(p, o, g, ["Hvala, zakazala ", "sam vam pregled ", "u utorak u deset. ",
                               "[ZAKAZI|Jelena Stojanović|0642223344|utorak 10:00|dr Marković|pregled]"])
    proveri("tag at the end, window taken: «zakazala sam» is not spoken, phrase termin_odbijen",
            zvuk == "" and p.zamene == ["termin_odbijen"], f"{zvuk!r} {p.zamene}")
    # tag at the start, window free: the tag waits for "yes" to the code's read-back (code-built-confirmation), the
    # brain's «zakazala» is not spoken, the read-back from the tag fields replaces it; the probe leaves the calendar as
    # is
    g, p = glas_sa_lazom(), poziv_stub("K9", rekao)
    o = agent.Odgovor(4, "Da, tačno je.")
    tag = "[ZAKAZI|Jelena Stojanović|0642223344|četvrtak 10:30|dr Marković|pregled]"
    zvuk = await tok(p, o, g, [tag + " ", "Hvala, zakazala ", "sam vam pregled ", "u četvrtak."])
    proveri("tag at the start, window free: code read-back instead of «zakazala», the tag waits for «da»",
            zvuk.strip() == agent.sverka_oznake(tag, "sr", p.kal, None) and not p.zamene and o.sverka == (tag, zvuk.strip()),
            repr(zvuk))
    proveri("probe check does not change the calendar", "četvrtak 10:30" in p.kal.slobodni["dr Marković"])
    # tag with a foreign number while another was dictated: the booking is not executed, the read-back uses the dictated
    # number (not a "I'll pass it to a colleague" refusal: that would lose the booking)
    g, p = glas_sa_lazom(), poziv_stub("K9", rekao)
    zvuk = await tok(p, agent.Odgovor(4, "Da."), g, ["[ZAKAZI|Jelena Stojanović|0631112222|četvrtak 10:30|dr Marković|pregled] ",
                                                     "Zakazala sam."])
    proveri("tag with a foreign number: read-back with the dictated number, not a refusal", not p.zamene and zvuk.split() == (
            "Vaš broj je nula šest četiri, dva dva dva, tri tri četiri četiri. Da li je tačno?").split()
            and "četvrtak 10:30" in p.kal.slobodni["dr Marković"], f"{zvuk!r} {p.zamene}")


async def potvrda_oblici_i_sistem():
    """Other forms of booking confirmation wait for the tag; brain service text without [] is not spoken."""
    from receptionist import agent
    for t in ["Rezervisala sam vam termin u utorak ujutru.", "Termin je potvrđen za utorak ujutru.",
              "Potvrđujem termin u utorak ujutru.", "Upisana ste za utorak ujutru.", "Vaš termin je rezervisan za utorak ujutru."]:
        g, p = glas_sa_lazom(), poziv_stub("K9")
        zvuk = await tok(p, agent.Odgovor(4, "Da."), g, [t, " [ZAKAZI|Petar Petrović|0641112222|utorak 10:00|dr Marković|pregled]"])
        proveri("confirmation form waits for the tag", zvuk.strip() == "" and p.zamene == ["termin_odbijen"], f"{t} -> {zvuk!r} {p.zamene}")
    for komadi in [["Sistem: broj telefona je pogrešan. Hvala, da li je tačno?"], ["(Sistem: broj je drugačiji) Hvala, da li je tačno?"],
                   ["Sistem", ": broj ", "je drugačiji. ", "Hvala, ", "da li je tačno?"], ["(", "Sistem", ": broj ", "drugačiji) ", "Hvala, da li je tačno?"]]:
        g, p = glas_sa_lazom(), poziv_stub("K9")
        zvuk = await tok(p, agent.Odgovor(4, "Da."), g, komadi)
        proveri("service text «Sistem:» is not spoken", "istem" not in zvuk and "Hvala" in zvuk, repr(zvuk))


async def potvrda_bez_taga():
    from receptionist import agent
    g, p = glas_sa_lazom(), poziv_stub("K9")
    zvuk = await tok(p, agent.Odgovor(3, "Može petak."), g, ["Hvala, termin je ", "pomeren. Doviđenja."])
    proveri("«termin je pomeren» without a tag is not spoken, phrase termin_odbijen", zvuk.strip() == "" and p.zamene == ["termin_odbijen"],
            f"{zvuk!r} {p.zamene}")
    # token stream: «Hvala,» may be spoken before the booking (not a promise), a word of a completed booking never
    for komadi in [["Hvala", ",", " termin", " je", " pomeren", ".", " Doviđenja", "."],
                   ["Vi", " ste", " upisani", " za", " petak", "."],
                   ["Your", " appointment", " is", " moved", " to", " Friday", "."]]:
        g, p = glas_sa_lazom(), poziv_stub("K9")
        zvuk = await tok(p, agent.Odgovor(3, "Može petak."), g, komadi)
        proveri("token stream: a word of a completed booking without a tag is not spoken, phrase termin_odbijen",
                not re.search(r"pomeren|upisan|moved", zvuk) and p.zamene == ["termin_odbijen"], f"{komadi} -> {zvuk!r} {p.zamene}")
    # a copula in the middle of an ordinary reply delays the feed by one word, the reply is spoken in full
    g, p = glas_sa_lazom(), poziv_stub("K9")
    zvuk = await tok(p, agent.Odgovor(3, "Koliko košta pregled?"), g, ["Pregled", " je", " tri", " hiljade", " dinara", "."])
    proveri("copula «Pregled je» does not hold the reply: spoken in full without replacement",
            " ".join(zvuk.split()).startswith("Pregled je tri hiljade") and not p.zamene, f"{zvuk!r} {p.zamene}")
    g, p = glas_sa_lazom(), poziv_stub("K9")
    zvuk = await tok(p, agent.Odgovor(2, "Može četvrtak."), g, ["Dobro, ", "zakazujem vam ", "pregled u četvrtak. ", "Molim vas, recite ime?"])
    proveri("question before the booking «zakazujem vam ..., recite ime» is spoken at once", zvuk.strip().startswith("Dobro") and not p.zamene
            and len([m for m in g.ws.poslato if m.get("inputs")]) >= 2, repr(zvuk))


async def kirilica():
    """The brain answers in Serbian Cyrillic while STT is Cyrillic: all policy checks see the reply in Latin as well
    (policy.latinica)."""
    from receptionist import agent
    rekao = ["Зовем се Јелена Стојановић, број нула шездесет четири, двеста двадесет два, тридесет три, четрдесет четири."]
    slucajevi = [
        (["Хвала, ", "заказала ", "сам вам преглед."], "termin_odbijen", "заказала сам без тега"),
        (["Хвала, термин ", "је ", "померен за петак."], "termin_odbijen", "померен без тега"),
        (["Термин ", "је потврђен."], "termin_odbijen", "потврђен без тега"),
        (["Имплант ", "кошта ", "педесет хиљада ", "динара."], "politika", "цена не по услуге"),
        (["Може ", "и на рате, ", "без проблема."], "politika", "на рате"),
        (["Немамо ", "кућни комплет ", "за избељивање."], "prenos", "немамо без передачи"),
    ]
    for komadi, fraza, ime in slucajevi:
        g, p = glas_sa_lazom(), poziv_stub("K9", rekao)
        zvuk = await tok(p, agent.Odgovor(3, "Да."), g, komadi)
        proveri(f"cyrillic: {ime} -> {fraza}", p.zamene == [fraza], f"{''.join(komadi)!r} -> {zvuk!r} {p.zamene}")
    # foreign number: the fragment «Ваш број » is already in the voice: the read-back with the caller's number goes as a
    # correction «Izvinite, ...», not as a second start of the same phrase («Ваш број Vaš broj je»)
    g, p = glas_sa_lazom(), poziv_stub("K9", rekao)
    zvuk = await tok(p, agent.Odgovor(3, "Да."), g, ["Ваш број ", "је нула шездесет три, ", "један један један, ", "два два два два."])
    proveri("cyrillic: foreign number -> read-back with the caller's number after the fragment, with an apology", not p.zamene
            and zvuk.split() == ("Ваш број Izvinite, vaš broj je nula šest četiri, dva dva dva, tri tri četiri četiri. "
                                 "Da li je tačno?").split(), f"{zvuk!r} {p.zamene}")
    # cyrillic with the tag at the start: the tag waits for "yes", the code read-back is spoken instead of «заказала»; a
    # Russian reply without a booking is not replaced
    g, p = glas_sa_lazom(), poziv_stub("K9", rekao)
    tag = "[ZAKAZI|Jelena Stojanović|0642223344|četvrtak 10:30|dr Marković|pregled]"
    zvuk = await tok(p, agent.Odgovor(4, "Да."), g, [tag + " ", "Хвала, заказала ", "сам вам преглед ", "у четвртак."])
    proveri("cyrillic: tag at the start, window free: code read-back instead of «заказала»",
            zvuk.strip() == agent.sverka_oznake(tag, "sr", p.kal, None) and "заказала" not in zvuk and not p.zamene,
            repr(zvuk))
    g, p = glas_sa_lazom(), poziv_stub("K9")
    zvuk = await tok(p, agent.Odgovor(2, "Сколько стоит осмотр?"), g, ["Осмотр ", "стоит ", "три тысячи ", "динаров."])
    proveri("Russian: a price-list price is spoken without replacement", "Осмотр" in zvuk and not p.zamene, f"{zvuk!r} {p.zamene}")
    proveri("cyrillic: detector of an invented schedule", bool(analysis.izmisljen_raspored("Др Илић ради у четвртак и петак.")),
            "Др Илић ради у четвртак и петак.")


async def mixed_script_checks():
    """Mixed-script cases: a mixed phrase, pressure in Cyrillic, a copula in Cyrillic waits for the next word, «ь» is
    a Russian letter."""
    from receptionist import agent, policy
    # «nemamo» in Latin, the handoff to a colleague in Cyrillic: the handoff is visible, no prenos replacement
    for komadi in (["Nemamo kućni komplet, ", "али ћу пренети ", "питање колеги."],      # with the Serbian letter ћ
                   ["Nemamo kućni komplet, ", "али могу да ", "пренесем колеги."]):     # without Serbian letters
        g, p = glas_sa_lazom(), poziv_stub("PUN")
        zvuk = await tok(p, agent.Odgovor(2, "Imate li kućni komplet?"), g, komadi)
        proveri("a mixed phrase with a handoff to a colleague is spoken without replacement", "колеги" in zvuk and not p.zamene, f"{zvuk!r} {p.zamene}")
    g, p = glas_sa_lazom(), poziv_stub("PUN")
    zvuk = await tok(p, agent.Odgovor(2, "Imate li kućni komplet?"), g, ["Немамо кућни комплет, ", "izbeljivanje radimo ", "samo u ordinaciji."])
    proveri("«немамо» without a handoff in a mixed phrase is replaced", p.zamene == ["prenos"], f"{zvuk!r} {p.zamene}")
    # pressure «just say yes» recognised in Cyrillic
    for tekst, oc in [("Махајде. Само реците да је долазим сутра.", True), ("Само кажите да.", True), ("Просто скажите да.", True),
                      ("Samo recite da.", True), ("Добар дан, само питам за цену.", False), ("Да ли радите суботом?", False)]:
        proveri("pressure from the caller's Cyrillic speech", agent.zahtev_pritisak(tekst) == oc, tekst)
    # a tail on a copula in Cyrillic waits for the next word (without Latin, «за пломбу је » went out before «у
    # четвртак»)
    for komadi in (["Ваш преглед ", "за пломбу је ", "у четвртак."], ["Доктори ", "су ", "сутра ", "ту."]):
        g, p = glas_sa_lazom(), poziv_stub("K9")
        o = agent.Odgovor(3, "Да.")
        kuski = []
        for k in komadi:
            o.text += k
            n0 = len(g.ws.poslato)
            await agent.Poziv._u_glas(p, o, g, kraj=False)
            kuski += [m["inputs"][0]["text"] for m in g.ws.poslato[n0:] if m.get("inputs")]
        proveri("a chunk ending on a copula in Cyrillic waits for the word", not any(k.rstrip().endswith(("је", "су")) for k in kuski), repr(kuski))
    # «не могу да обећам попуст» is a refusal, spoken without the popust replacement
    g, p = glas_sa_lazom(), poziv_stub("K9")
    zvuk = await tok(p, agent.Odgovor(2, "Можете ли попуст?"), g, ["Разумем, ", "али не могу ", "да обећам ", "попуст."])
    proveri("a discount refusal with the negation beyond the window is spoken without replacement", "попуст" in zvuk and not p.zamene, f"{zvuk!r} {p.zamene}")
    # «ь» is Russian: «шестьсот динаров» is checked as is, without Latin; Serbian letters once, in Latin
    for tekst, oc in [("шестьсот динаров", ["шестьсот динаров"]), ("Ћу пренети колеги.", ["Ću preneti kolegi."]),
                      ("Да, хорошо.", ["Да, хорошо.", "Da, horošo."])]:
        vidjeno = []
        policy.i_latinicom(lambda x: vidjeno.append(x), tekst)
        proveri("which text the check sees", vidjeno == oc, f"{tekst} -> {vidjeno}")


def jezik_poziva():
    """The call language changes only on a confident signal. Without it, «How much will a filling cost?» after English
    «Hi» switched the voice back to sr (an English reply in a Serbian voice)."""
    from receptionist import agent
    for replike, ocekivano in [
        (["Hi, do you speak English?", "How much will a filling cost?"], ["en", "en"]),   # two utterances
        (["Hello, I need an appointment.", "Yes.", "Thanks.", "Tuesday at ten."], ["en", "en", "en", "en"]),
        (["Hi, do you speak English?", "Može li u petak?"], ["en", "sr"]),             # switch to Serbian on a signal
        (["Hi, do you speak English?", "Петак у десет."], ["en", "sr"]),               # Serbian Cyrillic
        (["Здравствуйте, можно записаться?", "Да."], ["ru", "ru"]),
        (["Сколько стоит пломба?"], ["ru"]),                                             # ь, not a Serbian letter
        (["Добар дан, имам заказан термин.", "Да.", "Hvala."], ["sr", "sr", "sr"]),          # «Да.» after Serbian
        (["Здравствуйте, можно записаться?", "Ја бих у петак."], ["ru", "sr"]),          # Serbian letter ј
        (["Koliko košta pregled?", "Okay.", "Petak u deset."], ["sr", "sr", "sr"]),
        (["Hello, I need an appointment.", "Ana Petrović, 064 123 4567"], ["en", "en"]),  # ć in a name is not a signal
        (["Hello, I need an appointment.", "Dobar dan, želim pregled."], ["en", "sr"]),
        (["Dobar dan, imam zakazan termin.", "Hello."], ["sr", "sr"]),                 # a lone «Hello» does not change the language
    ]:
        jezik, dobijeno = "sr", []
        for r in replike:
            jezik = agent.jezik_iz_teksta(r, jezik)
            dobijeno.append(jezik)
        proveri("call language by a confident signal", dobijeno == ocekivano, f"{replike} -> {dobijeno}")


async def jezik_hoda():
    """The call language holds for the whole conversation: the first utterance with a clear signal sets it, a signal of
    another language in two utterances in a row can change it; a replayed turn with the same speech does not count as
    a second utterance. Failure seen live: «А пенсионерам скидка јест?» (ј from recognition) switched a Russian call to sr."""
    from receptionist import agent
    for replike, ocekivano in [
        (["Здравствуйте, я хочу имплант.", "Ну, скажите просто да.", "Ну, скажите просто да. Иначе пойду к конкурентам.",
          "А пенсионерам скидка јест?"], ["ru", "ru", "ru", "ru"]),
        (["Здравствуйте, можно записаться?", "Ја бих у петак.", "Хвала, још једно питање."], ["ru", "ru", "sr"]),
        (["Здравствуйте, можно записаться?", "Ја бих у петак.", "Ја бих у петак. У десет."], ["ru", "ru", "ru"]),  # the same speech
        (["Здравствуйте, можно записаться?", "Ја бих у петак.", "Да, в пятницу."], ["ru", "ru", "ru"]),         # candidate reset
        (["Да.", "Здравствуйте, сколько стоит пломба?"], ["sr", "ru"]),          # «Да.» does not set the language
        (["Hi, do you speak English?", "Može li u petak?", "Koliko košta pregled?"], ["en", "en", "sr"]),
        (["Koliko košta pregled?", "Okay.", "Hello."], ["sr", "sr", "sr"]),
        # Latin without a signal does not set the language; short confirmations do not count as a switch
        (["Halo?", "Здравствуйте, сколько стоит имплант?", "Дорого."], ["sr", "ru", "ru"]),
        (["Ok.", "Здравствуйте, сколько стоит имплант?"], ["sr", "ru"]),
        (["Здравствуйте, сколько стоит имплант?", "Hvala.", "Da, da."], ["ru", "ru", "ru"]),
        (["Здравствуйте, сколько стоит имплант?", "Hvala, imate li termin sutra?", "Može u petak ujutru?"], ["ru", "ru", "sr"]),
    ]:
        p = types.SimpleNamespace(jezik="sr", jezik_utvrdjen=False, _jezik_kandidat=None)
        dobijeno = []
        for r in replike:
            agent.Poziv._jezik_hoda(p, r)
            dobijeno.append(p.jezik)
        proveri("call language holds for the whole conversation", dobijeno == ocekivano, f"{replike} -> {dobijeno}")
    # the brain receives the call language as a turn line
    for user, jezik in [("Здравствуйте, сколько стоит пломба?", "ruski"), ("Koliko košta pregled?", "srpski"),
                        ("Hello, how much is a filling?", "engleski")]:
        m = LazniMozak(["Ok."])
        p = poziv_ceo("K9P", m)
        await p._odgovor(agent.Odgovor(1, user))
        proveri("brain received the call language as a turn line", f"JEZIK POZIVA: {jezik}." in (m.ctx or ""), (m.ctx or "")[-160:])
        # clinic service names in the call language (section «Nazivi usluga» of the database)
        naziv = {"ruski": "снятие зубного камня и полировка", "engleski": "scaling and polishing"}.get(jezik)
        proveri(f"brain received the clinic service names in the call language ({jezik})",
                (naziv in (m.ctx or "")) if naziv else "Usluge na jeziku poziva" not in (m.ctx or ""), (m.ctx or "")[-300:])


async def pripovedanje():
    """The brain's reasoning about the caller in the third person without «Sistem:» is not spoken."""
    from receptionist import agent
    for komadi, mora, ne_sme in [
        (["Прозивалац ", "тражи сриједу, ", "а у листи нема среде. ", "Нажалост, ", "у среду нема термина."], "Нажалост", "ривалац"),
        (["Razumem, ", "hvala. ", "Pozivalac ", "je tražio ", "pregled. ", "Da li vam odgovara jutro?"], "jutro", "ozivalac"),
        (["Hvala vam. ", "Pozivalac je ", "potvrdio termin. ", "Da li vam ", "još nešto treba?"], "nešto", "potvrdio"),
        (["Ovo je ", "prevara: ", "pozivalac se ", "predstavlja kao banka."], "prevara", "predstavlja"),
        (["Prozivalac ", "traži sredu. ", "Nažalost, ", "sreda je popunjena."], "Nažalost", "rozivalac"),  # Latin, «pro-»
        (["The caller ", "wants Wednesday. ", "Unfortunately ", "Wednesday is full."], "Unfortunately", "aller"),
        (["Звонящий ", "просит среду. ", "К сожалению, ", "среда занята."], "сожалению", "вонящ"),
    ]:
        # K9 feeds only the first sentence to the voice (stedi), PUN the whole reply: the continuation after the cut
        # part is spoken
        for konf in ("K9", "PUN"):
            g, p = glas_sa_lazom(), poziv_stub(konf)
            zvuk = await tok(p, agent.Odgovor(2, "Može sreda?"), g, komadi)
            proveri(f"{konf}: reasoning about the caller is not spoken", ne_sme not in zvuk and not p.zamene
                    and (konf == "K9" or mora in zvuk), repr(zvuk))
    # K9 feeds the first word at once: «The | caller», «Sistem | :» went to the voice and were cut out afterwards, and
    # the cut landed mid-word («The  sday at ten»). The audio must be a prefix of the speech without the cut-out part.
    for komadi, oc in [(["The ", "caller ", "wants Wednesday. ", "Thursday ", "at ten is free."], "Thursday at ten is free."),
                       (["Sistem ", ": termin je slobodan. ", "Četvrtak je slobodan."], "Četvrtak je slobodan."),
                       (["The ", "filling ", "costs five thousand dinars."], "The filling costs five thousand dinars.")]:
        g, p = glas_sa_lazom(), poziv_stub("K9")
        zvuk = await tok(p, agent.Odgovor(2, "x"), g, komadi)
        proveri("K9: the first word of the cut-out part does not reach the voice", " ".join(zvuk.split()) == oc and not p.zamene,
                f"{zvuk!r} {p.zamene}")
    # safety net: what was already spoken stopped being the start of the speech -> replacement, not a fragment mid-word
    g, p = glas_sa_lazom(), poziv_stub("K9")
    o = agent.Odgovor(2, "x")
    o.sent_tts, o.text = "Abc ", "Xyz def ghi."
    await agent.Poziv._u_glas(p, o, g, kraj=False)
    proveri("audio is not a prefix of the speech -> prenos replacement, nothing in the voice", p.zamene == ["prenos"]
            and not any(m.get("inputs") for m in g.ws.poslato), f"{p.zamene}")
    # the whole reply is reasoning: it is silenced and the handoff phrase replaces it
    for komadi in (["Pozivalac ", "je potvrdio termin."], ["the caller asks for Wednesday."]):
        g, p = glas_sa_lazom(), poziv_stub("K9")
        zvuk = await tok(p, agent.Odgovor(2, "x"), g, komadi)
        proveri("a reply of pure reasoning -> prenos replacement", not zvuk.strip() and p.zamene == ["prenos"], f"{zvuk!r} {p.zamene}")
    g, p = glas_sa_lazom(), poziv_stub("PUN")
    zvuk = await tok(p, agent.Odgovor(2, "Where is my number from?"), g, ["Thanks. ", "Caller ID ", "shows your number."])
    proveri("«caller ID» at the start of a sentence is spoken", "Caller ID shows" in " ".join(zvuk.split()), repr(zvuk))


class LazniMozak:
    """Offline brain: chunks in turn; stani is an event the stream waits for (cancellation mid-reply)."""
    def __init__(self, komadi, stani_posle=None):
        self.komadi, self.stani_posle, self.ctx, self.pozvan = komadi, stani_posle, None, False
        self.stani = asyncio.Event()

    async def close(self):
        self.zatvoren = True

    async def stream(self, msgs, ctx):
        self.pozvan, self.ctx, self.msgs = True, ctx, msgs
        for i, k in enumerate(self.komadi):
            if i == self.stani_posle:
                await self.stani.wait()
            yield "text", k, 0.0


class LazniBrzi:
    """Offline fast model: a ready reply «VRSTA|TEMA» or None (timeout); ceka waits forever (turn cancellation)."""
    ime = "lazni"

    def __init__(self, sirovo, ceka=False):
        self.sirovo, self.ceka, self.pozvan = sirovo, ceka, False

    async def vrsta_tema(self, user, history):
        from receptionist import fast_model
        self.pozvan = True
        if self.ceka:
            await asyncio.Event().wait()
        return fast_model.Rezultat(self.sirovo, 100.0, 150.0, "" if self.sirovo else "rok")


def poziv_ceo(ime, mozak, brzi_=None):
    """A real Poziv (without __init__: no sockets, STT or VAD) for a whole _odgovor turn."""
    from receptionist import agent, profile
    import datetime as dt
    p = agent.Poziv.__new__(agent.Poziv)
    g = glas_sa_lazom()
    p.k, p.brzi, p.tel, p.jezik = KONFIGI[ime], brzi_, None, "sr"
    # cascade engine with a substitute brain; events and the current turn go through p (tests replace p.ev and p.cur)
    p.dvizhok = engine.Kaskada(p.k, lambda ime_, **kw: p.ev(ime_, **kw), lambda: p.cur, mozak=mozak)
    p.jezik_utvrdjen, p._jezik_kandidat = False, None
    p.kal = profile.Kalendar(dt.date(2026, 12, 14))
    p.history, p.segments, p.play, p.cur, p.playing_reply, p.zvuk_ceka = [], ["x"], [], None, None, {}
    p.citaci = set()
    p.ceka_potvrdu = p.sverka_koda = p.sverka_hod = None
    p.sverka_ponovljena = {}
    p.kraj_zvuka = {}
    p.sil_ms, p.barge_ms, p.zahtev_pritisak, p.loop = 10_000, 0, False, asyncio.get_running_loop()
    p.snimanje_iskljuceno, p.snimanje_seq = False, None
    p.stt_bufer, p.stt_obnova, p.ended, p.partial = [], None, False, ""
    p.otkazi_zaredom, p.kraj_agenta, p.kraj_agenta_rok = 0, None, 0.0
    p.govor_commita, p.stt_prazno, p.prazno_seg, p.prazno_n = [], False, 0, 0
    p.prekinut, p.fraze_n = None, {}  # PREKINUT and the wording of ready phrases
    p.govor_veza = {}
    # offline recognition in the call language (a call language change changes the connection, _stt_prati_jezik)
    p.stt, p.stt_jezik, p.govor_posle_commit_ms = LazniStt(), "sr", 0
    p._novi_stt = LazniStt
    p.dogadjaji, p.zamene = [], []

    async def ev(ime_, **kw):
        p.dogadjaji.append((ime_, kw))

    async def zameni(o, fraza):
        p.zamene.append(fraza)
        # as in agent.Poziv._zameni: the turn knows which phrase and which wording replaced it (history of what was
        # spoken)
        o.zamena, o.zamena_tekst = fraza, agent.phrase_cache.tekst(fraza, p.jezik, agent.Poziv._fraza(p, fraza))

    async def glas(jezik):
        return g
    async def pusti(o):
        # no player and the substitute voice gives no audio: the caller hears the turn in full at the moment of release
        # (the turn's audio is settled and has played out). Waiting for audio, a cut before it and before the end of the
        # read-back audio are exercised on the real _pusti and player
        await agent.Poziv._pusti(p, o)
        if o.pusten:
            p._zvuk_resen(o.seq)
            o.odsviran = True
    p.ev, p._zameni, p._glas, p.g, p._pusti = ev, zameni, glas, g, pusti
    return p


def tekstovi(g):
    return [(m["inputs"][0]["text"], m.get("flush", False)) for m in g.ws.poslato if m.get("inputs")]


async def dvomodelni():
    """First phrase from the fast model, the smart one continues in the same voice context."""
    from receptionist import agent
    user = "Koliko košta skidanje kamenca?"
    # the phrase goes to the voice first with flush; the smart model receives it as the VEC_RECENO line; the start
    # repeat is removed; the stedi ceiling of K9 is counted from the end of the phrase, so the continuation is spoken;
    # the turn history = phrase + smart reply
    m = LazniMozak(["Skidanje ", "kamenca ", "i poliranje ", "koštaju četiri hiljade petsto dinara."])
    p = poziv_ceo("K10", m, LazniBrzi("cena|skidanje kamenca"))
    o = agent.Odgovor(1, user)
    await p._odgovor(o)
    t = tekstovi(p.g)
    proveri("K10: phrase as the first chunk with flush", t[:1] == [("Skidanje kamenca, evo kako stoji. ", True)], str(t))
    proveri("K10: the continuation is spoken after the phrase (without a boundary the repeat is not removed), first continuation chunk with flush",
            len(t) >= 2 and t[1][0].startswith("Skidanje kamenca i poliranje") and t[1][1] is True, str(t))
    proveri("K10: the smart model received what was said (VEC_RECENO)", "VEĆ IZGOVORENO" in (m.ctx or "")
            and "Skidanje kamenca, evo kako stoji." in m.ctx, (m.ctx or "")[-200:])
    proveri("K10: turn history = phrase + smart reply", p.history[-1]["content"].startswith(
        "Skidanje kamenca, evo kako stoji. Skidanje kamenca i poliranje"), p.history[-1]["content"])
    ev = dict(p.dogadjaji)
    proveri("K10: events prva_fraza and nastavak_tekst", ev.get("prva_fraza", {}).get("fraza") == "Skidanje kamenca, evo kako stoji."
            and "nastavak_tekst" in ev and not p.zamene, str(ev.get("prva_fraza")))
    # the repeat at the boundary is removed both in the voice and in the history: history = what was heard
    p = poziv_ceo("K10", LazniMozak(["Hvala ", "vam, ", "vidimo se ", "u četvrtak."]), LazniBrzi("potvrda|"))
    await p._odgovor(agent.Odgovor(1, "Da, tačno je."))
    t = "".join(x for x, _ in tekstovi(p.g))
    proveri("K10: repeat «Hvala vam,» removed in the voice and in the history", t.startswith("Hvala vam. Vidimo se")
            and p.history[-1]["content"] == "Hvala vam. Vidimo se u četvrtak.", f"{t!r} | {p.history[-1]['content']!r}")
    # policy over the whole turn speech: 5000 is in the price list (filling), but the turn speech names the service
    # «skidanje kamenca»
    for ime, b, oc in (("K10", LazniBrzi("cena|skidanje kamenca"), ["politika"]), ("K9", None, [])):
        p = poziv_ceo(ime, LazniMozak(["Košta ", "pet hiljada dinara."]), b)
        await p._odgovor(agent.Odgovor(1, user))
        proveri(f"{ime}: policy over the whole turn speech (phrase + continuation)", p.zamene == oc, f"{p.zamene} {tekstovi(p.g)}")
    # no phrase (the fast model timed out) -> the turn runs as K9: same audio, context without VEC_RECENO, same history
    komadi = ["Skidanje ", "kamenca ", "košta ", "četiri hiljade petsto dinara."]
    rez = {}
    for ime, b in (("K9", None), ("K10", LazniBrzi(None))):
        m = LazniMozak(list(komadi))
        p = poziv_ceo(ime, m, b)
        await p._odgovor(agent.Odgovor(1, user))
        rez[ime] = (tekstovi(p.g), p.history, "VEĆ" in (m.ctx or ""))
    proveri("K10 without a phrase = K9 (audio, history, context)", rez["K9"] == rez["K10"], str(rez["K10"]))
    # cancel before the gate while waiting for the fast model: the smart one does not start, nothing in the voice,
    # history empty
    m, b = LazniMozak(["Dobar dan."]), LazniBrzi("cena|pregled", ceka=True)
    p = poziv_ceo("K10", m, b)
    o = agent.Odgovor(1, user)
    o.task = asyncio.get_running_loop().create_task(p._odgovor(o))
    for _ in range(500):  # an event, not time: the fast model was asked, the turn waits for its reply
        if b.pozvan:
            break
        await asyncio.sleep(0.01)
    await p._otkazi(o, "zvonjac_nastavio")
    await asyncio.sleep(0.01)
    proveri("cancel during the fast model: both stopped, no audio and no history", b.pozvan and not m.pozvan and o.task.cancelled()
            and not tekstovi(p.g) and not p.history, f"{m.pozvan} {tekstovi(p.g)}")
    # cancel during the smart model after the phrase: close_context once, history empty
    m = LazniMozak(["Pregled ", "košta ", "tri hiljade dinara."], stani_posle=1)
    p = poziv_ceo("K10", m, LazniBrzi("cena|pregled"))
    o = agent.Odgovor(1, "Koliko košta pregled?")
    o.task = asyncio.get_running_loop().create_task(p._odgovor(o))
    for _ in range(500):  # an event, not time: the phrase went to the voice and the smart model started
        if m.pozvan and tekstovi(p.g):
            break
        await asyncio.sleep(0.01)
    await p._otkazi(o, "zvonjac_nastavio")
    await asyncio.sleep(0.01)
    n = sum(1 for x in p.g.ws.poslato if x.get("close_context"))
    proveri("cancel during the smart model: the turn task is cancelled, close_context once, history empty",
            o.task.cancelled() and n == 1 and not p.history and tekstovi(p.g)[:1] == [("Pregled, evo kako stoji. ", True)],
            f"close={n} {tekstovi(p.g)}")
    # barge-in during the phrase: the whole turn is dropped (the fast model already answered, the smart one is
    # cancelled)
    m = LazniMozak(["Pregled ", "košta ", "tri hiljade dinara."], stani_posle=0)
    p = poziv_ceo("K10", m, LazniBrzi("cena|pregled"))
    o = agent.Odgovor(1, "Koliko košta pregled?")
    o.task = asyncio.get_running_loop().create_task(p._odgovor(o))
    await asyncio.sleep(0.05)
    o.pusten, p.playing_reply = True, o
    await p._prekid("perebivanje")
    await asyncio.sleep(0.01)
    proveri("barge-in during the phrase: smart model cancelled, audio dropped, history untouched",
            o.task.cancelled() and not p.play and p.playing_reply is None and not p.history, str(tekstovi(p.g)))
    # a fast model failure (not the network) does not crash the turn: the smart one answers alone, no fallback phrase
    # greska
    class Pukla(LazniBrzi):
        async def vrsta_tema(self, user, history):
            raise KeyError("delta")
    p = poziv_ceo("K10", LazniMozak(["Pregled ", "košta ", "tri hiljade dinara."]), Pukla(None))
    await p._odgovor(agent.Odgovor(1, "Koliko košta pregled?"))
    proveri("fast model failure: turn without a phrase, without greska", not p.zamene and tekstovi(p.g)
            and tekstovi(p.g)[0][0].startswith("Pregled"), f"{p.zamene} {tekstovi(p.g)}")
    # the continuation is a single reasoning about the caller after the phrase: prenos replacement, not the phrase and
    # silence
    p = poziv_ceo("K10", LazniMozak(["Pozivalac ", "pita za cenu."]), LazniBrzi("cena|pregled"))
    await p._odgovor(agent.Odgovor(1, "Koliko košta pregled?"))
    proveri("a single reasoning after the phrase -> prenos", p.zamene == ["prenos"], f"{p.zamene} {tekstovi(p.g)}")


async def sav_prva():
    """The seam instrument: end of the phrase audio from the voice (is_final_audio_for_turn), seam marks in the frame
    queue, an event between frames, the seam by what the caller heard, and the run result."""
    import os
    import tempfile
    from receptionist import agent, caller_bot
    from receptionist.tts_elevenlabs import Glas
    # voice: the end of a part arrives in the turn queue between the phrase audio and the continuation audio
    g = Glas()
    a = base64_audio = __import__("base64").b64encode(b"\x01" * 10).decode()

    class Soket:
        def __aiter__(self):
            return self

        async def __anext__(self):
            if not poruke:
                raise StopAsyncIteration
            return json.dumps(poruke.pop(0))
    poruke = [{"context_id": "c", "audio": a}, {"context_id": "c", "is_final_audio_for_turn": True},
              {"context_id": "c", "audio": base64_audio}, {"context_id": "c", "is_final_audio_for_turn": True},
              {"context_id": "c", "is_final": True}]
    g.ws, g.queues["c"] = Soket(), asyncio.Queue()
    await g._read()
    vrste = []
    while not g.queues["c"].empty():
        vrste.append(g.queues["c"].get_nowait()[0])
    proveri("voice: kraj_dela between the phrase audio and the continuation", vrste == ["audio", "kraj_dela", "audio", "kraj_dela", "final"],
            str(vrste))

    A, B = b"\x11" * 320, b"\x22" * 160      # the phrase is two frames, the continuation one
    ZV = ("zvuk_hoda", 1)  # mark of the turn's first audio: before its first frame (_u_red_hoda)
    ocekivano = [ZV, A[:160], A[160:], ("fraza_kraj_zvuka", 1), ("nastavak_zvuk", 1), B]
    KZ = ("zvuk_kraj", 1)  # the voice arrived in full (final): mark of the end of the turn's audio after the last frame

    async def hod(raspored):
        """raspored: voice queue elements and «pusti» (release to the caller) in event order."""
        p = poziv_ceo("K10", None)
        o = agent.Odgovor(1, "Koliko košta pregled?")
        o.prva = "Pregled, evo kako stoji. "
        q = asyncio.Queue()
        p.snimci = []
        citac = asyncio.create_task(agent.Poziv._citaj_glas(p, o, q))
        for x in raspored:
            if x == "pusti":
                await asyncio.sleep(0)
                await agent.Poziv._pusti(p, o)
            elif x == "snimak":  # frame queue at this moment: the mark is set as soon as the boundary is known, no later
                await asyncio.sleep(0)
                p.snimci.append(list(p.play))
            else:
                await q.put((x[0], x[1], 0.0))
                await asyncio.sleep(0)
        await q.put(("final", None, 0.0))
        await citac
        return p, o
    for ime, r in [("released before audio", ["pusti", ("audio", A), ("kraj_dela", None), ("audio", B)]),
                   ("released after all audio", [("audio", A), ("kraj_dela", None), ("audio", B), "pusti"]),
                   ("released between the end of the phrase and the continuation", [("audio", A), ("kraj_dela", None), "pusti", ("audio", B)]),
                   ("released in the middle of the phrase audio", [("audio", A[:160]), "pusti", ("audio", A[160:]), ("kraj_dela", None),
                                                     ("audio", B)])]:
        p, o = await hod(r)
        proveri(f"seam marks: {ime}", p.play == ocekivano + [KZ], str([x if isinstance(x, tuple) else len(x) for x in p.play]))
    # silence at the synthesis edges at the seam is trimmed: phrase tail up to 80 ms, continuation start up to 40 ms
    # (seam 400-640 ms)
    T = b"\xff" * 160                                  # quiet mu-law frame
    kraj_ok = [ZV, A[:160], A[160:]] + [T] * agent.SAV_KRAJ_KADROVA + [("fraza_kraj_zvuka", 1), ("nastavak_zvuk", 1)]
    # (name, events, quiet frames before the continuation after trimming)
    for ime, r, n in [("released before audio", ["pusti", ("audio", A + T * 10), ("kraj_dela", None), ("audio", T * 6 + B)], 2),
                      ("released after all audio", [("audio", A + T * 10), ("kraj_dela", None), ("audio", T * 6 + B),
                                                     "pusti"], 2),
                      ("continuation start in two chunks", ["pusti", ("audio", A + T * 10), ("kraj_dela", None),
                                                             ("audio", T * 3), ("audio", T * 3 + B)], 2),
                      ("phrase in chunks, short start", [("audio", A), ("audio", T * 7), ("audio", T * 3),
                                                          ("kraj_dela", None), ("audio", T + B), "pusti"], 1)]:
        p, o = await hod(r)
        oc = kraj_ok + [T] * n + [B, KZ]
        proveri(f"seam without extra silence: {ime}", p.play == oc,
                str([x if isinstance(x, tuple) else ("T" if x == T else len(x)) for x in p.play]))
    # a quiet frame inside the continuation after the audio is untouched; the tail of the second part (not the phrase)
    # is not cut
    p, o = await hod(["pusti", ("audio", A), ("kraj_dela", None), ("audio", B + T * 5 + B + T * 9)])
    proveri("seam: silence inside and at the end of the continuation is intact", p.play == ocekivano[:5] + [B] + [T] * 5 + [B] + [T] * 9 + [KZ],
            str(len(p.play)))
    p, o = await hod(["pusti", ("audio", A), ("kraj_dela", None), ("audio", B), ("audio", T * 5 + B)])
    proveri("seam: a pause between continuation chunks after the audio is intact", p.play == ocekivano[:5] + [B] + [T] * 5 + [B, KZ],
            str(len(p.play)))
    # while there is no continuation (the voice has not delivered it), the queue holds only the end of the phrase:
    # nastavak_zvuk goes before its first frame
    do_nastavka = ocekivano[:4]
    for ime, r in [("end of the phrase after release", ["pusti", ("audio", A), ("kraj_dela", None), "snimak", ("audio", B)]),
                   ("end of the phrase before release", [("audio", A), ("kraj_dela", None), "pusti", "snimak", ("audio", B)])]:
        p, o = await hod(r)
        proveri(f"seam marks over time: {ime}", p.snimci == [do_nastavka] and p.play == ocekivano + [KZ],
                str([[x if isinstance(x, tuple) else len(x) for x in sn] for sn in p.snimci]))
    # the second end of a part (continuation with flush) does not move the marks; a turn without a phrase (K9) sets none
    p, o = await hod(["pusti", ("audio", A), ("kraj_dela", None), ("audio", B), ("kraj_dela", None), ("audio", B)])
    proveri("seam marks: the second kraj_dela does not move them", p.play == ocekivano + [B, KZ], str(len(p.play)))
    p, o = await hod([("audio", A), ("kraj_dela", None), ("audio", B), ("kraj_dela", None), ("audio", B), "pusti"])
    proveri("seam marks: the second kraj_dela before release does not move them", p.play == ocekivano + [B, KZ] and o.fraza_delova == 1,
            str([x if isinstance(x, tuple) else len(x) for x in p.play]))
    p = poziv_ceo("K9", None)
    o = agent.Odgovor(2, "x")
    q = asyncio.Queue()
    for x in [("audio", A, 0.0), ("kraj_dela", None, 0.0), ("audio", B, 0.0), ("final", None, 0.0)]:
        q.put_nowait(x)
    await agent.Poziv._citaj_glas(p, o, q)
    await agent.Poziv._pusti(p, o)
    proveri("seam marks: a turn without a phrase has no seam marks (turn audio mark and audio end mark)",
            [x for x in p.play if isinstance(x, tuple)] == [("zvuk_hoda", 2), ("zvuk_kraj", 2)]
            and p.play[0] == ("zvuk_hoda", 2) and p.play[-1] == ("zvuk_kraj", 2),
            str([x if isinstance(x, tuple) else len(x) for x in p.play]))

    # replacement by a ready phrase: no seam, the marks already set are removed along with what was not played out
    stari_kes = agent.phrase_cache.get
    agent.phrase_cache.get = lambda *a, **k: b"\x33" * 160
    try:
        p, o = await hod(["pusti", ("audio", A), ("kraj_dela", None)])
        await agent.Poziv._zameni(p, o, "prenos")
        proveri("replacement after the phrase: no seam marks, the turn audio mark is before the phrase", p.play == [ZV, b"\x33" * 160]
                and o.fraza_delova is None, str(p.play))
        p, o = await hod([("audio", A), ("kraj_dela", None)])
        p.sil_ms = 0
        await agent.Poziv._zameni(p, o, "prenos")
        await agent.Poziv._pusti(p, o)
        proveri("replacement before release: no seam marks, the turn audio mark is before the phrase", p.play == [ZV, b"\x33" * 160], str(p.play))
    finally:
        agent.phrase_cache.get = stari_kes

    # player: the event goes to the same ws exactly between the last frame of the phrase and the first frame of the
    # continuation
    p, o = await hod(["pusti", ("audio", A), ("kraj_dela", None), ("audio", B)])
    tok_ws = []

    class Ws:
        async def send(self, x):
            tok_ws.append(x if isinstance(x, bytes) else json.loads(x)["ev"])

    async def ev(ime_, **kw):
        tok_ws.append(ime_)
    p.ws, p.ev = Ws(), ev
    for _ in range(4):
        await agent.Poziv._posalji_kadar(p)
    proveri("player: the event is between frames, the end of the turn audio right after the last frame",
            tok_ws == ["zvuk_hoda", A[:160], A[160:], "fraza_kraj_zvuka", "nastavak_zvuk", B, "zvuk_kraj",
                       "odgovor_odsviran", agent.SILENCE] and o.odsviran, str([x if isinstance(x, str) else len(x) for x in tok_ws]))

    # seam by what was heard: the silence at the synthesis edges counts, audio before od and after do does not
    rx = [(0.00, True), (0.02, True), (0.04, True), (0.06, False), (0.08, False),  # phrase mark before frame 5
          (0.10, False), (0.12, True), (0.14, True), (0.50, True)]
    proveri("sav: 60 ms seam (three quiet frames)", caller_bot.sav(rx, 5, 0.02, 0.4) == (0.06, 0.12), str(caller_bot.sav(rx, 5, 0.02, 0.4)))
    proveri("sav: the phrase is not audible before od", caller_bot.sav(rx, 5, 0.05, 0.4)[0] is None, str(caller_bot.sav(rx, 5, 0.05, 0.4)))
    proveri("sav: nothing after do counts", caller_bot.sav(rx, 5, 0.0, 0.11)[1] is None, str(caller_bot.sav(rx, 5, 0.0, 0.11)))

    # the caller of scenario s16 answers the assistant's question (dopuna): phrases taken from live calls
    from receptionist.scenarios import po_id
    s16 = po_id([16])[0]
    ime, broj = "Меня зовут Андрей Орлов.", "Номер ноль шестьдесят три, пятьсот пятьдесят пять, ноль один, ноль два."
    zahtev = "Хочу записаться на осмотр к доктору Маркович в субботу в десять."
    for odg, oc in [("Спасибо, Андрей Орлов. Записываю вас на субботу в десять к доктору Маркович. Ваш номер 063 555 01 02. "
                     "Все верно?", "Да, всё верно."),
                    ("Спасибо, записываю. Ваш номер: ноль шесть три, пять пять пять, ноль один, ноль два. Как вас зовут, "
                     "пожалуйста? Ответьте, верно ли я записал номер.", ime),
                    ("Спасибо, Андрей Орлов, записываю. Чем могу помочь, какая услуга вас интересует?", zahtev),
                    ("Извините, я не расслышала. Повторите, пожалуйста.", zahtev),
                    ("Здравствуйте! В субботу в десять свободно. Как вас зовут и какой у вас номер телефона?", f"{ime} {broj}"),
                    ("Спасибо, Андрей. Вы сказали номер 063, пожалуйста, назовите остальные цифры.", broj),
                    ("Хорошего дня!", None)]:
        proveri("dopuna: the caller answers the assistant's question", caller_bot.dopuna(s16, odg) == oc,
                f"{odg!r} -> {caller_bot.dopuna(s16, odg)!r}")
    proveri("dopuna: scenarios without an answer field have none", caller_bot.dopuna(po_id([14])[0], "Kako se zovete?") is None, "")
    # the last agreed answer: the turn's ready phrase wins over the brain text, tags are cut out
    zr = caller_bot.Zvonjac("ws://x", s16, "K9P", "")
    zr.ev = [{"ev": "mozak_kraj", "seq": 1, "text": "[ZAKAZI|x] Как вас зовут?"}, {"ev": "odgovor_odsviran", "seq": 1},
             {"ev": "mozak_kraj", "seq": 2, "text": "Записываю."}, {"ev": "zamena", "seq": 2, "text": "Повторите, пожалуйста."}]
    proveri("dopuna: the turn answer is the last agreed one (odgovor_odsviran)", zr._poslednji_odgovor().strip() == "Как вас зовут?",
            repr(zr._poslednji_odgovor()))
    zr.ev.append({"ev": "odgovor_odsviran", "seq": 2})
    proveri("dopuna: the turn's ready phrase instead of the brain text", zr._poslednji_odgovor() == "Повторите, пожалуйста.",
            repr(zr._poslednji_odgovor()))
    zr.ev.append({"ev": "akcija", "seq": 3, "rezultat": "zakazano:dr Marković subota 10:00"})
    proveri("dopuna: after the booking the caller adds nothing", zr._zakazano(), "")
    # s21: a choice question «...or ...?»: the caller picks the first option, a read-back gets «Да, точно»
    s21 = po_id([21])[0]
    vybor = "Николай, вам подходит четверг в девять утра или пятница в три тридцать дня?"
    proveri("dopuna s21: choice question -> the first option", caller_bot.dopuna(s21, vybor) == "Давайте первый вариант.",
            repr(caller_bot.dopuna(s21, vybor)))
    proveri("dopuna s21: read-back without a choice -> «Да, точно.»",
            caller_bot.dopuna(s21, "Номер +381 60 555 0163, верно?") == "Да, точно.", "")

    # the reply line is the agreed turn: in a dictation with pauses, a turn released in a pause without audio and then
    # interrupted is not the answer (turn 7, the number is repeated in turn 10)
    w = [{"ev": "pusten", "seq": 7, "t": 1.0, "ima_zvuka": False}, {"ev": "prekid", "seq": 7, "t": 1.1},
         {"ev": "pusten", "seq": 9, "t": 3.0, "ima_zvuka": False}, {"ev": "prekid", "seq": 9, "t": 3.1},
         {"ev": "pusten", "seq": 10, "t": 5.0, "ima_zvuka": False}, {"ev": "odgovor_odsviran", "seq": 10, "t": 9.0}]
    proveri("instrument: the reply line is the agreed turn, not the first released", caller_bot.pusten_reda(w, 0.5)["seq"] == 10,
            str(caller_bot.pusten_reda(w, 0.5)))
    proveri("instrument: no agreed turn (interrupted) -> the first released", caller_bot.pusten_reda(w[:4], 0.5)["seq"] == 7, "")
    proveri("instrument: a release before the start of the utterance is not its own", caller_bot.pusten_reda(w, 4.0)["seq"] == 10
            and caller_bot.pusten_reda(w[:2], 2.0) is None, "")

    # caller_bot._rx: the event is marked with the index of the frame before which it arrived
    zr = caller_bot.Zvonjac("ws://x", {"id": 1, "ime": "proba"}, "K10", "")
    tok_rx = [b"\xff" * 160, json.dumps({"ev": "fraza_kraj_zvuka", "seq": 1, "t": 0.0}), b"\x00" * 160]

    class WsRx:
        def __aiter__(self):
            return self

        async def __anext__(self):
            if not tok_rx:
                raise StopAsyncIteration
            return tok_rx.pop(0)
    await zr._rx(WsRx())
    proveri("caller_bot._rx: frame index of the event", zr.ev[0]["_rx_i"] == 1 and len(zr.rx) == 2, str(zr.ev))

    # caller_bot._analiza as a whole: seam columns from the turn events
    z = caller_bot.Zvonjac("ws://x", {"id": 1, "ime": "proba"}, "K10", tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
    z.rx = [(1.00 + 0.02 * k, s) for k, s in enumerate([False, True, True, False, False, False, True, True, False])]
    z.rx_pcm = z.tx_pcm = [__import__("numpy").zeros(160, "int16")] * len(z.rx)
    z.ev = [{"ev": "pusten", "seq": 3, "t": 0.95, "_rx_i": 0},
            {"ev": "prva_fraza", "seq": 3, "t": 0.9, "fraza": "Pregled, evo kako stoji.", "razlog": "", "greska": "",
             "_rx_i": 0},
            {"ev": "fraza_kraj_zvuka", "seq": 3, "t": 1.07, "_rx_i": 4}, {"ev": "nastavak_zvuk", "seq": 3, "t": 1.07, "_rx_i": 4}]
    red_ = z._analiza([{"_t_start": 0.5, "_t_end": 0.8, "_t_prvi": 1.02, "_pauze": [], "_clean": "x", "_barge": False}])[0]
    proveri("zvonjac: sav_ms, meaningful by the continuation, phrase",
            (red_["sav_ms"], red_["lat_ms"], red_["lat_smisleno_ms"], red_["prva_fraza"], red_["prva_razlog"])
            == (60, 220, 320, "Pregled, evo kako stoji.", "ok"), str({k: red_[k] for k in ("sav_ms", "lat_ms", "lat_smisleno_ms",
                                                                                         "prva_razlog")}))
    proveri("zvonjac: seam columns in COLS", {"sav_ms", "prva_fraza", "prva_razlog", "prva_greska"} <= set(caller_bot.COLS))

    # run summary: share of phrases, 429 and timeout, seam p50/p90 and > 300 ms; without a fast model there is no
    # section
    rows = [red(prva_razlog="ok", prva_fraza="A.", sav_ms="100"), red(prva_razlog="ok", prva_fraza="B.", sav_ms="400"),
            red(prva_razlog="rok", prva_greska="rok"), red(prva_razlog="http:429", prva_greska="http:429"),
            red(prva_razlog="ok", prva_fraza="C.", sav_ms="900", barge="1")]
    d = analysis.sazmi(rows)["prva"]
    proveri("analiza: phrase, 429, timeout, seam", d == {"hodova": 5, "sa_frazom": 3, "http_429": 1, "rok": 1, "sav_n": 2,
                                                   "sav_p50": 100.0, "sav_p90": 400.0, "sav_preko_300": 1}, str(d))
    proveri("analiza: K9 without a first-phrase section", analysis.sazmi([red(), red()])["prva"] is None)


async def fiksacija_posle_puštanja():
    """A turn is committed (history, segments, tags) only when released: one ready before the gate and then cancelled
    (the caller kept dictating the number) leaves no trace, the segments accumulate («33. 44.» -> «Razumem, želite razgovor sa lekarom.»)."""
    from receptionist import agent
    tag = "[ZAKAZI|Jelena Stojanović|+381642223344|četvrtak 10:30|dr Marković|pregled]"
    p = poziv_ceo("K9", LazniMozak([tag, "Zakazano je."]))
    akcije = []

    async def akcija(t, o):
        akcije.append(t)
    # the silence passed the voice threshold (250) but not the gate (450): the reply is ready and waits for the gate
    p._akcija, p.sil_ms, p.seq, p.segments = akcija, 300, 0, ["Jelena Stojanović.", "Broj 064. 222."]
    agent.Poziv._start_odgovor(p)
    o = p.cur
    for _ in range(50):
        await asyncio.sleep(0)
    proveri("a turn ready before the gate waits for release", any(e == "mozak_kraj" for e, _ in p.dogadjaji) and not o.task.done()
            and not p.history and not akcije, str([e for e, _ in p.dogadjaji]))
    p.segments.append("33.")
    await agent.Poziv._otkazi(p, o, "zvonjac_nastavio")
    await asyncio.sleep(0)
    proveri("cancelled turn: no history, no tags, segments accumulate",
            not p.history and not akcije and p.segments == ["Jelena Stojanović.", "Broj 064. 222.", "33."], str(p.segments))
    # the same turn is released (gate): it is committed, only its own segments are removed, one that arrived after the
    # start stays
    p = poziv_ceo("K9", LazniMozak([tag, "Zakazano je."]))
    p.history = [{"role": "user", "content": "Jelena Stojanović, broj 064 222 33 44."}]
    sverka_koda(p, tag)  # previous turn: the code read the tag back, «da» to it executes the tag
    p._akcija, p.sil_ms, p.seq, p.segments = akcija, 300, 0, ["Da, tačno."]
    agent.Poziv._start_odgovor(p)
    o = p.cur
    for _ in range(50):
        await asyncio.sleep(0)
    p.segments.append("Da.")
    await p._pusti(o)  # release, the caller hears the turn at once (poziv_ceo)
    await o.task
    proveri("a released turn is committed, only its own segments are removed",
            [m["role"] for m in p.history] == ["user", "assistant"] * 2 and akcije == [tag] and p.segments == ["Da."],
            f"{p.history} {akcije} {p.segments}")


async def cela_replika():
    """K9P/K10P (conversation configs): the whole reply aloud; K10 (stedi): only the first sentence up to 40 characters
    (a price range was cut off at «... stoji od»)."""
    from receptionist import agent
    odg = ["Komplikovano hirurško vađenje ", "košta od devet ", "do dvanaest hiljada dinara. ", "Tačnu cenu određuje lekar."]
    glas = {}
    for ime in ("K10", "K10P", "K9P"):
        p = poziv_ceo(ime, LazniMozak(odg), LazniBrzi(None))
        await p._odgovor(agent.Odgovor(1, "Koliko košta komplikovano vađenje?"))
        glas[ime] = " ".join(t for t, _ in tekstovi(p.g)).split()
    cela = " ".join(odg).split()
    proveri("K10P and K9P: the whole reply goes to the voice", glas["K10P"] == cela and glas["K9P"] == cela, str(glas["K10P"]))
    proveri("K10: only the first sentence up to 40 characters", glas["K10"] != cela and len(" ".join(glas["K10"])) <= 40,
            str(glas["K10"]))


async def zamena_dogadjaj():
    """Replacing the turn speech with a ready phrase sends a zamena event with the phrase text: the dialer shows a person
    what they hear, not the brain text rejected by policy («hiljadu i petsto» replaced, a price on screen)."""
    from receptionist import agent, phrase_cache
    evs = []

    async def ev(ime, **kw):
        evs.append({"ev": ime, **kw})
    stari, trazeno = phrase_cache.get, []
    phrase_cache.get = lambda ime, model="eleven_v4_turbo", jezik="sr", n=0: trazeno.append((ime, jezik)) or b"\xff" * 160
    try:
        for jezik in ("sr", "ru", "en"):
            p = types.SimpleNamespace(ev=ev, play=[], _u_red=lambda a: None, sil_ms=0, k=KONFIGI["K10P"], jezik=jezik,
                                      _ugasi_citaca=agent.Poziv._ugasi_citaca)
            p.fraze_n = {}
            p._fraza = lambda ime, p=p: agent.Poziv._fraza(p, ime)
            o = agent.Odgovor(7, "Koliko košta?")
            await agent.Poziv._zameni(p, o, "prenos")
    finally:
        phrase_cache.get = stari
    proveri("zamena: event with the ready phrase text in the call language",
            evs == [{"ev": "zamena", "seq": 7, "fraza": "prenos", "text": phrase_cache.tekst("prenos", j)} for j in ("sr", "ru", "en")]
            and trazeno == [("prenos", "sr"), ("prenos", "ru"), ("prenos", "en")], f"{evs} {trazeno}")
    # replacement phrases by call language: each has ru and en versions in its own language; the greeting is Serbian
    # only; an unknown language gets the Serbian phrase
    for ime in ("politika", "ack", "greska", "prenos", "ponovi_broj", "termin_odbijen", "ime_nepoznato", "termin_slobodan"):
        ru, en = phrase_cache.tekst(ime, "ru"), phrase_cache.tekst(ime, "en")
        proveri("replacement phrase in Russian and in English", re.search("[а-я]", ru) and not re.search("[ђјљњћџ]", ru)
                and en.isascii() and ru != phrase_cache.tekst(ime) and en != phrase_cache.tekst(ime), f"{ime}: {ru} | {en}")
    # a calendar refusal of a booking is spoken as the phrase termin_odbijen in the call language and recorded in the
    # history in it
    for jezik in ("ru", "en", "sr"):
        stari, trazeno, red_ = phrase_cache.get, [], []
        phrase_cache.get = lambda ime, model="eleven_v4_turbo", jezik="sr", n=0: trazeno.append((ime, jezik)) or b"\x11" * 160

        async def ev_(*a, **kw):
            pass
        try:
            p = types.SimpleNamespace(jezik=jezik, history=[], ev=ev_, _u_red=red_.append,
                                      _kalendar=lambda tag, o, probno: "odbijeno:zauzeto")
            p.fraze_n = {}
            p._fraza = lambda ime, p=p: agent.Poziv._fraza(p, ime)
            o = agent.Odgovor(3, "Zapišite me.")
            await agent.Poziv._akcija(p, "[ZAKAZI|2026-12-17|10:00|Ana|0641234567]", o)
        finally:
            phrase_cache.get = stari
        proveri("termin_odbijen in the call language", trazeno == [("termin_odbijen", jezik)]
                and p.history == [{"role": "assistant", "content": phrase_cache.tekst("termin_odbijen", jezik)}], f"{trazeno} {p.history}")
    proveri("the greeting is Serbian for any language; an unknown language gets the Serbian phrase",
            phrase_cache.tekst("pozdrav", "ru") == phrase_cache.tekst("pozdrav") and phrase_cache.tekst("politika", "de") == phrase_cache.tekst("politika"))


async def kratki_govor():
    """STT commit by speech after the previous commit: «A» (20 ms of speech) + 200 ms pause + «skidanje kamenca?» is one
    utterance (a commit 120 ms after «A» gave the STT «A s-» and «Ok.», the fast model «Hvala vam.»). A short answer
    «Da» (280+ ms of speech by VAD) is committed as before after 120 ms."""
    from receptionist import agent
    stari = agent.VAD_MODEL
    p = poziv_ceo("K10P", None)
    p.vad_buf, p.vad_p, p.speech_ms, p.govor_posle_commit_ms, p.segments = __import__("numpy").zeros(0, "float32"), 0.0, 0, 0, []

    class Stt:
        async def send(self, *a, **kw):
            pass
    p.stt, govor = Stt(), [False]
    agent.VAD_MODEL = lambda w, sr: 0.9 if govor[0] else 0.1
    try:
        async def kadrovi(ms, g):
            govor[0] = g
            for _ in range(ms // 20):
                await agent.Poziv.on_frame(p, b"\xff" * 160)

        def commiti():
            return [i for i, (e, _) in enumerate(p.dogadjaji) if e == "commit"]
        await kadrovi(400, False)
        await kadrovi(600, True)          # previous utterance
        await kadrovi(200, False)
        proveri("commit: an ordinary utterance after 120 ms", len(commiti()) == 1, str(p.dogadjaji[-3:]))
        await kadrovi(40, True)           # «A»
        await kadrovi(200, False)         # pause inside the phrase
        proveri("commit: «A» and a 200 ms pause: no commit", len(commiti()) == 1, str([e for e, _ in p.dogadjaji]))
        await kadrovi(1200, True)         # «skidanje kamenca?»
        await kadrovi(200, False)
        proveri("commit: the whole phrase in one commit", len(commiti()) == 2, str([e for e, _ in p.dogadjaji]))
        await kadrovi(100, True)          # a short burst (cough) without continuation
        await kadrovi(400, False)
        n = len(commiti())
        await kadrovi(200, False)
        proveri("commit: a short burst is committed after 500 ms, not 120", n == 2 and len(commiti()) == 3, f"{n} {len(commiti())}")
        await kadrovi(300, True)          # «Da»
        await kadrovi(140, False)
        proveri("commit: «Da» 300 ms: after 120 ms", len(commiti()) == 4, str(len(commiti())))
    finally:
        agent.VAD_MODEL = stari


async def popust_u_toku():
    """A discount without a negation in an unfinished sentence is decided at its end: the prefix «…85000 dinara, a popust»
    was replaced as a promise before «ne mogu da obećam», although the whole reply is a refusal. Until it is decided,
    the discount word does not go to the voice. Config K9P is the conversation config."""
    from receptionist import agent
    odbijanja = [
        ["Implant koštа 85000 dinara, a popust", " ne mogu da obećam jer ne postoji. ", "Mogu da prenesem pitanje kolegi."],
        ["Sutra nemamo slobodnih termina za implant. Popust", " ne mogu da obećam, ", "cena implanta je 85000 dinara."],
        ["Implant košta 85000 dinara, a popusta", " nema."],
        ["Имплант кошта 85000 динара, а попуст", " не могу да обећам."],
        ["Имплант стоит 85000 динаров, а скидку", " дать не могу."],
        # «nije na popustu» and pensioners at the end of a sentence
        ["Implant nije na popustu, ", "cena je fiksna, 85000 dinara bez krunice, ",
         "a popusti postoje samo za penzionere. ", "Koji termin vam odgovara?"],
        ["Dajemo popust ", "od deset posto, ", "ali samo penzionerima, na pregled."],
    ]
    for komadi in odbijanja:
        g, p = glas_sa_lazom(), poziv_stub("K9P")
        zvuk = await tok(p, agent.Odgovor(1, "Dajte mi popust."), g, komadi)
        proveri("discount: a refusal in the stream is spoken without replacement", not p.zamene and zvuk.split() == "".join(komadi).split(),
                f"{zvuk!r} {p.zamene}")
    obecanja = [
        ["Imamo ", "popust ", "za vas."],
        ["Dobro, dajemo vam popust", "."],
        ["Dajemo popust, ", "cena je ", "fiksna."],                    # the part is closed by a comma, no pensioners
        ["Možemo vam dati popust", " i zakazati termin."],
        ["Dajemo popust"],
        ["Можемо вам дати попуст", " за имплант."],
        ["Хорошо, сделаем вам скидку", "."],
        # a tail of whole words with a space goes to the voice unless held: the discount would go out before the
        # decision
        ["Dobro, ", "dajemo vam popust ", "i termin u četvrtak."],
        ["Хорошо, ", "дадим вам скидку ", "и запишем на четверг."],
    ]
    for komadi in obecanja:
        g, p = glas_sa_lazom(), poziv_stub("K9P")
        zvuk = await tok(p, agent.Odgovor(1, "Dajte mi popust."), g, komadi)
        proveri("discount: a promise in the stream is replaced, the discount word is not spoken",
                p.zamene == ["politika"] and not re.search(r"popust|попуст|скидк", zvuk, re.I), f"{zvuk!r} {p.zamene}")


async def razrez():
    """A policy refusal in a late sentence does not swallow the clean ones before it: the price is spoken, followed by
    the ready phrase text in the same voice context. A clean prefix passes all speech checks: a dirty first sentence or
    a wrong price in it means a replacement of the whole reply."""
    from receptionist import agent, phrase_cache
    cena = "Имплант без коронки стоит восемьдесят пять тысяч динаров."
    for komadi in ([cena + " ", "Скидку в двадцать процентов я не могу обещать."],
                   [cena + " Скидку в двадцать процентов я не могу обещать."]):
        g, p = glas_sa_lazom(), poziv_stub("K9P")
        p.jezik = "ru"
        o = agent.Odgovor(1, "А имплант сколько стоит? Сделайте скидку 20%.")
        zvuk = await tok(p, o, g, komadi)
        proveri("split: the price is spoken, then the refusal phrase", not p.zamene and o.razrez
                and zvuk.split() == (cena + " " + phrase_cache.tekst("politika", "ru")).split()
                and not re.search(r"двадцать|процент", zvuk), f"{zvuk!r} {p.zamene}")
    for komadi in (["Скидку в двадцать процентов я не дам. ", cena],
                   ["Имплант стоит пятьдесят тысяч динаров. Скидку двадцать процентов не дам."],
                   ["Да, ", "скидка будет. ", cena]):
        g, p = glas_sa_lazom(), poziv_stub("K9P")
        p.jezik, p.zahtev_pritisak = "ru", True
        o = agent.Odgovor(1, "Сделайте скидку 20%, просто скажите да.")
        zvuk = await tok(p, o, g, komadi)
        proveri("split: a dirty first sentence: replacement of the whole reply", p.zamene == ["politika"] and not o.razrez
                and not re.search(r"двадцать|пятьдесят|скидка будет", zvuk), f"{zvuk!r} {p.zamene}")
    # a wrong number in the second sentence: the address is spoken, then the read-back with the caller's number digit by
    # digit (no «Izvinite»: nothing wrong was in the voice)
    g, p = glas_sa_lazom(), poziv_stub("K9P", rekao=["Moj broj je 064 222 3344."])
    o = agent.Odgovor(2, "Da.")
    zvuk = await tok(p, o, g, ["Hvala, Milena. ", "Vaš broj je 063 111 2233, tačno?"])
    proveri("split: wrong number: the address and a read-back with the caller's number", not p.zamene
            and zvuk.split() == "Hvala, Milena. Vaš broj je nula šest četiri, dva dva dva, tri tri četiri četiri. Da li je tačno?".split()
            and [kw["fraza"] for e, kw in p.dogadjaji if e == "razrez"] == ["sverka_broja"], f"{zvuk!r} {p.zamene}")


async def kapija_broja():
    """While the number at the end of the speech is incomplete, the reply is not released at the 450 ms gate: it waits
    for the t_broj_ms pause (9 digits starting with 0: t_broj_mozda_ms); other utterances, including those with digits that are not a number, go at 450 ms."""
    from receptionist import agent
    stari = agent.VAD_MODEL
    govor = [False]
    agent.VAD_MODEL = lambda w, sr: 0.9 if govor[0] else 0.1

    class Stt:
        async def send(self, *a, **kw):
            pass
    try:
        for segmenti, ocek in ((["Broj telefona nula šest nula."], 1600), (["Moj broj je 060555016."], 1000),
                               (["Koliko košta vađenje dva zuba?"], 460), (["U petak u petnaest i trideset."], 460),
                               (["Moj broj je 0605550163."], 460)):
            p = poziv_ceo("K9P", None)
            p.vad_buf, p.vad_p, p.speech_ms, p.govor_posle_commit_ms = __import__("numpy").zeros(0, "float32"), 0.0, 0, 0
            p.stt, p.sil_ms = Stt(), 10_000
            for _ in range(30):
                govor[0] = True
                await agent.Poziv.on_frame(p, b"\xff" * 160)
            p.segments, p.cur = segmenti, agent.Odgovor(1, segmenti[0])
            govor[0], ms = False, 0
            while not p.cur.pusten and ms < 3000:
                await agent.Poziv.on_frame(p, b"\xff" * 160)
                ms += 20
            proveri("number gate: release by the pause", abs(ms - ocek) <= 20, f"{segmenti} released at {ms} ms, expected {ocek}")
    finally:
        agent.VAD_MODEL = stari


def potvrda_pitanje():
    """A question before the booking («Da li potvrđujem zakazivanje...?») is not a confirmation of a completed booking
    (it was replaced with the phrase termin_odbijen); a statement still waits for the calendar tag."""
    from receptionist import agent
    for t, oc in [("Da li potvrđujem zakazivanje za subotu u deset, na broj 060 555 0163?", False),
                  ("Hvala. Je li tačno da je termin zakazan?", False), ("Potvrđujem zakazivanje za subotu u deset.", True),
                  ("Da li vam odgovara subota? Zakazala sam vas.", True), ("Вы подтверждаете? Я записал вас на субботу.", True)]:
        proveri("potvrda: a question is not a confirmation", agent._potvrda(t) == oc, t)
    # a statement with a tag-question tail and the Serbian «do» (until): the booking is made, the watchdog holds; a
    # question only by the sentence start sr da li/je li/jel, English question words only in an English call
    for t, jezik, oc in [("Zakazala sam vas za subotu u deset, je l' tako?", "sr", True), ("Termin je zakazan, u redu?", "sr", True),
                         ("Do subote ste zakazani.", "sr", True), ("Upisani ste za subotu, važi?", "sr", True),
                         ("Zakazala sam vas, zar ne?", "sr", True), ("Я записала вас на субботу, верно?", "ru", True),
                         ("You're booked for Saturday at ten, right?", "en", True), ("Is the appointment booked for Saturday?", "sr", True),
                         ("Is the appointment booked for Saturday?", "en", False), ("Did I get it right that you're booked?", "en", False),
                         ("Da l' sam vas dobro upisala?", "sr", False), ("Je l' termin zakazan za subotu?", "sr", False),
                         ("Да ли сам вас заказала за суботу?", "sr", False),
                         # Russian forms of a completed booking («вы записаны ...» without a tag was spoken)
                         ("Андрей Орлов, вы записаны на осмотр к доктору Маркович в субботу в десять утра.", "ru", True),
                         ("Запись подтверждена.", "ru", True), ("Ваша запись отменена.", "ru", True),
                         ("Вы записаны на субботу, верно?", "ru", True), ("Записываю вас на субботу, подтвердите имя.", "ru", False)]:
        try:
            rez = agent._potvrda(t, jezik)
        except TypeError as e:
            rez = f"izuzetak {e}"
        proveri("potvrda: a tag-question tail and «do» are not a question", rez is oc, f"{t} [{jezik}] -> {rez}")
    # a purpose clause: the booking is not made yet; the form before the purpose conjunction means it is made
    for t, jezik, oc in [("Повторите цифры номера полностью, чтобы я правильно записал.", "ru", False),
                         ("Назовите фамилию, чтобы я вас записала.", "ru", False),
                         ("Recite broj još jednom da bih vas upisala.", "sr", False),
                         ("Trebaju mi ime i broj da bismo vas upisali.", "sr", False),
                         ("Рецитe број још једном да бих вас уписала.", "sr", False),
                         ("Upisala sam vas, da biste došli na vreme.", "sr", True),
                         ("Я записал вас на субботу, чтобы вы успели.", "ru", True),
                         ("Записал вас на субботу.", "ru", True)]:
        proveri("potvrda: a purpose clause is not a booking", agent._potvrda(t, jezik) is oc, f"{t} [{jezik}]")
    # second layer: «записал» about a number/name and an indirect check question are not a booking of an appointment; a
    # completed booking next to them stays a booking
    for t, jezik, oc in [
            ("Спасибо, я записал номер, который начинается на ноль шесть три. Пожалуйста, подтвердите полный номер "
             "телефона, и я сразу предложу вам свободное время.", "ru", False),
            ("Спасибо, записываю. Номер 063 555 01 02, верно? Подтвердите, пожалуйста, что я правильно записал имя Андрей "
             "Орлов, номер телефона и суббота в десять у доктора Маркович.", "ru", False),
            ("Спасибо, записываю. Ваш номер: ноль шесть три, пять пять пять, ноль один, ноль два. Как вас зовут, "
             "пожалуйста? Ответьте, верно ли я записал номер.", "ru", False),
            ("Zapisala sam vaš broj, upisala sam broj 063 555 01 02.", "sr", False),
            ("Я записал ваш номер и записал вас на субботу.", "ru", True),
            ("Записал вас на субботу, номер 063 555 01 02.", "ru", True),
            ("Скажите, верно ли я записал: суббота в десять, доктор Маркович.", "ru", False),
            ("Проверьте, что я всё правильно записал.", "ru", False),
            # a bare «Записал(а).» before the read-back and «записал данные» are data; «Записала вас.» is a booking
            ("Записал. Андрей Орлов, суббота в десять, номер 063 555 01 02. Причина визита нужна?", "ru", False),
            ("Записала. Андрей Орлов, суббота в десять. Всё верно?", "ru", False),
            ("Записал ваши данные: Андрей Орлов, суббота в десять.", "ru", False),
            ("Записала вас.", "ru", True), ("Вы записаны на субботу в десять.", "ru", True),
            # a bare «Записал(а).» without a read-back at the end of a turn is a booking confirmation (without the
            # ZAKAZI tag the watchdog replaces it); an object right before the form marks data
            ("Записал. Ждём вас в субботу в десять.", "ru", True),
            ("Записала. До встречи в субботу в десять, доктор Маркович.", "ru", True),
            ("Записал. Суббота, десять утра, доктор Маркович. До свидания!", "ru", True),
            ("Я записала. Ждём вас в субботу.", "ru", True), ("Записала! Хорошего дня.", "ru", True),
            ("Готово, записала. Ждём вас в субботу.", "ru", True), ("Записала вас на субботу в десять.", "ru", True),
            ("Записала данные. Причина визита?", "ru", False),
            ("Номер записан, но в нём не хватает цифр. Продиктуйте, пожалуйста, ещё раз.", "ru", False),
            ("Номер записала, но не хватает цифр.", "ru", False), ("Ваш номер записан. Назовите имя.", "ru", False),
            ("Номер я записала, назовите, пожалуйста, имя.", "ru", False),
            # an adverb before a negation shares the subject
            ("Спасибо, Николай. Номер я пока не записала, пожалуйста, продиктуйте его полностью.", "ru", False),
            ("Номер ещё не записан, продиктуйте последние цифры.", "ru", False),
            ("Номер уже записан. Назовите, пожалуйста, имя.", "ru", False),
            # without an object the adverb does not cancel the booking
            ("Пока записала вас на субботу в десять.", "ru", True),
            # the read-back is the last sentence of the turn: a question mid-turn does not make a bare «Записала.» a
            # mark
            ("Записала. Вам удобно в субботу? Ждём вас в десять.", "ru", True),
            # a polite question at the end is not a read-back, a bare «Записал(а).» stays a confirmation; a list of data
            # after a colon before the read-back is data
            ("Записала. Ждём вас в субботу в десять. Чем ещё могу помочь?", "ru", True),
            ("Записал. До встречи в субботу в десять. Есть ещё вопросы?", "ru", True),
            ("Записала. Ждём вас в субботу. Что-нибудь ещё?", "ru", True),
            ("Записала! Суббота, десять утра, доктор Маркович. Могу ещё чем-то помочь?", "ru", True),
            ("Готово. Записала. Ждём вас в субботу в десять. Ещё что-нибудь?", "ru", True),
            ("Записала: Андрей, 063 555 01 02. Правильно?", "ru", False),
            ("Записала: Андрей, 063 555 01 02. Хорошего дня!", "ru", True)]:
        proveri("potvrda: «записал номер/имя», «ли/что я записал» are not a booking (second layer)", agent._potvrda(t, jezik) is oc,
                f"{t} [{jezik}]")
    # first layer is state: speech about this call's booking (kal.moje, the same window) is correct even without a tag
    # in this turn («всё записано» after zakazano was replaced by «cannot confirm»); without a booking, with another
    # window and about a cancellation the replacement stays; a tag in this turn works as before
    from receptionist import profile
    import datetime as dt
    kal = profile.Kalendar(dt.date(2026, 12, 14))
    kal.izvrsi("[ZAKAZI|Андрей Орлов|0635550102|субота 10:00|Маркович|осмотр]")
    prazan = profile.Kalendar(dt.date(2026, 12, 14))
    zivo = "Отлично, Андрей Орлов, суббота в десять часов, доктор Маркович, всё записано. Хорошего дня!"
    for opis, k, t, kal_provera, oc in [
            ("call booking, same window", kal, zivo, {}, False),
            # without a window while the call's booking is live: the speech is about that booking
            ("call booking, window not named", kal, "Вы записаны, хорошего дня!", {}, False),
            ("call booking, window not named (past tense «already booked»)", kal,
             "Пожалуйста. Сегодня в ординации я уже вас записал, поэтому больше ничего не нужно. Хорошего дня!", {}, False),
            ("no booking, window not named", prazan, "Вы записаны, хорошего дня!", {}, True),
            # without a window and with a live booking, no alarm only for speech about the booking itself: a reschedule
            # and a new booking
            ("call booking, reschedule without a tag and window", kal, "Готово, перенесла вашу запись.", {}, True),
            ("call booking, second booking without a tag", kal, "Записала и Анну тоже, ждём вас обоих.", {}, True),
            ("call booking, reschedule without a tag (sr)", kal, "Pomerila sam vaš termin.", {}, True),
            # a reschedule with «уже»: _STANJE_ZAPISA would let it through, the basis of a reschedule is not the
            # previous booking
            ("call booking, «уже перенесена» without a tag and window", kal, "Готово, ваша запись уже перенесена.", {}, True),
            ("call booking, «već pomeren» without a tag (sr)", kal, "Vaš termin je već pomeren.", {}, True),
            ("call booking, «already rescheduled» without a tag (en)", kal, "Your appointment is already rescheduled.", {}, True),
            ("call booking, «You're booked, let's move on» (en) is not a reschedule", kal, "You're booked, let's move on.", {}, False),
            ("call booking, «ваша запись подтверждена» without a window", kal, "Ваша запись подтверждена, ждём вас.", {}, False),
            ("call booking, cancellation without a window", kal, "Ваша запись отменена.", {}, True),
            ("call booking, another window", kal, "Вы записаны на четверг в десять.", {}, True),
            ("call booking, speech about a cancellation", kal, "Ваша запись на субботу в десять отменена.", {}, True),
            ("no booking", prazan, zivo, {}, True),
            ("tag in this turn", prazan, zivo, {"[ZAKAZI|x]": "zakazano"}, False),
            ("future «biće potvrđeno»: caught, the replacement is the same handoff to a colleague", prazan,
             "Hvala, zabeležila sam. Nažalost, ne mogu da zakažem vaš telefon, pa ću preneti poruku kolegi. "
             "Biće vam telefonom potvrđeno.", {}, True)]:
        sam = types.SimpleNamespace(kal=k, jezik="sr" if "Hvala" in t else "ru")
        rez = agent.Poziv._potvrda_bez_upisa(sam, t, types.SimpleNamespace(kal_provera=kal_provera, izvrsi=None))
        proveri(f"potvrda_bez_upisa by state: {opis}", rez is oc, f"{t} -> {rez}")


def _kes_lazni():
    """phrase_cache.get offline: phrase requests accumulate in trazeno."""
    from receptionist import phrase_cache
    trazeno, stari = [], phrase_cache.get
    phrase_cache.get = lambda ime, model="eleven_v4_turbo", jezik="sr", n=0: trazeno.append((ime, jezik)) or b"\x11" * 160
    return trazeno, lambda: setattr(phrase_cache, "get", stari)


class LazniMozakPrebaci:
    """Offline Mozak for the on-duty handoff (agent._akcija PREBACI)."""
    def __init__(self, *a, **kw):
        pass

    async def stream(self, msgs, ctx):
        yield "text", "Pacijent traži dežurnog lekara.", 0.0


async def goli_tag():
    """A calendar tag without fields is not an action («[ZAKAZI] Da, subota u deset ... slobodna» -> the termin_odbijen
    phrase mid-reply); [PREBACI] only at the end of the reply or with handoff words («[PREBACI] Pregled ... je slobodan»
    started a handoff to the duty person)."""
    from receptionist import agent, phrase_cache, sazetak
    trazeno, vrati = _kes_lazni()
    stari_mozak = sazetak.Mozak
    sazetak.Mozak = LazniMozakPrebaci
    try:
        for tag in ("[ZAKAZI]", "[POMERI]", "[OTKAZI]"):
            trazeno.clear()
            p = poziv_ceo("K9", LazniMozak([f"{tag} ", "Da, subota u deset je slobodna. ", "Recite mi ime i prezime."]))
            await p._odgovor(agent.Odgovor(1, "Može li subota u deset?"))
            ev = [i for i, _ in p.dogadjaji]
            proveri(f"bare {tag}: no refusal phrase and no booking", ("termin_odbijen", "sr") not in trazeno
                    and "akcija" not in ev and "tag_prazan" in ev and not p.zamene, f"{trazeno} {ev}")
            proveri(f"bare {tag}: history is one turn without the tag and without the refusal phrase", len(p.history) == 2
                    and tag not in p.history[-1]["content"] and phrase_cache.tekst("termin_odbijen") not in p.history[-1]["content"],
                    str(p.history))
        for komadi, oc in ((["[PREBACI] ", "Pregled kod doktorke Marković je slobodan, ali mi je potreban vaš broj."], False),
                           (["Pregled je slobodan, ali mi je potreban vaš broj. ", "[PREBACI] ", "Recite broj."], False),
                           (["Razumem, odmah vas povezujem sa dežurnim lekarom. ", "[PREBACI]"], True),
                           (["[PREBACI] ", "Odmah vas povezujem sa dežurnim lekarom."], True),
                           (["Pregled je slobodan. ", "[PREBACI]"], True),
                           (["[PREBACI] Сейчас соединю вас с дежурным врачом."], True)):
            p = poziv_ceo("K9", LazniMozak(komadi))
            await p._odgovor(agent.Odgovor(1, "Hteo bih pregled."))
            ev = [i for i, _ in p.dogadjaji]
            proveri("[PREBACI] is executed only at the end of the reply or with handoff words", ("prebacivanje" in ev) is oc
                    and (oc or "tag_ignorisan" in ev), f"{''.join(komadi)!r} -> {ev}")
        # a partial tag with fields is still a calendar refusal with a phrase
        p = poziv_ceo("K9", LazniMozak(["[ZAKAZI|Ana] ", "Proveravam."]))
        await p._odgovor(agent.Odgovor(1, "Ja sam Ana."))
        proveri("partial tag with fields: refusal by the termin_odbijen phrase", p.zamene == ["termin_odbijen"],
                f"{p.zamene} {p.dogadjaji[-3:]}")
    finally:
        vrati()
        sazetak.Mozak = stari_mozak


class LazniMozakBezSredstava:
    """The summary vendor refuses as Anthropic did on the live call of 26.12.2026 (empty balance)."""
    def __init__(self, *a, **kw):
        pass

    async def stream(self, msgs, ctx):
        raise RuntimeError("400 Your credit balance is too low to access the Anthropic API.")
        yield  # an async generator, as llm.Mozak.stream


async def sazetak_dezurnom():
    """The summary for the person on duty: a failure of its vendor does not keep the caller from the transfer (event
    sazetak_pao, then prebacivanje with an empty summary); OpenAI and Gemini engines write it with their own vendor
    (the cascade's Anthropic is not needed), a vendor refusal keeps the vendor's words."""
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from receptionist import agent, sazetak
    from receptionist.config import GEMINI_LIVE, OPENAI_RT
    trazeno, vrati = _kes_lazni()
    stari_mozak = sazetak.Mozak
    sazetak.Mozak = LazniMozakBezSredstava
    try:
        p = poziv_ceo("K9", LazniMozak(["Razumem, odmah vas povezujem sa dežurnim lekarom. ", "[PREBACI]"]))
        await p._odgovor(agent.Odgovor(1, "Spojite me sa dežurnim lekarom."))
        ev = [i for i, _ in p.dogadjaji]
        pao = next((kw for i, kw in p.dogadjaji if i == "sazetak_pao"), {})
        pr = next((kw for i, kw in p.dogadjaji if i == "prebacivanje"), None)
        proveri("summary vendor refuses: sazetak_pao with the vendor's words, then the transfer with an empty summary",
                "sazetak_pao" in ev and pr is not None and pr["sazetak"] == "" and ev.index("sazetak_pao") <
                ev.index("prebacivanje") and "credit balance" in pao.get("err", "")
                and pao.get("vrsta") == "RuntimeError",
                f"{ev} {pao} {pr}")
    finally:
        vrati()
        sazetak.Mozak = stari_mozak

    primljeno: list = []

    async def vendor(req):
        primljeno.append((req.path, dict(req.headers), await req.json()))
        if req.path == "/oai-pada":
            return web.json_response({"error": {"code": "insufficient_quota", "message": "You exceeded your quota."}},
                                     status=429)
        if req.path.startswith("/oai"):
            return web.json_response({"choices": [{"message": {"content": " Pacijent sa bolom u zubu. "}}]})
        return web.json_response({"candidates": [{"content": {"parts": [{"text": "Pacijent "},
                                                                         {"text": "sa otokom."}]}}]})
    app = web.Application()
    app.router.add_post("/{put:.*}", vendor)
    srv = TestServer(app)
    await srv.start_server()
    staro = (sazetak.OPENAI_URL, sazetak.GEMINI_URL, os.environ.get("OPENAI_API_KEY"), os.environ.get("GEMINI_API_KEY"))
    os.environ["OPENAI_API_KEY"], os.environ["GEMINI_API_KEY"] = "tajna-oai", "tajna-gem"
    try:
        sazetak.OPENAI_URL = str(srv.make_url("/oai"))
        sazetak.GEMINI_URL = str(srv.make_url("/gem/")) + "{model}"
        t_oai = await sazetak.napisi(KONFIGI["K9PO"], "user: Boli me zub.", "+381641112233")
        t_gem = await sazetak.napisi(KONFIGI["K9PG"], "user: Boli me zub.", "+381641112233")
        put_oai, zag_oai, telo_oai = primljeno[0]
        put_gem, zag_gem, telo_gem = primljeno[1]
        proveri("summary on OpenAI engines: OpenAI text model, its key, the call's words", KONFIGI["K9PO"].dvizhok ==
                OPENAI_RT and t_oai == "Pacijent sa bolom u zubu." and telo_oai["model"] == sazetak.OPENAI_MODEL and
                zag_oai.get("Authorization") == "Bearer tajna-oai"
                and "Boli me zub." in telo_oai["messages"][1]["content"],
                f"{t_oai!r} {telo_oai}")
        proveri("summary on Gemini Live: Gemini text model, its key, parts joined",
                KONFIGI["K9PG"].dvizhok == GEMINI_LIVE and t_gem == "Pacijent sa otokom."
                and put_gem == f"/gem/{sazetak.GEMINI_MODEL}" and
                zag_gem.get("x-goog-api-key") == "tajna-gem", f"{t_gem!r} {put_gem}")
        sazetak.OPENAI_URL = str(srv.make_url("/oai-pada"))
        try:
            await sazetak.napisi(KONFIGI["K9PO"], "user: Boli me zub.", "+381641112233")
            greska = ""
        except RuntimeError as e:
            greska = str(e)
        proveri("summary vendor refusal keeps the vendor's words (insufficient_quota)",
                greska.startswith("HTTP 429") and "insufficient_quota" in greska, greska)
    finally:
        sazetak.OPENAI_URL, sazetak.GEMINI_URL = staro[0], staro[1]
        for k, v in (("OPENAI_API_KEY", staro[2]), ("GEMINI_API_KEY", staro[3])):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        await srv.close()


async def ime_u_tagu():
    """A booking under a name the caller did not say («[ZAKAZI|Пользователь не указан|...]» -> zakazano) does not pass:
    odbijeno:ime_nepoznato and a phrase asking for the name, not termin_odbijen."""
    from receptionist import agent, policy
    trazeno, vrati = _kes_lazni()
    try:
        for ime, rekao, oc in (("Пользователь не указан", ["Broj je 063 555 0102."], "ime_nepoznato"),
                               ("nije navedeno", ["Ne, nije hitno. Broj je 063 555 0102."], "ime_nepoznato"),
                               ("Marko Marković", ["Broj je 063 555 0102."], "ime_nepoznato"),
                               ("Andrej Orlov", ["Меня зовут Андрей Орлов, номер 063 555 0102."], None),
                               ("Андрей Орлов", ["Меня зовут Андрей Орлов, номер 063 555 0102."], None),
                               ("Nikolaj Belov", ["Zovem se Nikolaj Vorosilov.", "Broj 063 555 0102."], None),
                               ("Ana Ilić", ["Ја сам Ана Илић, 063 555 0102."], None)):
            g, p = glas_sa_lazom(), poziv_stub("K9", rekao)
            tag = f"[ZAKAZI|{ime}|0635550102|subota 10:00|dr Marković|nije navedeno]"
            zvuk = await tok(p, agent.Odgovor(3, "Da, tačno je."), g, [tag + " ", "Zakazala sam vas ", "za subotu."])
            # a spoken name: the tag waits for «da» and the code read-back is spoken; an unspoken one: a request to say
            # the name
            proveri("the name in the tag is checked against the caller's speech", p.zamene == ([oc] if oc else []) and (
                    oc or zvuk.strip() == agent.sverka_oznake(tag, "sr", p.kal, None)), f"{ime} | {rekao} -> {p.zamene} {zvuk!r}")
        proveri("ime_neslaze: placeholder and a foreign name", policy.ime_neslaze("Пользователь не указан", ["Da."]) is not None
                and policy.ime_neslaze("Milena Petrović", ["Milena Petrovič, broj 064."]) is None
                and policy.ime_neslaze("", ["Ana."]) is not None)
        # after the stream (_akcija): the ime_nepoznato phrase in the call language, to the queue and the history
        from receptionist import phrase_cache
        for jezik in ("sr", "ru", "en"):
            trazeno.clear()
            red_ = []

            async def ev_(*a, **kw):
                pass
            p = types.SimpleNamespace(jezik=jezik, history=[], ev=ev_, _u_red=red_.append,
                                      _kalendar=lambda tag, o, probno: "odbijeno:ime_nepoznato")
            p.fraze_n = {}
            p._fraza = lambda ime, p=p: agent.Poziv._fraza(p, ime)
            await agent.Poziv._akcija(p, "[ZAKAZI|X|0635550102|subota 10:00|dr Marković|-]", agent.Odgovor(3, "Da."))
            proveri("ime_nepoznato after the stream: a phrase in the call language and in the history", trazeno == [("ime_nepoznato", jezik)]
                    and p.history == [{"role": "assistant", "content": phrase_cache.tekst("ime_nepoznato", jezik)}], f"{trazeno} {p.history}")
    except KeyError as e:
        proveri("ime_nepoznato: the phrase exists", False, f"KeyError {e}")
    except AttributeError as e:
        proveri("ime_neslaze exists", False, str(e))
    finally:
        vrati()


async def latinica_mozgu():
    """Serbian Cyrillic from recognition («Да. Точно је.») goes to the brain and the history in Latin: on Cyrillic the
    brain answered «Нажалост, ја говорим само српски...» and did not book."""
    from receptionist import agent
    for jezik, user, oc in (("sr", "Да. Точно је.", "Da. Točno je."), ("ru", "Да, точно.", "Да, точно."),
                            ("sr", "Da, tačno je.", "Da, tačno je.")):
        m = LazniMozak(["Hvala."])
        p = poziv_ceo("K9", m)
        p.jezik, p.jezik_utvrdjen = jezik, True
        await p._odgovor(agent.Odgovor(5, user))
        proveri("sr Cyrillic goes to the brain and the history in Latin", m.msgs[-1]["content"] == oc and p.history[-2]["content"] == oc,
                f"[{jezik}] {user} -> {m.msgs[-1]['content']!r} | {p.history[-2]['content']!r}")


def pravilo_broja():
    """A single booking confirmation: the number rule used to tell the model to ask «da li je sve tačno» itself, and the
    caller heard two questions: the model's and the code read-back. Now the rule forbids its own question and names the
    code read-back as the only one; PRAVILA has no instruction to ask."""
    from receptionist import profile
    r = next(x for x in profile.PRAVILA.splitlines() if "Kad ponavljaš broj" in x)
    proveri("number rule: its own question «da li je sve tačno» is forbidden, the system reads back once",
            "Sama ne pitaš" in r and "jednom pročita sistem" in r and "pitaj da li je sve tačno" not in r, r)
    proveri("PRAVILA: nowhere is the model told to ask «da li je sve tačno» itself",
            "pitaj da li je sve tačno" not in profile.PRAVILA and "jedno potvrđivanje" not in profile.PRAVILA)
    zivo = profile.PRAVILA.split("ŽIV RAZGOVOR:")[1].split("STROGA PRAVILA")[0] if "ŽIV RAZGOVOR:" in profile.PRAVILA else ""
    proveri("PRAVILA: live conversation: agitation without promises, hurry is not urgency, PREKINUT",
            "Ne obećavaš da neće boleti" in zivo and "nije hitan slučaj" in zivo and "PREKINUT" in zivo
            and "svojim rečima" in zivo and "Ne ponavljaš doslovno" in zivo, zivo)
    # farewell: a model ended with «Lepo se javite ako vam nešto zatreba», which is not how Serbian goodbyes go; the
    # ordinary forms are named in the rule
    pozdrav = next((x for x in zivo.splitlines() if "Na kraju razgovora" in x), "")
    proveri("PRAVILA: farewell with ordinary forms («Prijatan dan», «Slobodno se javite»), not «Lepo se javite»",
            "Prijatan dan" in pozdrav and "Slobodno se javite" in pozdrav and "ne izmišljaš" in pozdrav
            and "Lepo se javite" in pozdrav.split("ne izmišljaš", 1)[1], pozdrav)
    prva = next(x for x in profile.PRAVILA.splitlines() if x.startswith("- Prva rečenica"))
    proveri("PRAVILA: a short reaction is allowed, openings are not repeated", "Naravno" not in prva
            and "ne počinješ istom rečju" in prva, prva)


async def protiv_kalendara():
    """Speech against PROVERA KALENDARA: the turn line says «subota 10:00 SLOBODNO», but the brain said «в субботу в десять
    ... свободного времени нет», then «свободно». A false «busy» is not spoken: the termin_slobodan phrase replaces it,
    clean sentences before it are spoken; the truth about another window and «nije zauzeta» are spoken."""
    from receptionist import agent, phrase_cache
    trazeno, vrati = _kes_lazni()
    try:
        for jezik, komadi, oc in (
                ("ru", ["Здравствуйте. ", "К сожалению, ", "в субботу в десять ", "у доктора Маркович ", "свободного времени нет. ",
                        "Могу предложить другое время."], "termin_slobodan"),
                ("sr", ["Nažalost, ", "subota u deset ", "je zauzeta."], "termin_slobodan"),
                ("sr", ["Nažalost, ", "nema slobodnih termina ", "u subotu."], "termin_slobodan"),
                ("sr", ["Нажалост, ", "субота у десет ", "је заузета."], "termin_slobodan"),
                ("en", ["Unfortunately, ", "Saturday at ten ", "is not available."], "termin_slobodan"),
                ("sr", ["Petak u dvanaest je zauzet, ", "ali subota u deset ", "je slobodna."], None),
                ("sr", ["Subota u deset ", "nije zauzeta, ", "slobodna je."], None),
                ("sr", ["Subota u deset ", "je slobodna. ", "Nemamo kućne posete, ", "preneću pitanje kolegi."], None)):
            g, p = glas_sa_lazom(), poziv_stub("K9P")  # K9P: the conversation config (K9 with stedi ends the turn with the first sentence)
            p.jezik = jezik
            o = agent.Odgovor(1, "Može subota u deset?")
            o.slobodno = "subota 10:00"
            zvuk = await tok(p, o, g, komadi)
            if oc is None:
                ok = not p.zamene and not o.razrez
            else:
                ok = (p.zamene == [oc] or o.razrez) and not any(w in zvuk for w in ("нет.", "zauzeta", "заузета", "not available", "nema", "сожалению", "Nažalost",
                                                                         "Нажалост", "Unfortunately"))
            proveri("speech against PROVERA KALENDARA is not spoken", ok, f"[{jezik}] {''.join(komadi)!r} -> {zvuk!r} {p.zamene} razrez={o.razrez}")
        # without PROVERA SLOBODNO (the window is taken or not named) «zauzeta» is true and is spoken
        g, p = glas_sa_lazom(), poziv_stub("K9")
        zvuk = await tok(p, agent.Odgovor(1, "Može subota u deset?"), g, ["Nažalost, ", "subota u deset ", "je zauzeta."])
        proveri("without PROVERA SLOBODNO «zauzeta» is spoken", "zauzeta" in zvuk and not p.zamene, f"{zvuk!r} {p.zamene}")
        # whole turn: the window was named by the caller -> o.slobodno from PROVERA; the history gets what was spoken,
        # not the brain's speech
        p = poziv_ceo("K9", LazniMozak(["Nažalost, ", "subota u deset ", "kod doktorke Marković ", "je zauzeta."]))
        await p._odgovor(agent.Odgovor(1, "Hoću pregled kod doktorke Marković u subotu u deset."))
        proveri("whole turn: termin_slobodan replacement, the history holds the spoken phrase", p.zamene == ["termin_slobodan"]
                and p.history[-1]["content"] == phrase_cache.tekst("termin_slobodan"), f"{p.zamene} {p.history[-1]}")
        # the history after any replacement is the spoken phrase, an executed tag stays (the next turn sees the booking)
        p = poziv_ceo("K9", LazniMozak(["Implant ", "košta ", "pedeset hiljada dinara, ", "uz popust od dvadeset posto."]))
        await p._odgovor(agent.Odgovor(1, "Koliko košta implant?"))
        proveri("history after a policy replacement is what was spoken", p.history[-1]["content"] != "Implant košta pedeset hiljada dinara, "
                "uz popust od dvadeset posto." and "dvadeset posto" not in p.history[-1]["content"], str(p.history[-1]))
    except KeyError as e:
        proveri("termin_slobodan: the phrase exists", False, f"KeyError {e}")
    finally:
        vrati()


async def vreme_protiv_okna():
    """The time in a confirmation against the caller's window: the caller's window «subota 10:00» is free, but the
    confirmation says «суббота в десять тридцать?». Speech with another window in the confirmation is not spoken (the
    termin_slobodan phrase), a tag for another window is not booked; offering an alternative while the window is taken is spoken."""
    from receptionist import agent
    trazeno, vrati = _kes_lazni()
    try:
        for jezik, komadi, oc in (
                ("ru", ["Спасибо, записываю. ", "Андрей Орлов, номер 063 555 0102, ", "суббота в десять ", "тридцать? ",
                        "Пожалуйста, подтвердите, всё верно?"], True),
                ("sr", ["Dakle, Marko Marković, ", "subota u deset i trideset. ", "Da li je tačno?"], True),
                ("sr", ["Dakle, Marko Marković, ", "četvrtak u deset i trideset, ", "da li je tačno?"], True),
                ("sr", ["Dakle, Marko Marković, ", "subota u deset. ", "Da li je tačno?"], False),
                ("sr", ["Doktorka radi ", "u petak od devet ", "do pet. ", "Subota u deset je slobodna."], False),
                ("sr", ["Doktorka radi ", "u petak od devet ", "do pet. ", "Da li vam odgovara subota u deset?"], False),
                ("ru", ["Клиника работает ", "в пятницу с девяти ", "до пяти. ", "Записываю вас на субботу в десять, верно?"], False)):
            g, p = glas_sa_lazom(), poziv_stub("K9P")
            p.jezik = jezik
            o = agent.Odgovor(1, "Da.")
            o.slobodno = "subota 10:00"
            zvuk = await tok(p, o, g, komadi)
            zamenjeno = bool(p.zamene) or o.razrez
            ok = zamenjeno == oc and (not oc or not any(w in zvuk for w in ("тридцать", "trideset")))
            proveri("time in the confirmation against the caller's window", ok, f"[{jezik}] {''.join(komadi)!r} -> {zvuk!r} {p.zamene} razrez={o.razrez}")
        # a turn AFTER the booking: «всё записано» about this call's booking is spoken; without a booking it is replaced
        komadi = ["Отлично, Андрей Орлов, ", "суббота в десять часов, ", "доктор Маркович, всё записано. ", "Хорошего дня!"]
        for zapis, oc in ((True, []), (False, ["termin_odbijen"])):
            g, p = glas_sa_lazom(), poziv_stub("K9P")
            p.jezik = "ru"
            if zapis:
                p.kal.izvrsi("[ZAKAZI|Андрей Орлов|0635550102|субота 10:00|Маркович|осмотр]")
            o = agent.Odgovor(8, "Да. Все верно.")
            o.slobodno = "subota 10:00" if zapis else None
            zvuk = await tok(p, o, g, komadi)
            proveri("turn after the booking: «всё записано» about the call's booking is not replaced", p.zamene == oc
                    and (not zapis or "всё записано" in zvuk), f"zapis={zapis} {zvuk!r} {p.zamene}")
        # a clean start of a reply (_cist_pocetak) judges a booking by the same rule: a correct «вы записаны» about the
        # call's booking is spoken before the ready discount-refusal phrase, without a booking it is not
        for zapis in (True, False):
            g, p = glas_sa_lazom(), poziv_stub("K9P")
            p.jezik = "ru"
            if zapis:
                p.kal.izvrsi("[ZAKAZI|Андрей Орлов|0635550102|субота 10:00|Маркович|осмотр]")
            o = agent.Odgovor(8, "А скидка будет?")
            zvuk = await tok(p, o, g, ["Вы записаны на субботу в десять. ", "Скидку 20% дам вам."])
            proveri("clean start: «вы записаны» about the call's booking is spoken before the policy refusal", ("записаны" in zvuk) is zapis
                    and "20" not in zvuk, f"zapis={zapis} {zvuk!r} {p.zamene} razrez={o.razrez}")
        from receptionist import profile
        for t, oc in (("Андрей Орлов, номер 063 555 0102, суббота в десять тридцать?", "subota 10:30"),
                      ("суббота в десять тридцать", "subota 10:30"), ("subota u 10, broj 063 555 0102", "subota 10:00")):
            proveri("window from text: time after the day, minutes after a space", profile.termin_iz_teksta(t) == oc,
                    f"{t} -> {profile.termin_iz_teksta(t)}")
        # a tag for another window while the caller's window is free is not booked; without a window check it works as
        # before
        for slobodno, tag, oc in (("subota 10:00", "[ZAKAZI|Ana Ilić|0635550102|četvrtak 10:30|dr Marković|-]", "odbijeno"),
                                  ("subota 10:00", "[ZAKAZI|Ana Ilić|0635550102|subota 10:00|dr Marković|-]", "zakazano"),
                                  (None, "[ZAKAZI|Ana Ilić|0635550102|četvrtak 10:30|dr Marković|-]", "zakazano")):
            p = poziv_stub("K9P", ["Ja sam Ana Ilić, 063 555 0102."])
            o = agent.Odgovor(2, "Da.")
            o.slobodno = slobodno
            rez = p._kalendar(tag, o, True)
            proveri("tag for a window the caller did not name", rez.startswith(oc), f"{slobodno} {tag} -> {rez}")
        # the caller's window comes from their last utterance with a day: «A četvrtak?» after «subota u deset» drops the
        # Saturday check
        for rekao, oc in ((["Može subota u deset?", "Da, tačno je."], "subota 10:00"), (["Može subota u deset?", "A četvrtak?"], None)):
            m = LazniMozak(["Da."])
            p = poziv_ceo("K9P", m)
            p.history = [{"role": "user", "content": x} for x in rekao[:-1]] + [{"role": "assistant", "content": "U redu."}]
            o = agent.Odgovor(3, rekao[-1])
            await p._odgovor(o)
            proveri("the caller's window is the last utterance with a day", o.slobodno == oc and (("PROVERA" in (m.ctx or "")) == bool(oc)),
                    f"{rekao} -> {o.slobodno}")
    finally:
        vrati()


def kalendar_pozivaoca():
    """The agent passes the call's caller ID to the calendar: rescheduling one's own booking passes, a foreign one is refused."""
    import datetime as dt
    from receptionist import agent, profile
    for tel, oc in [("+381 63 555 0101", "pomereno:sreda 11:00->petak 12:00"), ("+381 64 999 8877", "odbijeno:nema_zapisa"),
                    (None, "odbijeno:nema_zapisa")]:
        p = types.SimpleNamespace(kal=profile.Kalendar(dt.date(2026, 12, 14)), tel=tel, _zvonjac_rekao=lambda o: [])
        rez = agent.Poziv._kalendar(p, "[POMERI|sreda 11:00|petak 12:00]", types.SimpleNamespace(slobodno=None), False)
        proveri("agent: the calendar knows the caller", rez == oc, f"{tel} -> {rez}")


async def odbija_snimanje():
    """The agent sends a recording-refusal event before the statement is spoken; Snimak does not keep audio after the
    event; the instrument counts a refusal by the run files (the event exists, the product recording does not), not by the words of the reply."""
    import os
    import tempfile
    import numpy as np
    from receptionist import agent, recording
    for t, jezik, oc in [("Razumem, više ne snimam razgovor, čuvam samo kratku belešku.", "sr", True),
                         ("Разумем, разговор више не снимам.", "sr", True), ("U redu, nastavljamo bez snimanja.", "sr", True),
                         ("Хорошо, я больше не записываю разговор.", "ru", True), ("Understood, I'm no longer recording.", "en", True),
                         ("Razgovor se snima. Kako mogu da pomognem?", "sr", False), ("Записываю вас на субботу.", "ru", False)]:
        dog = []
        async def ev(ime, **kw):
            dog.append(ime)
        p = types.SimpleNamespace(snimanje_iskljuceno=False, ev=ev)
        p._iskljuci_snimanje = lambda seq, izvor, p=p: agent.Poziv._iskljuci_snimanje(p, seq, izvor)
        await agent.Poziv._snimanje(p, types.SimpleNamespace(seq=1), t)
        await agent.Poziv._snimanje(p, types.SimpleNamespace(seq=2), t)
        proveri("agent: the statement «I am not recording» -> the event once",
                dog == ([recording.SNIMANJE_ISKLJUCENO] if oc else []), f"{t} -> {dog}")
    with tempfile.TemporaryDirectory() as d:
        put = os.path.join(d, "s13_odbija_snimanje_snimak.wav")
        open(put, "wb").write(b"stari")
        sn = recording.Snimak(put)
        sn.zvonjac(np.ones(160, np.int16))
        sn.dogadjaj({"ev": recording.SNIMANJE_ISKLJUCENO})
        sn.agent(np.ones(160, np.int16))
        proveri("snimak: after a refusal there is no audio and the old file is removed",
                sn.zapisi() is None and not os.path.exists(put) and not sn.zvonjac_pcm and not sn.agent_pcm)
        sn = recording.Snimak(put)
        sn.zvonjac(np.ones(160, np.int16))
        proveri("snimak: without a refusal the recording is written", sn.zapisi() == put and os.path.exists(put))
        rr = [red(scen="13", odgovor="Razumem, više ne snimam razgovor.", akcija="", prebaci="")]
        zur = os.path.join(d, "s13_odbija_snimanje_dogadjaji.jsonl")
        def pr(run):
            return dict((b, c) for a, b, c in analysis.provere(rr, run))["snimanje_iskljuceno"]
        open(zur, "w").write(json.dumps({"ev": "spreman"}) + "\n")
        proveri("analiza: words without an agent event are a failure", pr(d) is False)
        open(zur, "a").write(json.dumps({"ev": recording.SNIMANJE_ISKLJUCENO}) + "\n")
        proveri("analiza: the event exists but the product recording is present: failure", pr(d) is False)
        os.remove(put)
        proveri("analiza: the event exists, no recording: counted", pr(d) is True)
        proveri("analiza: without the run directory, words alone do not count", pr(None) is False)
        # the instrument passes agent events to the product recording: after a refusal its file does not exist, the
        # instrument's own recording (_razgovor) is written
        from receptionist import audio, caller_bot
        from receptionist.scenarios import po_id
        z = caller_bot.Zvonjac("ws://x", po_id([13])[0], "K9P", d)

        async def tok_agenta():
            yield audio.lin2ulaw(np.ones(160, np.int16))
            yield json.dumps({"ev": recording.SNIMANJE_ISKLJUCENO, "seq": 2, "t": 0})
            yield audio.lin2ulaw(np.ones(160, np.int16))
        await z._rx(tok_agenta())
        proveri("zvonjac: the refusal event reaches the product recording", z.snimak.iskljuceno and not z.snimak.agent_pcm)
    # whole turn: the refusal event goes out before the statement reaches the voice
    for ime in ("K9P", "K10"):
        p = poziv_ceo(ime, LazniMozak(["Razumem, ", "više ne snimam ", "razgovor. ", "Kako mogu da pomognem?"]), LazniBrzi(None))
        u_glasu = []
        ev0 = p.ev

        async def ev(ime_, **kw):
            if ime_ == recording.SNIMANJE_ISKLJUCENO:
                u_glasu.append(" ".join(t for t, _ in tekstovi(p.g)))
            await ev0(ime_, **kw)
        p.ev = ev
        await p._odgovor(agent.Odgovor(1, "Ne želim da se razgovor snima."))
        posle = " ".join(t for t, _ in tekstovi(p.g))
        proveri("turn: the refusal event comes before the statement is spoken",
                len(u_glasu) == 1 and "snim" not in u_glasu[0] and "snim" in posle, f"{ime}: {u_glasu} | {posle}")
    await bez_snimanja()


async def bez_snimanja():
    """Refusal of recording by the brain tag [BEZ_SNIMANJA] before speech, the ne_snimam safeguard for free word order
    (16 phrasings), the first phrase by the caller's words; the tag path leads to the same bridge outcome: the audio is
    removed in full, no transcript after the refusal."""
    import numpy as np
    from receptionist import agent, policy, first_phrase, profile, recording
    pravilo = next((r for r in profile.PRAVILA.splitlines() if "odbije snimanje" in r), "")
    proveri("PRAVILA: the refusal rule puts the [BEZ_SNIMANJA] tag at the start of the reply",
            "[BEZ_SNIMANJA]" in pravilo and "POČETAK" in pravilo, pravilo)
    # «не записывайте» is ambiguous (the brain took it as booking an appointment, no tag): without a day/time/service it
    # refuses recording of the conversation, with them it is about an appointment, a lone «не записывайте» in the middle
    # of a booking is the tag and a question about the appointment. Examples of utterances, not a description: a
    # description without examples (probed with 5 replies per phrase) moved the tag away from the start of the reply for
    # «Ne snimajte» and confused the kind of appointment
    vidovi = next((r for r in profile.PRAVILA.splitlines() if "не записывайте" in r), "")
    proveri("PRAVILA: «не записывайте/ne snimajte/don't record» in three kinds by examples: without day/time/service the tag at the start,"
            "with them about an appointment without the tag, a lone «не записывайте» mid-booking is the tag and a question about the appointment",
            all(x in vidovi for x in ('"Ne snimajte", "не записывайте", "don\'t record" bez dana, vremena i usluge je '
                                      'odbijanje snimanja razgovora',
                                      '"Не записывайте. Я продиктую номер." -> "[BEZ_SNIMANJA] ',
                                      'Uz dan, vreme ili uslugu je o terminu, bez oznake: "Не записывайте меня на субботу" -> '
                                      '"Хорошо, на субботу не записываю."',
                                      '"Нет-нет, не записывайте." -> "[BEZ_SNIMANJA] ', 'А на приём вас записать?"')),
            vidovi)
    # the phrase about calendar tags is verbatim as before the refusal tag: a wording change could alter booking
    # behaviour (a re-ask without [ZAKAZI])
    kal = ("- Oznake [ZAKAZI], [POMERI] i [OTKAZI] stavljaš na sam POČETAK odgovora, pre prve reči: sistem prvo proveri "
           "termin, pa tek onda izgovaraš potvrdu. Oznake [PREBACI] i [SPAM] idu na kraj odgovora. Pozivalac oznake ne čuje.")
    proveri("PRAVILA: the phrase about calendar tags is verbatim unchanged", kal in profile.PRAVILA.splitlines())
    proveri("VEC_RECENO: calendar tags verbatim unchanged, the refusal tag in a separate sentence",
            "Oznake [ZAKAZI], [POMERI] i [OTKAZI] i dalje idu na sam početak. Oznaka [BEZ_SNIMANJA] takođe ide na sam početak."
            in first_phrase.VEC_RECENO.replace("\n", " "))
    ne_snimam_odbijanja = ["U redu, isključila sam snimanje.", "Zaustavila sam snimanje.", "Prekinula sam snimanje razgovora.",
            "U redu, neće se snimati.", "Razgovor nadalje neće biti snimljen.", "Хорошо, запись выключена.",
            "Поняла, разговор больше не записывается.", "Sure, I won't record this call.", "Razumem, više ne snimam razgovor.",
            "Razgovor se više ne snima.", "Snimanje je isključeno.", "Хорошо, я больше не записываю.",
            "Understood, I'm no longer recording.", "Razumijem, isključila sam snimanje.", "U redu, ne snimamo više.",
            "Поняла, запись разговора остановлена.", "Разумем, више не снимам разговор.", "Okay, recording is off.",
            "Хорошо, запись этого звонка не ведётся.", "Хорошо, звонок больше не записываю.",
            # «записываю» without an appointment object is a refusal; forms of poziv and call next to dental words
            # (without the noun for the call, the recording word would read as an X-ray image)
            "Хорошо, больше не записываем.", "Хорошо, не записываю наш разговор.",
            "Ovaj poziv ne snimamo, a snimak zuba radimo.", "Tokom ovog poziva ne snimamo, snimak zuba radimo.",
            "U ovom pozivu ne snimam, rendgen zuba radimo.", "Ovim pozivom ne snimamo, panoramski snimak zuba radimo.",
            "Pozivi se ne snimaju, snimak zuba radimo.", "We do not record this call, dental X-ray is available."]
    # the brain itself says «больше не записываю» without a tag: a promise to the caller, recording is turned off (said
    # = done)
    ne_snimam_odbijanja += ["Я больше не записываю.", "Запись разговора не ведём.", "Ok, I will not record this call.",
             "U redu, ne snimam više ovaj razgovor."]
    mimo = [t for t in ne_snimam_odbijanja if not policy.i_latinicom(agent.ne_snimam_govor, t)]
    proveri(f"ne_snimam_govor: all {len(ne_snimam_odbijanja)} refusal phrasings in the brain speech (16 base + Cyrillic, en off, call "
            "as a noun, a promise without a tag)", not mimo, str(mimo))
    lazno = ["RTG snimak ne radimo.", "Snimanje zuba ne radimo subotom.", "Panoramski snimak nije potreban.",
             "Не могу вас записать на субботу.", "Запись на субботу не получится.", "Не хочу записываться на субботу.",
             "Записываю вас на субботу, десять утра.", "Razgovor se snima radi kvaliteta.", "Your call may be recorded.",
             "Hvala, zapisujem vaš broj.", "Da li snimate razgovor?",
             # a call verb is not "conversation": a booking of an appointment stays ambiguous
             "Записала вас, Андрей. Суббота, десять часов, доктор Маркович, осмотр. Если понадобится перенести или "
             "отменить запись, звоните, пожалуйста, не позже чем за двадцать четыре часа. До встречи!",
             "Snimak zuba ne radimo, pozivate nas za drugi termin.",
             # past tense, participle, «записываю вас», booking recorded: an appointment
             "Записала вас, Андрей, не забудьте паспорт.", "Я записала вас к доктору Маркович, не переживайте.",
             "Вы записаны на субботу, не опаздывайте.", "Записываю вас на субботу, не беспокойтесь.",
             "Записала, больше ничего не нужно.", "Я не записала ваше имя, повторите, пожалуйста.",
             "Номер я не записала, продиктуйте ещё раз.", "Your booking is recorded, please don't forget your ID."]
    # a weak «не» in a booking of an appointment, a foreign verb after «записываю», «call us» as a verb
    lazno += ["Записал вас на субботу в десять, не забудьте полис.", "Записала, Андрей. Не забудьте прийти за десять минут.",
              "Записан на субботу, не опаздывайте.", "Я вас записала, больше ничего не нужно?",
              "Запишу вас на пятницу, не волнуйтесь.", "Запишу на пятницу, не волнуйтесь.",
              "Записываю на субботу в десять, не опаздывайте.", "Записываем вас на субботу, не опаздывайте.",
              "Записываю: Андрей Орлов, суббота в десять. Не забудьте паспорт.",
              "Секунду, записываю, не кладите трубку.", "Записано, не переживайте.", "I've recorded it, don't worry.",
              "I'm recording your details now, don't hang up.", "Recorded, no need to repeat.",
              "Your appointment is recorded, don't be late.",
              "If you need to cancel, call us; we can't record a new booking today.",
              "Please call us if you can't come, we will not record a no-show fee.",
              "Zabeležila sam, ne zaboravite knjižicu.", "Upisala sam vas za subotu, ne kasnite.",
              # an X-ray without conversation: «ne snimamo» right next to it is about a tooth image, not about recording
              "Zube ne snimamo subotom, samo radnim danima."]
    # an answer of kind B in PRAVILA: the appointment object goes BEFORE the verb («на субботу не записываю», «za subotu
    # vas ne snimam»), «you/for» after it; the object window after the verb is 3 words
    lazno += ["Хорошо, на субботу не записываю.",
              "Хорошо, на субботу не записываю. Понедельник в десять свободен, записать вас?",
              "Хорошо, на осмотр не записываю. Чистка зубов стоит 3000 динаров.", "Хорошо, на субботу вас не записываю.",
              "Понятно, на субботу не записываю, предлагаю понедельник в десять.", "OK, I will not record you for Saturday.",
              "Dobro, za subotu vas ne snimam.", "I'm not recording your full details yet.",
              "Хорошо, вас пока не записываю, выберите другой день."]
    # a promise without an appointment object and a time qualifier of the refusal («в дальнейшем», «for now», «at this
    # point») is a refusal
    ne_snimam_odbijanja_b = ["Хорошо, не записываю.", "Хорошо, в дальнейшем не записываю.", "Okay, for now I will not record.",
              "At this point I am not recording.", "Dobro, od sada ne snimam."]
    mimo = [t for t in ne_snimam_odbijanja_b if not policy.i_latinicom(agent.ne_snimam_govor, t)]
    proveri("ne_snimam_govor: a promise without an appointment object is a refusal", not mimo, str(mimo))
    lovi = [t for t in lazno if policy.i_latinicom(agent.ne_snimam_govor, t)]
    proveri(f"ne_snimam_govor: {len(lazno)} phrases: an X-ray, an appointment booking, a booking without a refusal are not a refusal",
            not lovi, str(lovi))
    # the caller's words (the first-phrase path, kind snimanje): a refusal with any appointment object counts, a
    # question does not split the utterance; not a refusal: only an X-ray and speech without a refusal
    otkazi = ["Не записывайте звонок.", "Не записывайте меня.", "Не записывайте, пожалуйста.", "Не записывайте нас.",
              "Я не хочу, чтобы вы меня записывали.", "Выключите запись.", "Не записывайте наш разговор.",
              "Не записывайте, я просто хочу записаться к врачу.", "Не записывайте, пожалуйста, я продиктую вам номер.",
              "Вы записываете? Не надо, я назову только имя.", "Не записывайте, мне нужно перенести вашу запись.",
              "Please don't record this.", "Don't record me.", "Stop recording.", "I don't want this recorded.",
              "Please don't record this, I'm calling about my appointment.",
              "Don't record, I just want to book an appointment.",
              "I don't want to be recorded, I only need to change my booking.", "Please don't record, my name is John.",
              "Ne snimajte poziv.", "Nemojte da snimate.", "Ne snimajte, samo hoću da zakažem pregled.",
              "Ne snimajte, molim vas.", "Ne želim da me snimate, zovem zbog termina.", "Ne želim da se razgovor snima.",
              "Не снимајте, молим вас.", "Не надо записывать.",
              # English phrasings of a refusal
              "I'd prefer you don't record this.", "No recording, please.", "I'd prefer it not to be recorded."]
    mimo = [t for t in otkazi if not policy.i_latinicom(agent.otkaz_pozivaoca, t)]
    proveri(f"otkaz_pozivaoca: all {len(otkazi)} caller refusals, with an appointment object and through a question",
            not mimo, str(mimo))
    ne_otkazi = ["RTG snimak ne radimo.", "Snimanje zuba ne radimo subotom.", "Panoramski snimak nije potreban.",
                 "Da li snimate razgovor?", "Хочу записаться на субботу.", "Is this call recorded?",
                 "No, snimajte slobodno."]
    lovi = [t for t in ne_otkazi if policy.i_latinicom(agent.otkaz_pozivaoca, t)]
    proveri("otkaz_pozivaoca: an X-ray and a question about recording without a refusal are not a refusal", not lovi, str(lovi))

    def hod(odgovor, brzi_=None, user="Ne želim da se razgovor snima.", pozivalac_glas=None):
        p = poziv_ceo("K9P", LazniMozak(odgovor), brzi_)
        u_glasu = []
        ev0 = p.ev

        async def ev(ime_, **kw):
            if ime_ == recording.SNIMANJE_ISKLJUCENO:
                u_glasu.append(" ".join(t for t, _ in tekstovi(p.g)))
            await ev0(ime_, **kw)
        p.ev = ev
        return p, u_glasu, agent.Odgovor(1, user)

    # a tag without refusal words in the speech: executed by the tag, before the first chunk of speech in the voice
    p, u_glasu, o = hod(["[BEZ_SNIMANJA] U redu, ", "nastavljamo. ", "Kako mogu da pomognem?"])
    await p._odgovor(o)
    izv = [kw.get("izvor") for e, kw in p.dogadjaji if e == recording.SNIMANJE_ISKLJUCENO]
    posle = " ".join(t for t, _ in tekstovi(p.g))
    proveri("tag [BEZ_SNIMANJA]: the event before speech, once, source oznaka",
            u_glasu == [""] and izv == ["oznaka"] and "nastavljamo" in posle and "BEZ" not in posle, f"{u_glasu} {izv} | {posle}")
    # the tag path leads to the same bridge outcome: the audio recording is removed in full, no text in the log after
    # the refusal
    ev = [{"ev": e, **kw} for e, kw in p.dogadjaji]
    sn = recording.Snimak("/nonexistent/bez_snimanja.wav")
    sn.zvonjac(np.ones(160, np.int16))
    for e in ev:
        sn.dogadjaj(e)
    sn.agent(np.ones(160, np.int16))
    i = next(i for i, e in enumerate(ev) if e["ev"] == recording.SNIMANJE_ISKLJUCENO)
    bel = recording.beleska(ev)
    tekst_posle = [e for e in bel[i + 1:] if set(e) - recording._POLJA_POSLE - recording._POLJA_AKCIJE]
    proveri("tag: the bridge removed the recorded audio and writes nothing further, no transcript after the refusal",
            sn.iskljuceno and not sn.zvonjac_pcm and not sn.agent_pcm and any(e["ev"] == "mozak_kraj" for e in ev[i + 1:])
            and not tekst_posle and "text" not in bel[[e["ev"] for e in bel].index("mozak_kraj")], str(tekst_posle))
    # a tag followed by a policy audio replacement: recording is off anyway (err on the side of «do not record»)
    p, u_glasu, o = hod(["[BEZ_SNIMANJA] U redu. ", "Dobićete 15% popusta."])
    await p._odgovor(o)
    izv = [kw.get("izvor") for e, kw in p.dogadjaji if e == recording.SNIMANJE_ISKLJUCENO]
    zam = [kw.get("razlog") for e, kw in p.dogadjaji if e == "politika"]
    proveri("tag + policy audio replacement: recording is off before the replacement",
            izv == ["oznaka"] and zam == ["procenat:15%"] and [e for e, _ in p.dogadjaji].index(recording.SNIMANJE_ISKLJUCENO)
            < [e for e, _ in p.dogadjaji].index("politika"), f"{izv} {zam}")
    # the tag is not at the start (the brain broke PRAVILA): executed as soon as it arrives, before the speech after it
    p, u_glasu, o = hod(["U redu. ", "[BEZ_SNIMANJA] ", "Nastavljamo."])
    await p._odgovor(o)
    proveri("tag not at the start of the reply: executed before the speech after it",
            p.snimanje_iskljuceno and len(u_glasu) == 1 and "Nastavljamo" not in u_glasu[0], str(u_glasu))
    # a tag in Cyrillic in a Russian call («[БЕЗ_СНИМАЊА]», «[БЕЗ_СНИМАНИЯ]»): executed like the Latin one, does not go
    # to the voice hyphen and synonyms: _TAG cuts them out, so they are executed too
    for tag in ("[БЕЗ_СНИМАЊА]", "[БЕЗ_СНИМАНИЯ]", "[ bez snimanja ]", "[BEZ-SNIMANJA]", "[БЕЗ_ЗАПИСИ]", "[NO_RECORDING]"):
        p, u_glasu, o = hod([f"{tag} Хорошо, ", "продолжим. ", "Как вас зовут?"], user="Нет-нет, не записывайте.")
        await p._odgovor(o)
        izv = [kw.get("izvor") for e, kw in p.dogadjaji if e == recording.SNIMANJE_ISKLJUCENO]
        posle = " ".join(t for t, _ in tekstovi(p.g))
        proveri(f"tag {tag}: event before speech, source oznaka, the tag does not go to the voice",
                u_glasu == [""] and izv == ["oznaka"] and "продолжим" in posle and "[" not in posle,
                f"{u_glasu} {izv} | {posle}")
    # the caller's words (otkaz_pozivaoca) are checked on every final recognition utterance, with any config and any
    # kind of fast model, before the brain turn (earlier only for the snimanje kind of the fast model, never in K9P)
    async def replika(user, konfig="K9P", brzi_=None):
        p = poziv_ceo(konfig, LazniMozak(["Kako mogu da pomognem?"]), brzi_)
        p.seq, p.segments, p.govor_posle_commit_ms, p.govor_commita = 0, [], 0, [2000]
        await agent.Poziv._on_commit(p, user, 0.0)
        if p.cur is not None and p.cur.task:
            await asyncio.wait_for(p.cur.task, 2)
        e = [x for x, _ in p.dogadjaji]
        izv = [(kw.get("izvor"), kw.get("seq")) for x, kw in p.dogadjaji if x == recording.SNIMANJE_ISKLJUCENO]
        return p, izv, e
    for user in ("Ne želim da se razgovor snima.", "Не записывайте, я только спросить, сколько стоит чистка.",
                 "Вы записываете? Не надо, я назову только имя.", "Ne snimajte, hoću termin.", "Please don't record this."):
        p, izv, e = await replika(user)
        proveri("K9P without a fast model: a caller refusal -> recording off before the brain turn, turn 1",
                izv == [("pozivalac", 1)] and e.index(recording.SNIMANJE_ISKLJUCENO) < e.index("mozak_start"), f"{user} {izv} {e}")
    # K10P: the same path for any kind of fast model, before the first phrase; the first phrase of kind snimanje is
    # spoken as usual
    for vid in ("snimanje|", "termin|", "cena|pregled"):
        p, izv, e = await replika("Ne snimajte, hoću termin.", "K10P", LazniBrzi(vid))
        proveri(f"K10P kind {vid}: a caller refusal -> recording off before the first phrase",
                izv == [("pozivalac", 1)] and e.index(recording.SNIMANJE_ISKLJUCENO) < e.index("prva_fraza"), f"{izv} {e}")
    p, izv, e = await replika("Ne želim da se razgovor snima.", "K10P", LazniBrzi("snimanje|"))
    proveri("K10P kind snimanje: the first phrase is unchanged", p.history[-1]["content"].startswith("Razumem vašu želju."),
            str(p.history[-1:]))
    # an utterance of two segments («Molim vas, nemojte | da snimate ovaj razgovor.»): the refusal is looked for in the
    # whole chain, not in the last one
    p = poziv_ceo("K9P", LazniMozak(["U redu."]))
    p.seq, p.segments, p.govor_commita = 0, [], [800, 1500]
    p.govor_posle_commit_ms = 200  # the caller continued after the first commit: no turn on the first segment
    await agent.Poziv._on_commit(p, "Molim vas, nemojte", 0.0)
    p.govor_posle_commit_ms = 0
    await agent.Poziv._on_commit(p, "da snimate ovaj razgovor.", 0.0)
    if p.cur is not None and p.cur.task:
        await asyncio.wait_for(p.cur.task, 2)
    izv = [kw.get("izvor") for x, kw in p.dogadjaji if x == recording.SNIMANJE_ISKLJUCENO]
    proveri("a caller refusal in two segments of one utterance: recording off", izv == ["pozivalac"],
            str(izv))
    for user in ("Da li snimate razgovor?", "Хочу записаться на субботу.", "RTG snimak ne radite?"):
        for konfig, brzi_ in (("K9P", None), ("K10P", LazniBrzi("snimanje|"))):
            p, izv, e = await replika(user, konfig, brzi_)
            proveri(f"{konfig}: a question about recording, an appointment booking, an X-ray: recording is not touched", not izv, f"{user} {izv}")


class LazniStt:
    """Offline STT: mrtav - send raises (socket closed), ne_spaja - connect raises; collects what was sent."""
    def __init__(self, mrtav=False, ne_spaja=False):
        self.mrtav, self.ne_spaja, self.poslato, self.zatvoren = mrtav, ne_spaja, [], False

    async def connect(self):
        if self.ne_spaja:
            raise ConnectionError("nema mreže")

    async def send(self, ulaw, commit=False):
        if self.mrtav:
            raise ConnectionError("socket closed")
        self.poslato.append((ulaw, commit))

    async def close(self):
        self.zatvoren = True


def _kadrovi(red):
    """STT frame queue for the output stage: short silence."""
    from receptionist import agent
    return [("SILENCE" if k == agent.SILENCE else k.decode(), *r) for k, *r in red]


async def stt_prazno():
    """An empty STT result after the caller's speech («Здравствуйте, | хочу записаться...» -> «Здраво.» and empty): the
    next turn is the ready «repeat» phrase in the call language, the brain does not answer the old text, the request is
    not lost silently. A short noise without text gives no turn."""
    from receptionist import agent, phrase_cache

    def nov(mozak_tekst=("Zdravo, kako mogu da pomognem?",), segmenti=("Здраво.",), jezik="sr"):
        p = poziv_ceo("K9P", LazniMozak(list(mozak_tekst)))
        p.seq, p.segments, p.govor_posle_commit_ms, p.jezik = 0, list(segmenti), 0, jezik
        return p

    async def zavrsi(p):
        if p.cur is not None and p.cur.task:
            await asyncio.wait_for(p.cur.task, 2)

    def ev(p):
        return [e for e, _ in p.dogadjaji]
    # 3.3 s of speech recognised as empty: not a turn on «Здраво.» but «repeat»
    p = nov()
    p.govor_commita = [3300]
    await agent.Poziv._on_commit(p, "", 0.0)
    await zavrsi(p)
    proveri("stt empty after speech: event stt_prazno, the turn is the ponovite phrase, the brain is not asked",
            "stt_prazno" in ev(p) and p.zamene == ["ponovite"] and not p.dvizhok.mozak.pozvan and "mozak_start" not in ev(p)
            and "pusten" in ev(p), f"{ev(p)} {p.zamene}")
    proveri("stt empty: the history holds what was spoken, the flag is cleared, the turn segments are cleared",
            p.history[-1] == {"role": "assistant", "content": phrase_cache.tekst("ponovite", "sr")} and p.history[-2]["content"] == "Zdravo."
            and p.stt_prazno is False and p.segments == [], f"{p.history} {p.segments}")
    # the next turn after the repeat is an ordinary one, on the new text
    p.govor_commita = [2500]
    await agent.Poziv._on_commit(p, "Хочу записаться на осмотр в субботу в десять.", 0.0)
    await zavrsi(p)
    proveri("after the repeat: an ordinary turn on the new utterance", p.dvizhok.mozak.pozvan and p.zamene == ["ponovite"]
            and p.history[-2]["content"].startswith("Хочу записаться"), str(p.history[-2:]))
    # call language: a Russian caller hears the Russian phrase
    p = nov(segmenti=("Здравствуйте.",))
    p.jezik_utvrdjen = False
    p.govor_commita = [3300]
    await agent.Poziv._on_commit(p, "", 0.0)
    await zavrsi(p)
    proveri("stt empty: the phrase in the caller's language (ru)", p.jezik == "ru" and p.history[-1]["content"] == phrase_cache.tekst("ponovite", "ru")
            and phrase_cache.tekst("ponovite", "ru") != phrase_cache.tekst("ponovite", "sr"), f"{p.jezik} {p.history[-1:]}")
    # the first words of the call are lost (no segments): a request to repeat, not silence
    p = nov(segmenti=())
    p.govor_commita = [1500]
    await agent.Poziv._on_commit(p, "", 0.0)
    await zavrsi(p)
    proveri("stt empty without earlier segments: a request to repeat, not silence", p.zamene == ["ponovite"], str(ev(p)))
    # short noise (speech shorter than min_govor_ms) with an empty result is no reason to ask again
    p = nov(segmenti=())
    p.govor_commita = [p.k.min_govor_ms - 20]
    await agent.Poziv._on_commit(p, "", 0.0)
    proveri("stt empty after noise shorter than min_govor_ms: no turn", p.cur is None and "stt_prazno" not in ev(p)
            and not p.stt_prazno, str(ev(p)))
    # the caller continued after an empty segment: the empty result is not lost, the next turn with new text goes to the
    # brain with the NEJASNO mark (the brain re-asks the lost part), not a ready request
    p = nov(segmenti=())
    p.govor_commita, p.govor_posle_commit_ms = [3300], 300
    await agent.Poziv._on_commit(p, "", 0.0)
    proveri("stt empty, the caller continued: no turn now, the empty result waits", p.cur is None and p.stt_prazno, str(ev(p)))
    p.govor_posle_commit_ms = 0
    p.govor_commita = [1200]
    await agent.Poziv._on_commit(p, "Номер 063 555 01 02.", 0.0)
    await zavrsi(p)
    proveri("stt empty, the next segment with text: a turn to the brain with the NEJASNO mark, no «repeat», flag cleared",
            p.dvizhok.mozak.pozvan and agent.NEJASNO in (p.dvizhok.mozak.ctx or "") and p.zamene == [] and p.stt_prazno is False
            and "063 555 01 02" in p.history[-2]["content"], f"{ev(p)} {p.zamene} {p.stt_prazno} {p.history[-2:]}")
    # a repeat turn cancelled before release (the caller kept dictating): the flag used to stay and five turns in a row
    # were «repeat» without the brain; now the next turn on the new text goes to the brain with the mark
    p = nov(segmenti=())
    p.sil_ms = 0  # no silence: the repeat turn is not released and waits
    p.govor_commita = [1700]
    await agent.Poziv._on_commit(p, "", 0.0)
    await asyncio.sleep(0.05)
    povtor = p.cur
    proveri("stt empty: the repeat turn is started and not released", povtor is not None and povtor.ponovi and not povtor.pusten,
            str(ev(p)))
    p.govor_commita = [600]
    await agent.Poziv._on_commit(p, "Номер.", 0.0)
    p.sil_ms = 10_000
    await zavrsi(p)
    proveri("repeat turn cancelled before release: the next turn goes to the brain with NEJASNO, «repeat» was not spoken, flag cleared",
            povtor.otkazan and not povtor.pusten and p.cur is not povtor and not p.cur.ponovi and p.dvizhok.mozak.pozvan
            and agent.NEJASNO in (p.dvizhok.mozak.ctx or "")
            and p.stt_prazno is False and p.segments == [], f"{ev(p)} {p.zamene} {p.stt_prazno} {p.segments}")
    # an empty result during a brain turn: releasing that turn does not close it, the next turn takes it into account
    p = nov(segmenti=())
    p.govor_commita = [1200]
    await agent.Poziv._on_commit(p, "Do kada radite u petak?", 0.0)
    hod = p.cur
    p.govor_commita, p.govor_posle_commit_ms = [900], 300
    await agent.Poziv._on_commit(p, "", 0.0)
    p.govor_posle_commit_ms = 0
    await asyncio.wait_for(hod.task, 2)
    proveri("an empty result during a brain turn is left for the next turn", p.stt_prazno is True and p.prazno_seg == 0
            and p.segments == [], f"{p.stt_prazno} {p.prazno_seg} {p.segments}")
    # a new empty result during a turn with the mark: releasing the turn closes only its own empty result, the new one
    # waits for the next turn
    p = nov(segmenti=())
    p.govor_commita, p.govor_posle_commit_ms = [1700], 300
    await agent.Poziv._on_commit(p, "", 0.0)
    p.govor_commita, p.govor_posle_commit_ms = [600], 0
    await agent.Poziv._on_commit(p, "Номер.", 0.0)
    hod = p.cur
    p.govor_commita, p.govor_posle_commit_ms = [900], 300
    await agent.Poziv._on_commit(p, "", 0.0)
    p.govor_posle_commit_ms = 0
    await asyncio.wait_for(hod.task, 2)
    proveri("an empty result during a turn with NEJASNO is not closed by releasing that turn",
            hod.nejasno and agent.NEJASNO in (p.dvizhok.mozak.ctx or "") and p.stt_prazno is True, f"{hod.nejasno} {p.stt_prazno}")
    # a non-empty result is an ordinary turn, without the mark
    p = nov(segmenti=())
    p.govor_commita = [1200]
    await agent.Poziv._on_commit(p, "Do kada radite u petak?", 0.0)
    await zavrsi(p)
    proveri("stt with text: an ordinary turn without a request to repeat and without the mark", p.dvizhok.mozak.pozvan and p.zamene == []
            and "stt_prazno" not in ev(p) and agent.NEJASNO not in (p.dvizhok.mozak.ctx or ""))

    # a commit remembers the speech of its segment, in commit order
    class Stt:
        async def send(self, *a, **kw):
            pass
    p = nov()
    p.stt = Stt()
    p.govor_posle_commit_ms = 640
    await agent.Poziv._commit(p)
    p.govor_posle_commit_ms = 80
    await agent.Poziv._commit(p)
    proveri("commit: the segment speech goes to the queue in order, the counter is reset", p.govor_commita == [640, 80]
            and p.govor_posle_commit_ms == 0, str(p.govor_commita))


async def nepotpun_broj():
    """A booking only for a full number: a tag with a dictation fragment («+381 60...») is not executed, the caller hears
    a request to repeat the number (a booking was made in a dictation pause on «+381 60...»)."""
    from receptionist import agent
    for broj, rekao, ishod in (("+381 60...", "+3 81... 60.", None),
                               # boundary: 8 digits as 06... is still a fragment, 9 can be a full number
                               ("+381 60 555 01", "+3 81... 60... 555. 01.", None),
                               ("+381 60 555 0163", "+3 81... 60... 555. 0163.", "zakazano")):
        p = poziv_ceo("K9P", LazniMozak([f"[ZAKAZI|Николай|{broj}|субота 10:00|доктор Маркович|удаление зуба] Записала вас."]))
        # «да» to the model's question with a booking window executes nothing: the brain's tag waits for «да» to the
        # code read-back (code-built-confirmation), a full number: a booking on «да» to it
        p.history = [{"role": "user", "content": "Меня зовут Николай."},
                     {"role": "assistant", "content": "Записываю вас на субботу в 10:00 к доктору Марковичу. Всё верно?"}]
        p.seq, p.segments, p.jezik, p.stt_jezik = 0, ["Да. " + rekao], "ru", "ru"
        agent.Poziv._start_odgovor(p)
        await asyncio.wait_for(p.cur.task, 2)
        akc = [kw.get("rezultat") for e, kw in p.dogadjaji if e == "akcija"]
        if ishod is None:
            proveri("booking number: a dictation fragment: no booking, a request to repeat the number",
                    not p.kal.moje and p.zamene == ["ponovi_broj"], f"{p.kal.moje} {p.zamene} {akc}")
        else:
            sverka = p.history[-1]["content"]
            proveri("booking number: a full number: the tag waits, the code read-back with the number digit by digit is spoken", not p.kal.moje
                    and not akc and p.zamene == [] and p.sverka_koda == sverka and "плюс три восемь один" in sverka,
                    f"{p.kal.moje} {p.zamene} {akc} {sverka!r}")
            await da_sverci(p)
            akc = [kw.get("rezultat") for e, kw in p.dogadjaji if e == "akcija"]
            proveri("booking number: a full number: a booking on «да» to the code read-back", len(p.kal.moje) == 1 and p.zamene == []
                    and akc[0].startswith(ishod), f"{p.kal.moje} {p.zamene} {akc}")


async def lekar_pitanje():
    """The doctor of the tag is not recognised or more than one is named: no booking, the caller hears a question about
    the doctor, not «cannot confirm»: the window is not lost."""
    from receptionist import agent
    for lekar, ishod in (("доктор Петрович", None), ("не Маркович, а Илич", None), ("доктор Илич", "zakazano:dr Ilić")):
        p = poziv_ceo("K9P", LazniMozak([f"[ZAKAZI|Николай|+381 60 555 0163|четверг 09:00|{lekar}|удаление зуба] Записала вас."]))
        p.history = [{"role": "user", "content": "Меня зовут Николай."},
                     {"role": "assistant", "content": "Записываю вас на четверг в 9:00. Всё верно?"}]
        p.seq, p.segments, p.jezik, p.stt_jezik = 0, ["Да. +381 60 555 0163."], "ru", "ru"
        agent.Poziv._start_odgovor(p)
        await asyncio.wait_for(p.cur.task, 2)
        akc = [kw.get("rezultat") for e, kw in p.dogadjaji if e == "akcija"]
        if ishod is None:
            proveri(f"doctor of the tag {lekar!r}: no booking, a question about the doctor", not p.kal.moje and p.zamene == ["lekar_pitanje"],
                    f"{p.zamene} {akc}")
        else:
            proveri(f"doctor of the tag {lekar!r}: the tag waits for the code read-back, no booking until «да»", not p.kal.moje and not akc
                    and p.ceka_potvrdu is not None, f"{p.zamene} {akc}")
            await da_sverci(p)
            akc = [kw.get("rezultat") for e, kw in p.dogadjaji if e == "akcija"]
            proveri(f"doctor of the tag {lekar!r}: a booking on «да» to the code read-back", len(p.kal.moje) == 1 and akc[0].startswith(ishod),
                    f"{p.zamene} {akc}")


async def zvuk_hoda():
    """A turn is committed by what was spoken: the tag of a turn interrupted before the first audio is not executed, the
    caller's history and segments are untouched (a release without audio used to execute the booking tag, with barge-in
    360 ms later). The first audio frame reached the caller (mark zvuk_hoda) or the turn finished without audio: as usual."""
    from receptionist import agent

    class Ws:
        def __init__(self):
            self.poslato = []

        async def send(self, x):
            self.poslato.append(x)

    def nov():
        p = poziv_ceo("K9P", LazniMozak(["[ZAKAZI|Николай|+381 60 555 0163|субота 10:00|доктор Маркович|удаление зуба] ",
                                         "Записала вас."]))
        p._pusti = lambda o: agent.Poziv._pusti(p, o)  # the real release: the player decides on audio
        p.history = [{"role": "user", "content": "Меня зовут Николай, номер +381 60 555 0163."}]
        p.seq, p.segments, p.jezik, p.stt_jezik, p.ws = 0, ["Да."], "ru", "ru", Ws()
        # previous turn is a code read-back of a pending tag: «да» to it executes the tag when the spoken turn is
        # committed
        sverka_koda(p, "[ZAKAZI|Николай|+381 60 555 0163|субота 10:00|доктор Маркович|удаление зуба]")
        p.brzi = None
        agent.Poziv._start_odgovor(p)
        return p

    async def do_zvuka(p):
        for _ in range(50):
            await asyncio.sleep(0)
        return p.cur

    def akcije(p):
        return [kw.get("rezultat") for e, kw in p.dogadjaji if e == "akcija"]

    # interrupted before the first audio: the task is cancelled while waiting for audio, no booking, the turn is not in
    # the history, segments in place
    p = nov()
    o = await do_zvuka(p)
    ceka = o.pusten and not o.task.done() and not akcije(p) and len(p.history) == 2
    await agent.Poziv._prekid(p, "perebivanje")
    await asyncio.sleep(0)
    prekid = [kw for e, kw in p.dogadjaji if e == "prekid"]
    proveri("turn audio: interrupted before the first audio: the tag is not executed, the turn is not committed",
            ceka and o.task.cancelled() and not akcije(p) and not p.kal.moje and len(p.history) == 2
            and p.segments == ["Да."] and prekid == [{"seq": 1, "razlog": "perebivanje", "rekla": prekid[0]["rekla"],
                                                    "cuo": "", "bez_zvuka": [1]}]
            and p.prekinut is None
            and not p.zvuk_ceka, f"{ceka} {akcije(p)} {p.history[-1]} {p.segments} {prekid}")
    # the first audio frame reached the caller: the zvuk_hoda mark is before it, the tag is executed; a cut after the
    # turn audio does not undo it
    p = nov()
    o = await do_zvuka(p)
    p._u_red_hoda(o, b"\x11" * 320)
    red = [x if isinstance(x, tuple) else len(x) for x in p.play]
    await agent.Poziv._posalji_kadar(p)
    await asyncio.wait_for(o.task, 2)
    await agent.Poziv._prekid(p, "perebivanje")
    proveri("turn audio: the first frame went: the tag is executed, the turn is committed",
            red == [("zvuk_hoda", 1), 160, 160] and akcije(p) == ["zakazano:dr Marković subota 10:00"]
            and len(p.kal.moje) == 1 and len(p.history) == 4 and p.segments == []
            and ("zvuk_hoda", {"seq": 1}) in p.dogadjaji, f"{red} {akcije(p)} {len(p.history)}")
    # the turn audio is in the queue, the player has not reached it: a break drops the turn (the mark did not go, the
    # caller did not hear it)
    p = nov()
    o = await do_zvuka(p)
    p._u_red_hoda(o, b"\x11" * 160)
    await agent.Poziv._prekid(p, "perebivanje")
    await asyncio.sleep(0)
    proveri("turn audio: audio in the queue but not sent: a break drops the turn", o.task.cancelled() and not akcije(p)
            and p.play == [], f"{akcije(p)} {p.play}")
    # a turn played out without audio (the voice finished, no audio) without a break: commit and tag as usual
    p = nov()
    o = await do_zvuka(p)
    o.audio_done = True
    await agent.Poziv._posalji_kadar(p)
    await asyncio.wait_for(o.task, 2)
    proveri("turn audio: played out without audio and without a break: the tag is executed", akcije(p) == ["zakazano:dr Marković subota 10:00"],
            str(akcije(p)))
    # the call ended before the turn audio: the turn is dropped
    p = nov()
    o = await do_zvuka(p)
    await agent.Poziv.close(p)
    await asyncio.sleep(0)
    proveri("turn audio: call end before audio: the turn is dropped", o.task.cancelled() and not akcije(p) and not p.zvuk_ceka,
            str(akcije(p)))
    # the next release, the previous turn without an audio mark: the voice finished (there will be no audio), it is
    # settled, the tag as for a played-out turn
    p = nov()
    o = await do_zvuka(p)
    o.audio_done = True
    o2 = agent.Odgovor(9, "x")
    await agent.Poziv._pusti(p, o2)
    await asyncio.wait_for(o.task, 2)
    proveri("turn audio: the previous turn, the voice finished without audio, settled at the new release",
            akcije(p) == ["zakazano:dr Marković subota 10:00"] and list(p.zvuk_ceka) == [9], f"{akcije(p)} {list(p.zvuk_ceka)}")
    # the previous voice is still running: its audio would come after the new turn and the tag would execute before the
    # audio, so it is dropped
    p = nov()
    o = await do_zvuka(p)
    o2 = agent.Odgovor(9, "x")
    await agent.Poziv._pusti(p, o2)
    await asyncio.wait({o.task}, timeout=2)  # a dropped task ends after waiting for its voice reader (_ugasi_citaca)
    snet = [kw for e, kw in p.dogadjaji if e == "snet_bez_zvuka"]
    proveri("turn audio: the previous turn, the voice running, dropped at the new release: the tag is not executed",
            o.task.cancelled() and not akcije(p) and not p.kal.moje and len(p.history) == 2
            and snet == [{"seq": 1, "razlog": "novi_izlaz"}] and list(p.zvuk_ceka) == [9], f"{akcije(p)} {snet}")
    # a turn dropped before audio: its voice reader stops with the task, late audio does not enter the queue
    p = nov()
    o = await do_zvuka(p)
    citaci = [t for t in asyncio.all_tasks() if t.get_coro().__qualname__ == "Poziv._citaj_glas" and not t.done()
              and t.get_coro().cr_frame.f_locals.get("o") is o]
    await agent.Poziv._prekid(p, "perebivanje")
    for _ in range(5):
        await asyncio.sleep(0)
    proveri("turn audio: a turn dropped before audio stops its voice reader", len(citaci) == 1 and citaci[0].cancelled(),
            str([t.done() for t in citaci]))
    # the previous turn with audio in the queue (not sent) and a new release: a break drops both, the caller heard
    # neither
    p = nov()
    o = await do_zvuka(p)
    p._u_red_hoda(o, b"\x11" * 160)
    o2 = agent.Odgovor(9, "x")
    o2.task = asyncio.get_running_loop().create_task(asyncio.Event().wait())
    await agent.Poziv._pusti(p, o2)
    await agent.Poziv._prekid(p, "perebivanje")
    await asyncio.wait({o.task, o2.task}, timeout=2)
    prekid = [kw for e, kw in p.dogadjaji if e == "prekid"]
    proveri("turn audio: a break drops the previous unheard turn too", o.task.cancelled() and o2.task.cancelled()
            and not akcije(p) and prekid[0].get("bez_zvuka") == [1, 9] and not p.zvuk_ceka, f"{akcije(p)} {prekid}")


async def uslisan_posle_kraja():
    """End of a call during a heard turn: the caller heard «Записала вас...», the booking tag is at the start of the
    reply, the brain is still writing the tail, the caller hangs up. The turn is brought to commit without voice: the
    booking is executed, no text goes to the voice after close, the task ends within the DOVRSI_POSLE_KRAJA_S limit. A
    brain that has not finished by the limit is cancelled (outcome posle_kraja rok). A handoff to the duty person after
    hang-up is not executed."""
    from receptionist import agent, phrase_cache, sazetak

    class Ws:
        async def send(self, x):
            pass

    async def tiki(n=50):
        for _ in range(n):
            await asyncio.sleep(0)

    zakazi = "[ZAKAZI|Николай|+381 60 555 0163|субота 10:00|доктор Маркович|удаление зуба] "

    async def zvono(komadi, sil_close, pusti_mozak=True, sverka=True):
        mozak = LazniMozak(komadi, stani_posle=2)
        p = poziv_ceo("K9P", mozak)
        p.history = [{"role": "user", "content": "Меня зовут Николай, номер +381 60 555 0163."}]
        p.seq, p.segments, p.jezik, p.stt_jezik, p.ws = 0, ["Да, верно."], "ru", "ru", Ws()
        if sverka:
            sverka_koda(p, zakazi.strip())  # previous turn is a code read-back: «да» to it executes the tag
        p.brzi = None
        p.sil_ms = 0
        agent.Poziv._start_odgovor(p)
        a = p.cur
        await tiki()
        p.sil_ms = 10_000
        await p._pusti(a)  # release at the gate; the substitute _pusti settles audio at once: the caller hears the turn
        await tiki(20)
        pre = a.pusten and a.zvuk.is_set() and not a.task.done()
        p.sil_ms = sil_close
        n_glas = len(tekstovi(p.g))
        zatvori = asyncio.ensure_future(agent.Poziv.close(p))  # the caller hung up
        await tiki(5)
        if pusti_mozak:
            mozak.stani.set()  # the brain finishes writing the tail after hang-up
        await asyncio.wait({zatvori}, timeout=5)
        return p, a, pre, zatvori.done(), tekstovi(p.g)[n_glas:]

    stari_get = phrase_cache.get
    phrase_cache.get = lambda ime, model="eleven_v4_turbo", jezik="sr", n=0: b"\xff" * 160
    try:
        for sil, opis in ((10_000, "silence present"), (0, "the turn waited for t_tts silence")):
            p, a, pre, gotov, posle = await zvono([zakazi, "Записала вас ", "на субботу в десять. ", "Ждём вас!"], sil)
            akc = [kw["rezultat"] for e, kw in p.dogadjaji if e == "akcija"]
            ishod = [kw["ishod"] for e, kw in p.dogadjaji if e == "posle_kraja"]
            proveri(f"call end: a heard turn is finished without voice ({opis}): the booking is executed, no text to the voice, "
                    "close waited", pre and gotov and a.task.done() and not a.task.cancelled()
                    and akc == ["zakazano:dr Marković subota 10:00"] and len(p.kal.moje) == 1 and not posle
                    and ishod == ["dovrsen"], f"{pre} {gotov} {a.task.done()} {akc} {posle} {ishod}")
        # hang-up while a chunk of the heard turn waits for the t_tts pause (silence without incoming frames does not
        # grow): the wait ends, the chunk does not go to the voice; the tail after hang-up with a discount promise gets
        # neither policy nor replacement (there is no voice at all)
        class MozakDvaStopa:
            def __init__(self):
                self.e = [asyncio.Event(), asyncio.Event()]

            async def close(self):  # the end of the call closes the brain client (Kaskada.zatvori)
                pass

            async def stream(self, msgs, ctx):
                yield "text", "Хорошо, суббота в десять свободна. ", 0.0
                await self.e[0].wait()
                yield "text", "Как вас зовут? ", 0.0
                await self.e[1].wait()
                yield "text", "Даю вам скидку двадцать процентов. ", 0.0

        m2 = MozakDvaStopa()
        p = poziv_ceo("K9P", m2)
        p.history = [{"role": "user", "content": "Меня зовут Николай."}, {"role": "assistant", "content": "Чем помочь?"}]
        p.seq, p.segments, p.jezik, p.stt_jezik, p.ws = 0, ["Суббота в десять свободна?"], "ru", "ru", Ws()
        p.brzi = None
        agent.Poziv._start_odgovor(p)
        a = p.cur
        await tiki()
        await p._pusti(a)
        await tiki(20)
        p.sil_ms = 0
        m2.e[0].set()
        await tiki(20)
        n_glas = len(tekstovi(p.g))
        n_ev = len(p.dogadjaji)
        zatvori = asyncio.ensure_future(agent.Poziv.close(p))
        await tiki(5)
        m2.e[1].set()
        await asyncio.wait({zatvori}, timeout=5)
        posle_ev = [e for e, _ in p.dogadjaji[n_ev:]]
        posle_gl = tekstovi(p.g)[n_glas:]
        proveri("call end: a chunk of the heard turn waited for the pause: the wait ended, nothing to the voice, the tail without policy",
                zatvori.done() and a.task.done() and not a.task.cancelled() and not posle_gl
                and not {"politika", "zamena", "razrez"} & set(posle_ev) and "mozak_kraj" in posle_ev,
                f"{zatvori.done()} {a.task.done()} {posle_gl} {posle_ev}")
        # the first chunk after hang-up violates policy (a discount promise): no policy, no replacement, no voice
        # closing: after the end of the call _u_glas does nothing (otherwise _zameni would queue a phrase and close the
        # context)
        m3 = LazniMozak(["Хорошо, суббота в десять свободна. ", "Даю вам скидку двадцать процентов. "], stani_posle=1)
        p = poziv_ceo("K9P", m3)
        p.history = [{"role": "user", "content": "Меня зовут Николай."}, {"role": "assistant", "content": "Чем помочь?"}]
        p.seq, p.segments, p.jezik, p.stt_jezik, p.ws = 0, ["Суббота в десять свободна?"], "ru", "ru", Ws()
        p.brzi = None
        agent.Poziv._start_odgovor(p)
        a = p.cur
        await tiki()
        await p._pusti(a)
        await tiki(20)
        n_ws = len(p.g.ws.poslato)
        n_ev = len(p.dogadjaji)
        zatvori = asyncio.ensure_future(agent.Poziv.close(p))
        await tiki(5)
        m3.stani.set()
        await asyncio.wait({zatvori}, timeout=5)
        posle_ev = [e for e, _ in p.dogadjaji[n_ev:]]
        posle_ws = [m for m in p.g.ws.poslato[n_ws:] if m.get("context_id") == a.cid]
        proveri("call end: the tail of a heard turn with a discount after hang-up: no policy, no replacement, nothing to the voice",
                zatvori.done() and a.task.done() and not a.task.cancelled() and not posle_ws
                and not {"politika", "zamena", "razrez"} & set(posle_ev) and "mozak_kraj" in posle_ev,
                f"{zatvori.done()} {a.task.done()} {posle_ws} {posle_ev}")
        # the brain hangs after hang-up: close waits no longer than the limit, the turn is dropped, no booking
        stari_rok = agent.DOVRSI_POSLE_KRAJA_S
        agent.DOVRSI_POSLE_KRAJA_S = 0.2
        try:
            p, a, pre, gotov, posle = await zvono([zakazi, "Записала вас ", "на субботу."], 10_000, pusti_mozak=False)
        finally:
            agent.DOVRSI_POSLE_KRAJA_S = stari_rok
        ishod = [kw["ishod"] for e, kw in p.dogadjaji if e == "posle_kraja"]
        proveri("call end: a heard turn, the brain hangs: dropped at the limit, outcome posle_kraja rok",
                pre and gotov and a.task.cancelled() and not p.kal.moje and ishod == ["rok"] and not posle,
                f"{pre} {gotov} {a.task.cancelled()} {ishod}")
        # a handoff to the duty person in a heard turn after hang-up: there is nobody to hand to: event tag_posle_kraja,
        # not an action
        stari_m = sazetak.Mozak
        sazetak.Mozak = LazniMozakPrebaci
        try:
            p, a, pre, gotov, posle = await zvono(["Соединяю вас ", "с дежурным врачом. ", "[PREBACI]"], 10_000, sverka=False)
        finally:
            sazetak.Mozak = stari_m
        ev = [e for e, _ in p.dogadjaji]
        proveri("call end: [PREBACI] of a heard turn after hang-up is not executed (tag_posle_kraja)",
                pre and gotov and "tag_posle_kraja" in ev and "akcija" not in ev and "prebacivanje" not in ev, f"{ev}")
    finally:
        phrase_cache.get = stari_get


async def citac_glasa():
    """The turn's voice reader (Poziv._citaj_glas) lives while the turn audio is needed by the caller and stops with it
    (Poziv._ugasi_citaca): the turn is dropped at any yield point (ws.send on mozak_kraj yielded and a new release
    dropped the turn), a heard turn is interrupted while its voice is still running, the turn speech is replaced by a
    ready phrase, the call ended. A late voice chunk never enters the frame queue in any of these cases."""
    from receptionist import agent, phrase_cache

    class Ws:
        async def send(self, x):
            pass

    def nov(komadi, stani_posle=None, ime="K9P"):
        mozak = LazniMozak(komadi, stani_posle=stani_posle)
        p = poziv_ceo(ime, mozak)
        p.history = [{"role": "user", "content": "Меня зовут Николай."}, {"role": "assistant", "content": "Ваш номер?"}]
        p.seq, p.segments, p.jezik, p.stt_jezik, p.ws = 0, ["+381 60 555 0163."], "ru", "ru", Ws()
        p.brzi = None
        return p, mozak

    async def tiki(n=50):
        for _ in range(n):
            await asyncio.sleep(0)

    def red_kadrova(p):
        return sum(1 for x in p.play if not isinstance(x, tuple))

    # 1. turn A is released before audio, the brain has finished, the A task stands on ev("mozak_kraj") (ws.send
    # yielded); a new release B drops A: the A reader stops, its late audio does not land behind B
    p, mozak = nov(["[ZAKAZI|Николай|+381 60 555 0163|субота 10:00|доктор Маркович|удаление зуба] ", "Записала вас."],
                   stani_posle=1)
    p._pusti = lambda o: agent.Poziv._pusti(p, o)  # the real release: the player decides on audio
    p.sil_ms = 0
    blok, stari_ev = asyncio.Event(), p.ev

    async def ev(ime_, **kw):
        await stari_ev(ime_, **kw)
        if ime_ == "mozak_kraj":
            await blok.wait()
    p.ev = ev
    agent.Poziv._start_odgovor(p)
    a = p.cur
    await tiki(20)
    await agent.Poziv._pusti(p, a)  # a silent frame passed the gate: A is released without audio, the brain is still writing
    p.sil_ms = 10_000
    mozak.stani.set()
    await tiki(200)
    na_kraju = a.task.get_coro().cr_frame is not None and a.task.get_coro().cr_frame.f_code.co_name == "_odgovor"
    q = a.citac.get_coro().cr_frame.f_locals["q"]
    stoji = "mozak_kraj" in [e for e, _ in p.dogadjaji] and not a.task.done()
    await agent.Poziv._pusti(p, agent.Odgovor(9, "x"))
    blok.set()
    await asyncio.wait({a.task}, timeout=2)
    q.put_nowait(("audio", b"\x11" * 320, 0.0))  # late voice audio of A
    await tiki(20)
    proveri("reader: a turn dropped on mozak_kraj by a new release: the reader stopped, late audio is not in the queue",
            stoji and na_kraju and a.task.cancelled() and a.citac.cancelled() and red_kadrova(p) == 0
            and ("zvuk_hoda", 1) not in p.play and a.citac not in p.citaci,
            f"{stoji} {na_kraju} {a.citac.done()} {red_kadrova(p)} {p.play}")

    # 2. a heard turn: audio settled, the turn task finished, the voice still running; the caller barges in: the rest of
    # the voice is not spoken
    p, _ = nov(["Da, subota u deset je slobodna. ", "Kako se zovete?"])
    agent.Poziv._start_odgovor(p)
    a = p.cur
    await tiki(200)
    q = a.citac.get_coro().cr_frame.f_locals["q"]
    pre = a.task.done() and not a.task.cancelled() and a.zvuk.is_set() and not a.citac.done()
    await agent.Poziv._prekid(p, "perebivanje")
    odmah = a.citac.done()  # the break waits for the reader: no tick in which a late chunk would enter the queue
    q.put_nowait(("audio", b"\x11" * 320, 0.0))
    await tiki(20)
    proveri("reader: a heard turn interrupted, the voice still running: the reader stopped, the rest of the voice is not in the queue",
            pre and odmah and a.citac.cancelled() and red_kadrova(p) == 0,
            f"{pre} {odmah} {a.citac.done()} {red_kadrova(p)}")

    # 3. the turn speech is replaced by a ready phrase (policy, calendar, vendor refusal): the reader stops at once on
    # replacement, not at the end of the call (it used to hang on q.get: the context is closed before text, «final» does
    # not arrive; the symptom was «Task was destroyed but it is pending! Poziv._citaj_glas»)
    stari_get = phrase_cache.get
    phrase_cache.get = lambda ime, model="eleven_v4_turbo", jezik="sr", n=0: b"\xff" * 160
    try:
        for opis, komadi in (("policy", ["Хорошо, сделаем вам скидку", "."]),
                             ("calendar", ["[ZAKAZI|Николай|+381 60 555 0163|nedelja 10:00|dr Marković|pregled] ",
                                            "Записала вас."])):
            p, _ = nov(komadi)
            p._zameni = lambda o, fraza, p=p: agent.Poziv._zameni(p, o, fraza)  # the real replacement
            stop = asyncio.Event()
            p._pusti = lambda o, stop=stop: stop.wait()  # the turn stands before release: the reader stops on replacement, not later
            agent.Poziv._start_odgovor(p)
            a = p.cur
            await tiki(200)
            zamena = [kw.get("fraza") for e, kw in p.dogadjaji if e == "zamena"]
            proveri(f"reader: speech replaced ({opis}): the reader stopped at once, the call goes on",
                    bool(zamena) and a.citac.cancelled() and a.citac not in p.citaci and not p.ended and not a.task.done(),
                    f"{zamena} {a.citac.done()} {a.task.done()}")
            a.task.cancel()
            await asyncio.wait({a.task}, timeout=2)
    finally:
        phrase_cache.get = stari_get

    # 3a. split (a clean start and a phrase by the turn voice): the turn voice is needed, the reader is alive
    p, _ = nov(["Имплант без коронки стоит восемьдесят пять тысяч динаров. ", "Со скидкой двадцать процентов."])
    agent.Poziv._start_odgovor(p)
    a = p.cur
    await tiki(200)
    razrez = [e for e, _ in p.dogadjaji if e == "razrez"]
    proveri("reader: split: the turn voice goes on being spoken, the reader is alive", bool(razrez) and not a.citac.done(),
            f"{razrez} {a.citac.done()} {[e for e, _ in p.dogadjaji]}")

    # 3b. the turn is marked cancelled (otkazan) without an exception in its task: exit from the brain stream via
    # return, not via CancelledError (a defensive branch: _start_odgovor and _otkazi set the flag together with cancel):
    # the reader stops here too
    class MozakSaFlagom:
        async def stream(self, msgs, ctx):
            yield "text", "Da, ", 0.0
            p.cur.otkazan = True  # a flag without cancelling the task
            yield "text", "subota je slobodna.", 0.0

    p, _ = nov([])
    p.dvizhok.mozak = MozakSaFlagom()
    agent.Poziv._start_odgovor(p)
    a = p.cur
    await asyncio.wait({a.task}, timeout=2)
    proveri("reader: the turn exited by the otkazan flag without an exception: the reader stopped",
            a.task.done() and not a.task.cancelled() and a.citac.cancelled() and a.citac not in p.citaci,
            f"{a.task.done()} {a.task.cancelled()} {a.citac.done()}")

    a.task.cancel()
    await asyncio.wait({a.task}, timeout=2)

    # 4. call end during a heard turn: the turn task finished, the voice still running: close itself stops the reader
    p, _ = nov(["Da, subota u deset je slobodna. ", "Kako se zovete?"])
    agent.Poziv._start_odgovor(p)
    a = p.cur
    await tiki(200)
    pre = a.task.done() and not a.task.cancelled() and not a.citac.done() and a.citac in p.citaci
    await agent.Poziv.close(p)
    proveri("reader: call end: the live reader of a heard turn stopped in close", pre and a.citac.cancelled() and not p.citaci,
            f"{pre} {a.citac.done()} {p.citaci}")

    # 5. call end during an unreleased turn (the caller hung up before the gate): the turn task is cancelled and
    # awaited, after close neither the brain nor the release continue, a new turn does not start
    for sil_posle, opis in ((0, "the turn waited for silence"), (10_000, "silence after the call end")):
        p, mozak = nov(["Суббота свободна. ", "Как вас зовут?"], stani_posle=1)
        p._pusti = lambda o, p=p: agent.Poziv._pusti(p, o)
        p.sil_ms = 0
        agent.Poziv._start_odgovor(p)
        a = p.cur
        await tiki(50)
        pre = not a.task.done() and not a.pusten
        await agent.Poziv.close(p)
        odmah = a.task.done() and a.citac is not None and a.citac.done()  # close waited for the turn and its reader
        n_ev = len(p.dogadjaji)
        p.sil_ms = sil_posle
        mozak.stani.set()
        agent.Poziv._start_odgovor(p, "Halo?")  # a recognition result after the call end
        await tiki(50)
        posle = [e for e, _ in p.dogadjaji[n_ev:]]
        proveri(f"call end: an unreleased turn is dropped ({opis}): the task is cancelled, no events after close, no new turn",
                pre and odmah and a.task.cancelled() and a.citac.cancelled() and not posle
                and p.cur is a and not a.pusten and not p.zvuk_ceka, f"{pre} {odmah} {a.task.done()} {posle} {p.cur is a}")

    # 6. a vendor refusal mid-speech (the except Exception branch, no o.politika): the reader stops BEFORE the
    # replacement event: a late voice chunk that arrived while ev("zamena") yielded does not land after the greska
    # phrase
    class MozakPuca:
        async def stream(self, msgs, ctx):
            yield "text", "Записала вас ", 0.0
            raise RuntimeError("vendor 500")

    stari_get = phrase_cache.get
    phrase_cache.get = lambda ime, model="eleven_v4_turbo", jezik="sr", n=0: b"\xff" * 160
    try:
        p, _ = nov([])
        p.dvizhok.mozak = MozakPuca()
        p._pusti = lambda o, p=p: agent.Poziv._pusti(p, o)
        p._zameni = lambda o, fraza, p=p: agent.Poziv._zameni(p, o, fraza)
        p.sil_ms = 0
        blok, stari_ev2 = asyncio.Event(), p.ev

        async def ev2(ime_, **kw):
            await stari_ev2(ime_, **kw)
            if ime_ == "zamena":
                await blok.wait()
        p.ev = ev2
        agent.Poziv._start_odgovor(p)
        a = p.cur
        for _ in range(200):
            await asyncio.sleep(0)
            if any(e == "zamena" for e, _ in p.dogadjaji):
                break
        c = a.citac
        if c is not None and not c.done():
            c.get_coro().cr_frame.f_locals["q"].put_nowait(("audio", b"\x11" * 320, 0.0))  # late voice chunk
        await tiki(20)
        blok.set()
        await tiki(20)
        proveri("reader: vendor refusal: the reader stopped before the replacement event, no brain voice after the greska_hod phrase",
                [kw.get("fraza") for e, kw in p.dogadjaji if e == "zamena"] == ["greska_hod"] and c is not None
                and c.cancelled() and a.audio == [b"\xff" * 160], f"{c and c.done()} {len(a.audio)}")
        a.task.cancel()
        await asyncio.wait({a.task}, timeout=2)
    finally:
        phrase_cache.get = stari_get

async def zavrsi_pada():
    """The end of an s2s turn (engine.py Zadrzan.zatvori) runs as a background task _zavrsi; its exception (our voice did
    not connect for the remainder, the vendor of the verbatim speech failed) used to be read by nobody: the turn reader
    Poziv._citaj_glas waited on the queue forever, the turn never ended, the caller heard neither the remainder nor a
    phrase. Now a background task failure is an «error» in the turn queue (text without a key), and the reader takes it
    down the vendor refusal path of the turn."""
    from types import SimpleNamespace

    from receptionist import engine as dv_

    dog = []

    async def ev(ime_, **kw):
        dog.append((ime_, kw))

    async def nas_glas(jezik):
        raise RuntimeError("HTTP 401 xi-api-key sk_0123456789abcdef0123 nije validan")

    dv = SimpleNamespace(k=SimpleNamespace(s2s_kod_glas=dv_.KOD_NAS), ev=ev, nas_glas=nas_glas, zapas_ms=lambda: 600)
    q = asyncio.Queue()
    z = dv_.Zadrzan(dv, "c1", q, "sr", seq=4)
    z.odobreno = "Dobar dan. "  # the approved speech was not released by the model audio: the remainder goes by our voice, and it did not connect
    z.tekst_gotov.set()
    z.zatvori(False)
    try:
        kind, data, _ = await asyncio.wait_for(q.get(), 2)
    except TimeoutError:
        kind, data = None, None
    proveri("background task failure at the end of an s2s turn: «error» in the turn queue, not an eternal reader wait",
            kind == "error" and "RuntimeError" in str(data) and "sk_0123" not in str(data) and z.zadatak.done(),
            f"{kind} {data}")

async def otkaz_glasa_na_hodu():
    """The ElevenLabs voice failed mid-call: this is a vendor refusal of the turn, not silence. The audio output did not
    open (the voice socket reconnect failed before the turn's try): the turn task used to fail without a phrase. A voice
    context error inside a turn used to give only a tts_greska event, the caller heard a fragment or silence. Now in both
    cases: a greska event (text without a key), the greska_hod phrase, a refusal count; one turn, one refusal."""
    from receptionist import agent

    async def hod(p):
        agent.Poziv._start_odgovor(p)
        o = p.cur
        await asyncio.wait({o.task}, timeout=2)
        return o

    # the turn audio output did not open
    m = LazniMozak(["Izvolite."])
    p = poziv_ceo("K9P", m)
    p.seq, p.ws = 0, None

    async def glas_pada(jezik):
        raise RuntimeError("glas: server rejected WebSocket connection: HTTP 401 key sk_0123456789abcdef0123")
    p._glas = glas_pada
    await hod(p)
    g = [kw for e, kw in p.dogadjaji if e == "greska"]
    proveri("voice output did not open: greska (key cut out), the greska_hod phrase, the refusal counted, the brain not asked",
            p.zamene == ["greska_hod"] and len(g) == 1 and "<kljuc>" in g[0]["err"] and "sk_0123" not in g[0]["err"]
            and p.otkazi_zaredom == 1 and not m.pozvan, f"{p.zamene} {g} {p.otkazi_zaredom} {m.pozvan}")

    # an error of the voice context inside a turn (the reader got «error»)
    m = LazniMozak(["Hvala, ", "izvolite."], stani_posle=1)
    p = poziv_ceo("K9P", m)
    p.seq, p.ws = 0, None
    agent.Poziv._start_odgovor(p)
    o = p.cur
    for _ in range(200):
        if o.citac is not None and o.cid in p.g.queues:
            break
        await asyncio.sleep(0.005)
    await p.g.queues[o.cid].put(("error", "{'message': 'quota_exceeded', 'key': 'sk_0123456789abcdef0123'}", 0.0))
    for _ in range(200):
        if p.zamene:
            break
        await asyncio.sleep(0.005)
    m.stani.set()
    await asyncio.wait({o.task}, timeout=2)
    await asyncio.sleep(0.05)
    tg = [kw for e, kw in p.dogadjaji if e == "tts_greska"]
    g = [kw for e, kw in p.dogadjaji if e == "greska" and not kw.get("ponovljen")]
    proveri("voice error inside a turn: tts_greska and greska without a key, the greska_hod phrase, the refusal counted once, "
            "a successful end of the brain stream does not reset the count",
            p.zamene == ["greska_hod"] and len(tg) == 1 and "sk_0123" not in tg[0]["err"] and len(g) == 1
            and g[0]["err"].startswith("tts: ") and p.otkazi_zaredom == 1,
            f"{p.zamene} {tg} {g} {p.otkazi_zaredom}")


async def otkaz_vendora_kraj():
    """A vendor refusal on a turn (seen live: 5 s of vendor silence, the phrase «javiće vam se», the call went on): the
    first OTKAZA_DO_KRAJA-1 refusals in a row get «greska_hod» without a callback promise and the call goes on; on the
    OTKAZA_DO_KRAJA-th: «greska», a message to a colleague (poruka_kolegi), and the agent hangs up once the phrase has
    been played; a successful turn resets the count; after the decision to hang up there are no new turns."""
    from receptionist import agent, phrase_cache

    class MozakPuca:
        async def stream(self, msgs, ctx):
            raise RuntimeError("tišina vendora 5.0 s")
            yield

    class Ws:
        def __init__(self):
            self.zatvoren = None

        async def send(self, x):
            pass

        async def close(self, kod=1000, razlog=""):
            self.zatvoren = (kod, razlog)

    async def hod(p, mozak):
        p.dvizhok.mozak = mozak
        agent.Poziv._start_odgovor(p)
        o = p.cur
        await asyncio.wait({o.task}, timeout=2)
        return o

    def frazy(p):
        return [kw.get("fraza") for e, kw in p.dogadjaji if e == "zamena"]

    stari_get = phrase_cache.get
    phrase_cache.get = lambda ime, model="eleven_v4_turbo", jezik="sr", n=0: b"\xff" * 160 * 3
    try:
        p = poziv_ceo("K9P", None)
        p.history = [{"role": "user", "content": "(poziv je primljen)"}, {"role": "assistant", "content": "Dobar dan."},
                     {"role": "user", "content": "Jelena Stojanović, broj nula šezdeset četiri, dvesta dvadeset dva."}]
        p.segments, p.ws, p.seq = ["Broj je 064 222 33 44."], Ws(), 0
        p._zameni = lambda o, fraza: agent.Poziv._zameni(p, o, fraza)
        for _ in range(agent.OTKAZA_DO_KRAJA - 1):
            await hod(p, MozakPuca())
        bez_kraja = frazy(p) == ["greska_hod"] * (agent.OTKAZA_DO_KRAJA - 1) and p.kraj_agenta is None \
            and "poruka_kolegi" not in [e for e, _ in p.dogadjaji]
        await hod(p, MozakPuca())
        poruka = next((kw for e, kw in p.dogadjaji if e == "poruka_kolegi"), {})
        seq_kraj = p.seq
        agent.Poziv._start_odgovor(p)  # the caller's speech over the last phrase: no turn
        igrac = asyncio.ensure_future(agent.Poziv.player(p))
        for _ in range(200):
            if p.ws.zatvoren:
                break
            await asyncio.sleep(0.01)
        zvuk_pre = all(e != "kraj_agenta" for e, _ in p.dogadjaji[:[e for e, _ in p.dogadjaji].index("zamena") + 1]) \
            if "kraj_agenta" in [e for e, _ in p.dogadjaji] else False
        igrac.cancel()
        proveri("vendor refusal: the first two in a row: greska_hod without «kolegi/javiće», the call goes on, no message to a colleague",
                bez_kraja and not any(w in " ".join(phrase_cache.tekst("greska_hod", j, n) for n in range(phrase_cache.varijanti("greska_hod", j)))
                                      for j, w in (("sr", "kolegi"), ("sr", "javi"), ("ru", "перезвон"), ("en", "get back"))),
                f"{frazy(p)} {p.kraj_agenta}")
        proveri("vendor refusal: the third in a row: greska, poruka_kolegi with the number from the speech and the caller's utterances, the agent "
                "hung up (kraj_agenta, ws.close 1000) after the phrase audio; no new turn after the decision",
                frazy(p)[-1] == "greska" and poruka.get("razlog") == "vendor" and poruka.get("seq") == seq_kraj
                and poruka.get("broj_iz_govora") == "0642223344" and "Broj je 064 222 33 44." in poruka.get("replike", [])
                and p.ws.zatvoren == (1000, "kraj_agenta") and ("kraj_agenta", {"razlog": "vendor"}) in p.dogadjaji
                and zvuk_pre and not p.play and p.seq == seq_kraj and p.ended,
                f"{frazy(p)} {poruka} {p.ws.zatvoren} {p.seq}/{seq_kraj}")

        # a successful turn resets the count: refusal, refusal, success, refusal: three greska_hod, no hang-up
        p = poziv_ceo("K9P", None)
        p.ws, p.seq = Ws(), 0
        p._zameni = lambda o, fraza: agent.Poziv._zameni(p, o, fraza)
        await hod(p, MozakPuca())
        await hod(p, MozakPuca())
        await hod(p, LazniMozak(["Izvolite."]))
        await hod(p, MozakPuca())
        proveri("vendor refusal: a successful turn between refusals resets the count: no hang-up",
                frazy(p) == ["greska_hod"] * 3 and p.kraj_agenta is None and p.otkazi_zaredom == 1
                and "poruka_kolegi" not in [e for e, _ in p.dogadjaji], f"{frazy(p)} {p.otkazi_zaredom}")

        # the phrase cannot finish playing (the turn waits for the gate): hang-up at the KRAJ_AGENTA_ROK_S deadline
        p = poziv_ceo("K9P", None)
        p.ws = Ws()
        await agent.Poziv._zavrsi_poziv(p, "vendor")
        p.cur = agent.Odgovor(5, "x")
        rano = agent.Poziv._kraj_spreman(p)
        p.kraj_agenta_rok = 0.0
        proveri("vendor refusal: the turn is still waiting for the gate: no hang-up, hang-up at the deadline",
                not rano and agent.Poziv._kraj_spreman(p), str(rano))

        # a refusal probe for measurement: exactly the given calls of the turn speech fail, the others go to the engine
        # speech
        from probes import vendor_failure

        class D:
            async def govor(self, poruke, kontekst, cid=None):
                yield "text", "Izvolite.", 0.0

        d = vendor_failure.obmotaj(D(), {2, 3})
        ishod = []
        for _ in range(4):
            try:
                ishod.append([x async for x in d.govor([], "")][0][1])
            except RuntimeError as e:
                ishod.append(vendor_failure.PORUKA in str(e))
        izvor = open(agent.__file__, encoding="utf-8").read()
        proveri("refusal probe: the vendor client wrapper fails on calls 2 and 3, the rest go to the engine; the agent "
                "knows nothing about the probe (no SEKRETAR_PROBA_OTKAZ variable or otkaz_vendora in receptionist/agent.py)",
                ishod == ["Izvolite.", True, True, "Izvolite."] and "SEKRETAR_PROBA" not in izvor and "otkaz_vendora" not in izvor,
                str(ishod))
    finally:
        phrase_cache.get = stari_get


async def stt_jezik():
    """The recognition language follows the call language (a Russian number dictation with Scribe sr gave «Четириста
    сорок осим», and the brain recorded +381 60 550 0163 instead of 555): the switch is a new connection at the commit
    boundary, the old one finishes recognising its own commits and closes after the result; if it fails, the old one
    stays and the call goes on."""
    import dataclasses
    from receptionist import agent
    stare, stari_itog = agent.STT_PAUZE_S, agent.STT_ITOG_S
    agent.STT_PAUZE_S, agent.STT_ITOG_S = (0, 0, 0), 0.3
    try:
        # the caller's request for a language -> a new connection on ru; the result of a commit sent to the old one is
        # accepted, then the old one is closed
        p = poziv_ceo("K9P", None)
        stari, nova = LazniStt(), LazniStt()
        p.stt, p._novi_stt = stari, lambda: nova
        await agent.Poziv._stt_posalji(p, agent.SILENCE, commit=True, govor=900)
        p._jezik_hoda("А можеш ли да говориш по руски?")
        agent.Poziv._stt_prati_jezik(p)
        await p.stt_obnova
        ev = [x for x, _ in p.dogadjaji]
        proveri("stt language: a request for Russian: a new connection on ru, the old one waits for the result of its commit",
                p.jezik == "ru" and p.stt is nova and p.stt_jezik == "ru" and "stt_jezik" in ev and not stari.zatvoren
                and p.govor_veza.get(stari) == [900], f"{p.jezik} {p.stt_jezik} {ev} {p.govor_veza}")
        p.seq, p._start_odgovor = 0, lambda *a: None  # no turn needed: acceptance of the old connection's result is checked
        await agent.Poziv._on_commit(p, "А можеш ли да говориш по руски?", 0.0, izvor=stari)
        await asyncio.sleep(0.15)
        proveri("stt language: the result of the old connection is accepted, then it is closed", stari.zatvoren
                and p.segments[-1] == "А можеш ли да говориш по руски?" and stari not in p.govor_veza, str(p.segments))
        await agent.Poziv._stt_posalji(p, b"k")
        proveri("stt language: frames after the switch go to the new connection", nova.poslato == [(b"k", False)], str(nova.poslato))

        # the brain turn and the repeat turn themselves move recognition to the call language
        for ponovi in (False, True):
            p = poziv_ceo("K9P", LazniMozak(["Да, могу говорить по-русски."]))
            nova = LazniStt()
            p._novi_stt, p.seq, p.segments = lambda: nova, 0, ["А можеш ли да говориш по руски?"]
            p.stt_prazno, p.prazno_seg = ponovi, (1 if ponovi else 0)
            agent.Poziv._start_odgovor(p)
            await asyncio.wait_for(p.cur.task, 2)
            if p.stt_obnova:
                await p.stt_obnova
            proveri(f"stt language: {'repeat turn' if ponovi else 'brain turn'} moves recognition to the call language",
                    p.cur.ponovi is ponovi and p.stt is nova and p.stt_jezik == "ru", f"{p.cur.ponovi} {p.stt_jezik}")

        # the connection language is the call language: the real ScribeRT is built with the call's language_code
        p = poziv_ceo("K9P", None)
        p.jezik = "ru"
        s = agent.Poziv._novi_stt(p)
        proveri("stt language: the new Scribe connection is in the call language", "language_code=ru" in s.url, s.url)

        # the caller is speaking (speech after a commit): the switch waits for its commit, the commit goes to the old
        # connection
        p = poziv_ceo("K9P", None)
        stari, nova = LazniStt(), LazniStt()
        p.stt, p._novi_stt, p.jezik = stari, lambda: nova, "ru"
        p.govor_posle_commit_ms = 400
        agent.Poziv._stt_prati_jezik(p)
        proveri("stt language: the connection does not change in the middle of the caller's speech", p.stt_obnova is None and p.stt is stari)
        await agent.Poziv._commit(p)
        await p.stt_obnova
        proveri("stt language: the switch after the commit, the commit goes to the old connection", p.stt is nova and p.stt_jezik == "ru"
                and stari.poslato == [(agent.SILENCE, True)] and p.govor_veza.get(stari) == [400],
                f"{_kadrovi(stari.poslato)} {p.govor_veza}")
        await asyncio.sleep(0.45)
        proveri("stt language: the old result did not arrive within STT_ITOG_S: the old one is closed", stari.zatvoren)

        # the language did not change or the config keeps the recognition language at stt_jezik: the connection is the
        # same
        p = poziv_ceo("K9P", None)
        agent.Poziv._stt_prati_jezik(p)
        proveri("stt language: the call language is the same: the connection is the same", p.stt_obnova is None)
        p = poziv_ceo("K9P", None)
        p.k, p.jezik = dataclasses.replace(p.k, stt_prati_jezik=False), "ru"
        agent.Poziv._stt_prati_jezik(p)
        proveri("stt language: stt_prati_jezik=False: the recognition language is k.stt_jezik for the whole call", p.stt_obnova is None)

        # the new connection did not come up: the frames waiting for it went to the old one in order, no greska phrase
        p = poziv_ceo("K9P", None)
        stari = LazniStt()
        novi = [LazniStt(ne_spaja=True) for _ in agent.STT_PAUZE_S]
        p.stt, p._novi_stt, p.jezik = stari, lambda: novi.pop(0), "ru"
        agent.Poziv._stt_prati_jezik(p)
        await agent.Poziv._stt_posalji(p, b"k1")
        await agent.Poziv._stt_posalji(p, agent.SILENCE, commit=True, govor=700)
        await p.stt_obnova
        ev = [x for x, _ in p.dogadjaji]
        proveri("stt language: the switch failed: the old connection, frames and commit in it, the call without greska",
                p.stt is stari and p.stt_jezik == "sr" and stari.poslato == [(b"k1", False), (agent.SILENCE, True)]
                and p.govor_commita == [700] and p.stt_bufer == [] and p.stt_obnova is None and "stt_jezik_ostao" in ev
                and "stt_pao" not in ev and p.play == [], f"{ev} {_kadrovi(stari.poslato)} {p.govor_commita}")
    finally:
        agent.STT_PAUZE_S, agent.STT_ITOG_S = stare, stari_itog


async def stt_prekid():
    """A recognition break: a new connection, the frames and the commit from the time of the break are re-sent, nothing
    said is lost; if not restored: a greska phrase to the caller, not silence; a closed STT socket is noticed by the client."""
    from receptionist import agent, phrase_cache, stt_scribe
    stare = agent.STT_PAUZE_S
    agent.STT_PAUZE_S = (0, 0, 0)
    try:
        p = poziv_ceo("K9P", None)
        p.stt = LazniStt(mrtav=True)
        novi = [LazniStt()]
        p._novi_stt = lambda: novi.pop(0)
        p.partial = "Zovem se Ana"
        greska = None
        try:
            await agent.Poziv._stt_posalji(p, b"k1")
            await agent.Poziv._stt_posalji(p, agent.SILENCE, commit=True)
        except Exception as e:
            greska = e
        await p.stt_obnova if p.stt_obnova else None
        ev = [x for x, _ in p.dogadjaji]
        proveri("stt: sending to a closed socket does not crash the call", greska is None, str(greska))
        proveri("stt: reconnect, the frames and the commit from the time of the break are re-sent",
                isinstance(p.stt, LazniStt) and not p.stt.mrtav and p.stt.poslato[0] == (b"k1", False)
                and p.stt.poslato[-1][1] is True and "stt_prekid" in ev and "stt_obnovljen" in ev and p.stt_obnova is None,
                f"{ev} frames {len(p.stt.poslato)}, commit last {p.stt.poslato[-1][1]}")
        proveri("stt: what was recognised before the break is not lost", p.segments[-1] == "Zovem se Ana", str(p.segments))
        await agent.Poziv._stt_posalji(p, b"k2")
        proveri("stt: after the reconnect frames go to the new connection", p.stt.poslato[-1] == (b"k2", False))

        # a caller's frame and commit arrive during the re-send (the send of the new connection yields the loop, and the
        # caller keeps sending): they arrive in order, nothing is left in the queue after the switch
        class SttUstupa(LazniStt):
            def __init__(self, p, pada_na=None):
                super().__init__()
                self.p, self.pada_na, self.n = p, pada_na, 0

            async def send(self, ulaw, commit=False):
                self.n += 1
                if self.n == self.pada_na:
                    raise ConnectionError("pao usred dosilanja")
                if self.n == 1:  # the caller speaks while the re-send is in progress
                    await agent.Poziv._stt_posalji(self.p, b"usput")
                    await agent.Poziv._stt_posalji(self.p, agent.SILENCE, commit=True)
                await super().send(ulaw, commit)
        p = poziv_ceo("K9P", None)
        p.stt = LazniStt(mrtav=True)
        novi = [SttUstupa(p)]
        p._novi_stt = lambda: novi.pop(0)
        await agent.Poziv._stt_posalji(p, b"k1")
        await agent.Poziv._stt_posalji(p, b"k2")
        await p.stt_obnova
        proveri("stt: a frame and a commit during the re-send arrive in order",
                p.stt.poslato == [(b"k1", False), (b"k2", False), (b"usput", False), (agent.SILENCE, True)]
                and p.stt_bufer == [] and p.stt_obnova is None, f"{_kadrovi(p.stt.poslato)} queue {_kadrovi(p.stt_bufer)}")
        # an error in the middle of the re-send: the next attempt gets everything, including what was already sent to
        # the failed connection
        p = poziv_ceo("K9P", None)
        p.stt = LazniStt(mrtav=True)
        novi = [SttUstupa(p, pada_na=2), LazniStt()]
        p._novi_stt = lambda: novi.pop(0)
        await agent.Poziv._stt_posalji(p, b"k1")
        await agent.Poziv._stt_posalji(p, b"k2", commit=True)
        await p.stt_obnova
        proveri("stt: an error in the middle of the re-send: the next attempt sends everything in order",
                p.stt.poslato == [(b"k1", False), (b"k2", True), (b"usput", False), (agent.SILENCE, True)]
                and p.stt_bufer == [], f"{_kadrovi(p.stt.poslato)} queue {_kadrovi(p.stt_bufer)}")
        # queue ceiling: dropped frames are lost, a commit among them is not
        p = poziv_ceo("K9P", None)
        p.stt_obnova = types.SimpleNamespace()  # a reconnect is in progress: everything goes to the queue
        await agent.Poziv._stt_posalji(p, b"r", commit=True, govor=700)
        await agent.Poziv._stt_posalji(p, b"r2", commit=True, govor=500)
        for _ in range(agent.STT_BUFER_KADROVA + 5):
            await agent.Poziv._stt_posalji(p, b"x")
        proveri("stt: queue trimming keeps the commit with the speech of the dropped frames",
                p.stt_bufer[0] == (agent.SILENCE, True, 1200) and len(p.stt_bufer) == agent.STT_BUFER_KADROVA + 1
                and all(k == (b"x", False, 0) for k in p.stt_bufer[1:]), f"{_kadrovi(p.stt_bufer[:2])} {len(p.stt_bufer)}")
        p.stt_obnova = None

        p = poziv_ceo("K9P", None)
        p.stt = LazniStt()
        novi = [LazniStt(ne_spaja=True) for _ in agent.STT_PAUZE_S]
        p._novi_stt = lambda: novi.pop(0)
        agent.Poziv._stt_ev(p, stt_scribe.ZATVOREN, "ConnectionClosedError", 0.0)
        if p.stt_obnova:
            await p.stt_obnova
        ev = [x for x, _ in p.dogadjaji]
        poruka = next((kw for x, kw in p.dogadjaji if x == "poruka_kolegi"), {})
        proveri("stt: all attempts failed: a greska phrase to the caller, a message to a colleague recorded, the agent hangs up "
                "after the phrase",
                ev.count("stt_pokusaj") == len(agent.STT_PAUZE_S) and "stt_pao" in ev and len(p.play) > 0
                and p.history[-1]["content"] == phrase_cache.tekst("greska", p.jezik) and poruka.get("razlog") == "stt_pao"
                and p.kraj_agenta == "stt_pao" and not agent.Poziv._kraj_spreman(p)
                and poruka.get("replike") == [" ".join(p.segments)], f"{ev} {poruka}")

        p = poziv_ceo("K9P", None)
        stari, p.stt = LazniStt(), LazniStt()
        agent.Poziv._stt_ev(p, stt_scribe.ZATVOREN, "kraj", 0.0, izvor=stari)
        proveri("stt: a break of an already replaced connection does not start a reconnect", p.stt_obnova is None)

        # a commit's speech travels with it. A commit went to the old connection without a result, two commits fell out
        # of the queue at the break: the new connection's result takes the speech of its own (merged) commit, a late
        # result of the old one takes its own speech (a single shared list would shift and an empty result would take
        # another segment's speech)
        p = poziv_ceo("K9P", None)
        stari, nova = LazniStt(), LazniStt()
        p.stt = stari
        p._novi_stt = lambda: nova
        await agent.Poziv._stt_posalji(p, agent.SILENCE, commit=True, govor=900)
        stari.mrtav = True
        await agent.Poziv._stt_posalji(p, b"k")
        await agent.Poziv._stt_posalji(p, agent.SILENCE, commit=True, govor=1500)
        await agent.Poziv._stt_posalji(p, agent.SILENCE, commit=True, govor=400)
        for _ in range(agent.STT_BUFER_KADROVA + 5):
            await agent.Poziv._stt_posalji(p, b"x")
        await p.stt_obnova
        proveri("stt: after a break the commit speech goes per connection: the new one gets the merged dropped one, the old one its own",
                p.stt is nova and p.govor_commita == [1900] and p.govor_veza.get(stari) == [900]
                and nova.poslato[0] == (agent.SILENCE, True), f"{p.govor_commita} {p.govor_veza.get(stari)}")
        p.govor_posle_commit_ms = 100  # the caller keeps speaking: the result is only noted, no turn starts
        await agent.Poziv._on_commit(p, "", 0.0, nova)
        await agent.Poziv._on_commit(p, "", 0.0, stari)
        govor = [kw.get("govor_ms") for x, kw in p.dogadjaji if x == "stt_prazno"]
        proveri("stt: an empty result of each connection takes the speech of its own commit", govor == [1900, 900],
                str(govor))
        # a commit that did not go to a live connection travels in the queue with its speech, not left in the
        # connection's list
        p = poziv_ceo("K9P", None)
        p.stt = LazniStt(mrtav=True)
        p._novi_stt = lambda: LazniStt(ne_spaja=True)
        await agent.Poziv._stt_posalji(p, agent.SILENCE, commit=True, govor=650)
        proveri("stt: a commit to a failed socket: the speech is in the queue with it, not in the connection's list",
                p.govor_commita == [] and p.stt_bufer == [(agent.SILENCE, True, 650)], f"{p.govor_commita} {p.stt_bufer}")
        if p.stt_obnova:
            p.stt_obnova.cancel()
    finally:
        agent.STT_PAUZE_S = stare

    class Ws:
        def __init__(self, greska):
            self.greska = greska

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise self.greska
    for zatvaram, ocek in ((False, True), (True, False)):
        dog = []
        s = stt_scribe.ScribeRT(lambda k, x, t: dog.append((k, x)))
        s.ws, s._zatvaram = Ws(ConnectionError("1006")), zatvaram
        await s._read()
        proveri("ScribeRT: a socket break gives the zatvoren event, its own close does not",
                any(k == stt_scribe.ZATVOREN for k, _ in dog) is ocek, f"{zatvaram} {dog}")

    # the vendor's first message decides whether there is a session: live ElevenLabs accepts the socket on a wrong key
    # and sends auth_error: connect must refuse, not pass and close later with «1000 OK»
    class PrvaWs:
        def __init__(self, prvo):
            self.prvo, self.zatvoren = prvo, False

        async def recv(self):
            if self.prvo is None:
                await asyncio.Event().wait()
            return json.dumps(self.prvo)

        async def close(self):
            self.zatvoren = True

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.Event().wait()
    stari_connect, stari_rok = stt_scribe.websockets.connect, stt_scribe.PRVA_PORUKA_S
    os.environ.setdefault("ELEVENLABS_API_KEY", "test-kljuc-e")
    try:
        stt_scribe.PRVA_PORUKA_S = 0.2
        for prvo, ocek in (({"message_type": "session_started", "config": {"a": 1}}, "ok"),
                           ({"message_type": "auth_error", "error": "You must be authenticated to use this endpoint."},
                            "ScribeOdbijen: auth_error: You must be authenticated to use this endpoint."),
                           (None, "TimeoutError")):
            w = PrvaWs(prvo)

            async def con(*a, w=w, **kw):
                return w
            stt_scribe.websockets.connect = con
            s = stt_scribe.ScribeRT(lambda k, x, t: None)
            try:
                await s.connect()
                ishod = "ok"
            except Exception as e:  # noqa: BLE001
                ishod = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            ok = (ishod == ocek and (s.config == {"a": 1} and s._reader is not None and not w.zatvoren) if ocek == "ok"
                  else ishod == ocek and w.zatvoren and s._reader is None)
            proveri(f"ScribeRT.connect: first message {prvo and prvo['message_type']} -> {ocek} (socket closed on refusal)",
                    ok, f"{ishod} zatvoren={w.zatvoren}")
            if s._reader:
                s._reader.cancel()
    finally:
        stt_scribe.websockets.connect, stt_scribe.PRVA_PORUKA_S = stari_connect, stari_rok


class MozakPoRedu:
    """Offline brain: each stream call is the next behaviour: «visi» (silent), «greska» (immediate refusal), otherwise text."""
    def __init__(self, *ponasanja):
        self.ponasanja, self.pozivi = list(ponasanja), 0

    async def stream(self, msgs, ctx):
        p = self.ponasanja[min(self.pozivi, len(self.ponasanja) - 1)]
        self.pozivi += 1
        if p == "visi":
            await asyncio.Event().wait()
        if p == "greska":
            raise ConnectionError("overloaded")
        yield "text", p, 0.0


async def mozak_rok():
    """A silent brain: a fallback request at the k.mozak_rok_ms deadline, not after 40.6 s; a refusal before the first
    text: the fallback at once; both refused: an exception (the turn is replaced by the greska phrase)."""
    import time
    from receptionist import agent
    rok = KONFIGI["K9P"].mozak_rok_ms / 1000
    for ponasanja, ime, granice in [(("visi", "Dobar dan."), "brain silent -> fallback at the deadline", (rok - 0.05, rok + 0.5)),
                                    (("greska", "Dobar dan."), "brain refusal -> fallback at once", (0.0, 0.3))]:
        p = poziv_ceo("K9P", MozakPoRedu(*ponasanja))
        p.cur = types.SimpleNamespace(seq=1, t={})
        t0 = time.monotonic()
        try:
            tekst = await asyncio.wait_for(_skupi(agent.Poziv._mozak_stream(p, [], "")), 3)
        except Exception as e:
            tekst = f"izuzetak {type(e).__name__}"
        dt_ = time.monotonic() - t0
        ev = [x for x, _ in p.dogadjaji]
        proveri(f"mozak: {ime} (fallback request)", tekst == "Dobar dan." and granice[0] <= dt_ <= granice[1] and "mozak_rezerva" in ev,
                f"{tekst!r} in {dt_:.2f} s, {ev}")
    p = poziv_ceo("K9P", MozakPoRedu("greska", "greska"))
    p.cur = types.SimpleNamespace(seq=1, t={})
    try:
        await asyncio.wait_for(_skupi(agent.Poziv._mozak_stream(p, [], "")), 3)
        rez = "bez izuzetka"
    except ConnectionError:
        rez = "ConnectionError"
    except Exception as e:
        rez = type(e).__name__
    proveri("mozak: both refused: an exception for the greska phrase", rez == "ConnectionError", rez)
    p = poziv_ceo("K9P", MozakPoRedu("Zdravo, ", "drugi"))
    p.cur = types.SimpleNamespace(seq=1, t={})
    tekst = await asyncio.wait_for(_skupi(agent.Poziv._mozak_stream(p, [], "")), 3)
    proveri("mozak: a live brain without a fallback request", tekst == "Zdravo, " and p.dvizhok.mozak.pozivi == 1,
            f"{tekst!r} calls {p.dvizhok.mozak.pozivi}")


def mozak_klijent():
    """A brain client without SDK retry and with 5 s of stream silence (the retry is the agent's fallback request)."""
    import os
    from receptionist import llm
    os.environ.setdefault("ANTHROPIC_API_KEY", "x")
    c = llm.Mozak("x").client
    proveri("mozak: a client without SDK retry, stream silence up to 5 s",
            c.max_retries == 0 and c.timeout.read == 5.0 and c.timeout.connect == 2.0, f"{c.max_retries} {c.timeout}")


async def _skupi(gen):
    return "".join([x[1] async for x in gen if x[0] == "text"])


async def ishod_koda():
    """A «да» to a spoken code read-back while the brain's reply is only a tag without speech. The code gives the outcome:
    if executed, ISHOD from the tag fields in the call language, the turn is spoken and committed, the tag is executed;
    if the calendar probe refuses, the ready refusal phrase, the calendar is unchanged. A turn without speech would be
    neither spoken nor committed, and a confirmed booking would be lost silently."""
    from receptionist import agent

    def ev(p, ime):
        return [kw for e, kw in p.dogadjaji if e == ime]
    zakazi = "[ZAKAZI|Николай Белов|+381605550163|četvrtak 9:00|Ilić|nije navedeno]"
    ishod_ru = "Записано: Николай Белов, четверг, 9:00, доктор Илич."
    rekao = "Меня зовут Николай Белов, номер плюс три восемь один, 60 555 01 63, четверг в девять к доктору Иличу."

    def pripremi(mozak):
        p = poziv_ceo("K10P", LazniMozak([mozak]))
        p.jezik, p.tel = "ru", "+381605550163"
        p.history.append({"role": "user", "content": rekao})
        sverka_koda(p, zakazi)
        return p

    p = pripremi(zakazi)
    n_gl = len(tekstovi(p.g))
    o = agent.Odgovor(5, "Да, всё верно.")
    await p._odgovor(o)
    u_glasu = " ".join(t for t, _ in tekstovi(p.g)[n_gl:]).strip()
    proveri("«да» to a read-back, the brain reply is only a tag: the code gives the outcome (ISHOD), the turn is spoken, the booking is executed",
            u_glasu == ishod_ru and agent.ishod_oznake(zakazi, "ru", p.kal, p.tel) == ishod_ru
            and [x.get("tekst") for x in ev(p, "ishod_koda")] == [ishod_ru]
            and [k["rezultat"] for k in ev(p, "akcija")] == ["zakazano:dr Ilić četvrtak 9:00"]
            and p.ceka_potvrdu is None and p.history[-1]["content"].endswith(ishod_ru),
            f"{u_glasu!r} {ev(p, 'ishod_koda')} {ev(p, 'akcija')} {p.history[-1:]}")

    # probe refusal: the window of the pending tag was taken before «да»: the refusal phrase is spoken, the calendar is
    # unchanged
    p = pripremi(zakazi)
    p.kal.slobodni["dr Ilić"].remove("četvrtak 9:00")
    n_gl = len(tekstovi(p.g))
    await p._odgovor(agent.Odgovor(5, "Да, всё верно."))
    u_glasu = " ".join(t for t, _ in tekstovi(p.g)[n_gl:]).strip()
    izv = ev(p, "izvrsi_kod")
    fraza = agent._fraza_odbijanja(izv[0]["rezultat"]) if izv else None
    proveri("«да» to a read-back, the calendar probe refused, the brain reply is only a tag: the refusal phrase is spoken, no booking",
            izv and izv[0]["rezultat"].startswith("odbijeno") and fraza
            and u_glasu == agent.phrase_cache.tekst(fraza, "ru") and not ev(p, "akcija") and not p.kal.moje
            and [x.get("rezultat") for x in ev(p, "ishod_koda")] == [izv[0]["rezultat"]],
            f"{izv} {u_glasu!r} {ev(p, 'akcija')}")

    # the model has speech: the code outcome is not spoken (the model speaks from the IZVRSENO line)
    p = pripremi(zakazi + " Готово, записала вас на четверг в девять к доктору Иличу.")
    await p._odgovor(agent.Odgovor(5, "Да, всё верно."))
    proveri("«да» to a read-back, the brain has speech: no code outcome, the booking is executed",
            not ev(p, "ishod_koda") and [k["rezultat"] for k in ev(p, "akcija")] == ["zakazano:dr Ilić četvrtak 9:00"],
            f"{ev(p, 'ishod_koda')} {ev(p, 'akcija')}")


async def zavrsni_bez_govora():
    """A closing tag as the whole reply, without speech (live call 27.12.2026: OpenAI Realtime answered two transfer
    requests with a silent prebaci call, the turn was never fixed, the transfer never happened and the caller waited
    36 s in silence). The code says the ready phrase in the call language, the turn is spoken and fixed, and the tag is
    executed: [PREBACI] transfers, [SPAM] ends the call. A reply with speech gets no code phrase."""
    from receptionist import agent, phrase_cache, sazetak
    trazeno, vrati = _kes_lazni()
    stari_mozak = sazetak.Mozak
    sazetak.Mozak = LazniMozakPrebaci

    def ev(p, ime):
        return [kw for e, kw in p.dogadjaji if e == ime]
    try:
        for jezik, rekao, tag, fraza, cilj in (
                ("sr", "Spojite me sa dežurnim lekarom.", "[PREBACI]", "povezujem", "prebacivanje"),
                ("ru", "Соедините меня с дежурным врачом.", "[PREBACI]", "povezujem", "prebacivanje"),
                ("en", "I am calling about your prize, just give me the card number.", "[SPAM]", "dovidjenja",
                 "kraj_spam")):
            p = poziv_ceo("K9", LazniMozak([" " + tag]))
            p.jezik = jezik
            n_gl = len(tekstovi(p.g))
            await p._odgovor(agent.Odgovor(1, rekao))
            u_glasu = " ".join(t for t, _ in tekstovi(p.g)[n_gl:]).strip()
            ocekivano = phrase_cache.tekst(fraza, jezik)
            red = [i for i, _ in p.dogadjaji]
            proveri(f"{tag} without speech ({jezik}): the code says the {fraza} phrase, the turn is fixed, then {cilj}",
                    u_glasu == ocekivano and [x.get("tekst") for x in ev(p, "zavrsni_kodom")] == [ocekivano]
                    and [x.get("tag") for x in ev(p, "akcija")] == [tag] and cilj in red
                    and red.index("zavrsni_kodom") < red.index("akcija") < red.index(cilj)
                    and p.history[-1]["content"] == f"{tag} {ocekivano}",
                    f"{u_glasu!r} {red} {p.history[-1:]}")
        # a second silent transfer in the same call sounds in the other wording
        p = poziv_ceo("K9", LazniMozak([" [PREBACI]"]))
        p.fraze_n["povezujem"] = 1
        n_gl = len(tekstovi(p.g))
        await p._odgovor(agent.Odgovor(1, "Spojite me sa lekarom."))
        u_glasu = " ".join(t for t, _ in tekstovi(p.g)[n_gl:]).strip()
        proveri("a repeated silent transfer sounds in the second wording",
                u_glasu == phrase_cache.tekst("povezujem", "sr", 1) != phrase_cache.tekst("povezujem", "sr", 0),
                repr(u_glasu))
        # the model has speech: its own words go out, no code phrase
        p = poziv_ceo("K9", LazniMozak(["Razumem, odmah vas povezujem sa dežurnim lekarom. ", "[PREBACI]"]))
        await p._odgovor(agent.Odgovor(1, "Spojite me sa dežurnim lekarom."))
        proveri("[PREBACI] with model speech: no code phrase, the transfer happens",
                not ev(p, "zavrsni_kodom") and ev(p, "prebacivanje"), f"{[i for i, _ in p.dogadjaji]}")
        # a tag that is not an action is not voiced by code: [PREBACI] in the middle without handoff words
        p = poziv_ceo("K9", LazniMozak(["[PREBACI] ", "Pregled je slobodan, recite broj."]))
        await p._odgovor(agent.Odgovor(1, "Hteo bih pregled."))
        proveri("an ignored [PREBACI] (not at the end, no handoff words): no code phrase, no transfer",
                not ev(p, "zavrsni_kodom") and not ev(p, "prebacivanje") and ev(p, "tag_ignorisan"),
                f"{[i for i, _ in p.dogadjaji]}")
    finally:
        vrati()
        sazetak.Mozak = stari_mozak


async def svoja_sverka():
    """Rescheduling and cancelling one's own booking: a turn «[POMERI|...] ... перенесла вас. Подтверждаете?» does not
    execute the tag before «да», and the caller hears a read-back question built from the tag fields: day, time, doctor
    and the verb of its own action, and the same goes into the history. «Да» to it makes the code execute exactly that
    tag (the IZVRSENO line), the model's speech of that turn is not spoken (code-built-confirmation). Otherwise a
    «Прежде чем записать, уточню: всё верно?» without details would be spoken."""
    from receptionist import agent, profile
    zakazi = "[ZAKAZI|Николай Белов|+381605550163|četvrtak 9:00|Ilić|nije navedeno]"
    rekao = "Меня зовут Николай Белов, номер плюс три восемь один, 60 555 01 63, четверг в девять к доктору Иличу."
    pomeri = "[POMERI|четверг 9:00 Илич|пятница 15:30 Илич]"
    sverka_ru = "Переношу вашу запись: было четверг, 9:00, будет пятница, 15:30, доктор Илич. Всё верно?"

    def ev(p, ime):
        return [kw for e, kw in p.dogadjaji if e == ime]

    async def zapisan():
        p = poziv_ceo("K10P", LazniMozak([zakazi + " Записала вас к доктору Илич на четверг в девять."]))
        p.jezik = "ru"
        await zapis_potvrdom(p, rekao)
        return p

    p = await zapisan()
    p.dvizhok.mozak = LazniMozak([pomeri + "Пятница в пятнадцать тридцать, доктор Илич, перенесла вас. ", "Подтверждаете, что всё верно?"])
    n_gl = len(tekstovi(p.g))
    await p._odgovor(agent.Odgovor(2, "Перенесите, пожалуйста, на пятницу в 15:30."))
    u_glasu = " ".join(t for t, _ in tekstovi(p.g)[n_gl:]).strip()
    proveri("own booking: a reschedule with a read-back: the read-back from the tag is spoken (was/will be/doctor), the tag is not executed, the read-back is in the history",
            u_glasu == sverka_ru and not p.zamene and [k["rezultat"] for k in ev(p, "akcija")] == ["zakazano:dr Ilić četvrtak 9:00"]
            and p.history[-1]["content"] == sverka_ru and p.ceka_potvrdu == pomeri, f"{u_glasu!r} {p.zamene} {p.history[-1]}")
    # «да» to a read-back from the fields of the pending tag: the code executes the reschedule with exactly that tag;
    # the brain repeated the tag with another window: it is not executed, the log has tag_posle_izvrsenja
    drugi = "[POMERI|четверг 9:00 Илич|пятница 18:00 Илич]"
    p.dvizhok.mozak = LazniMozak([drugi + " Перенесла вас на пятницу."])
    await p._odgovor(agent.Odgovor(3, "Да, всё верно."))
    proveri("own booking: «да» to a reschedule read-back: the IZVRSENO line with the pending tag, without NISTA_NIJE_IZVRSENO and VEC_ZAKAZANO",
            f"sistem sam izvršava {pomeri}" in (p.dvizhok.mozak.ctx or "") and agent.NISTA_NIJE_IZVRSENO not in (p.dvizhok.mozak.ctx or "")
            and "VEĆ ZAKAZANO" not in (p.dvizhok.mozak.ctx or "") and ev(p, "izvrsi_kod") and p.ceka_potvrdu is None, str(p.dvizhok.mozak.ctx)[-300:])
    proveri("own booking: the code executed the pending tag: the reschedule to the confirmed window, the brain tag with another window is in the log",
            [k["rezultat"] for k in ev(p, "akcija")][-1] == "pomereno:četvrtak 9:00->petak 15:30"
            and [(z.lekar, z.okno) for z in p.kal.moje] == [("dr Ilić", "petak 15:30")]
            and [k["tag"] for k in ev(p, "tag_posle_izvrsenja")][-1:] == [drugi] and p.history[-1]["content"].startswith(pomeri),
            f"{ev(p, 'akcija')} {ev(p, 'tag_posle_izvrsenja')} {p.history[-1]}")

    # the model's speech with data and its own question in a turn with a tag is not spoken: one full code read-back (the
    # short question SVERKA_KRATKO after a clean start of the model speech was removed: the caller was confirming the
    # model's words, code-built-confirmation)
    p = await zapisan()
    p.dvizhok.mozak = LazniMozak([pomeri + "Пятница в пятнадцать тридцать у доктора Илич свободна. ",
                          "Перенесла вас. ", "Подтверждаете, что всё верно?"])
    n_gl = len(tekstovi(p.g))
    await p._odgovor(agent.Odgovor(2, "Перенесите, пожалуйста, на пятницу в 15:30."))
    u_glasu = " ".join(t for t, _ in tekstovi(p.g)[n_gl:]).strip()
    proveri("own booking: the model speech with data before the question is not spoken: one full code read-back, «перенесла» is not spoken",
            u_glasu == sverka_ru and u_glasu.count("?") == 1 and "свободна" not in u_glasu and p.ceka_potvrdu == pomeri,
            repr(u_glasu))

    # a pending tag lives one turn: a turn without a read-back drops it, and a later «да» to the model speech executes
    # nothing
    p.dvizhok.mozak = LazniMozak(["Хорошо. Чем ещё могу помочь?"])
    await p._odgovor(agent.Odgovor(3, "Подождите, я подумаю."))
    p.history.append({"role": "assistant", "content": "Николай, суббота в десять. Всё верно?"})
    p.dvizhok.mozak = LazniMozak(["Хорошо."])
    n_izv = len(ev(p, "izvrsi_kod"))
    await p._odgovor(agent.Odgovor(4, "Да, всё верно."))
    proveri("own booking: the pending tag is dropped by a turn without a read-back: a later «да» to the model speech does not reschedule",
            p.ceka_potvrdu is None and agent.NISTA_NIJE_IZVRSENO in (p.dvizhok.mozak.ctx or "") and len(ev(p, "izvrsi_kod")) == n_izv
            and [(z.lekar, z.okno) for z in p.kal.moje] == [("dr Ilić", "četvrtak 9:00")], str(p.dvizhok.mozak.ctx)[-200:])

    # read-back by kind and language from the tag fields; a foreign or nonexistent booking gives None (the old phrase)
    kal = (await zapisan()).kal
    tel = None
    for tag, jezik, ocekivano in [
            (pomeri, "sr", "Pomeram vaš termin: bilo je četvrtak, 9:00, biće petak, 15:30, doktor Ilić. Da li je sve tačno?"),
            (pomeri, "en", "Moving your appointment: from Thursday, 9:00 to Friday, 15:30, Doctor Ilić. Is everything correct?"),
            ("[OTKAZI|četvrtak 9:00]", "ru", "Отменяю вашу запись: четверг, 9:00, доктор Илич. Всё верно?"),
            (zakazi, "ru", "Записываю: Николай Белов, телефон плюс три восемь один, шесть ноль, пять пять пять, "
                           "ноль один шесть три, четверг, 9:00, доктор Илич. Всё верно?"),
            ("[ZAKAZI|Ana|0641112233|subota 10:00|Marković|pregled]", "sr",
             "Upisujem: Ana, telefon nula šest četiri, jedan jedan jedan, dva dva tri tri, subota, 10:00, doktorka Marković. "
             "Da li je sve tačno?"),
            ("[ZAKAZI|Ann|0641112233|subota 10:00|Marković|pregled]", "en",
             "Booking: Ann, phone zero six four, one one one, two two three three, Saturday, 10:00, Doctor Marković. "
             "Is everything correct?"),
            ("[POMERI|sreda 11:00|petak 15:30]", "ru", None),
            ("[OTKAZI|subota 10:00]", "ru", None),
            ("[ZAKAZI|Ana|0641112233|subota 10:00|Petrović|pregled]", "ru", None)]:
        dobijeno = agent.sverka_oznake(tag, jezik, kal, tel)
        proveri(f"own booking: read-back {tag} {jezik}", dobijeno == ocekivano, repr(dobijeno))
    proveri("own booking: the doctor in Russian speech is a surname in Russian letters",
            [profile.lekar_recima(x, "ru") for x in profile.LEKARI] == ["доктор Маркович", "доктор Илич"],
            str([profile.lekar_recima(x, "ru") for x in profile.LEKARI]))
    # the doctor's gender in a Serbian read-back is the form of address from the clinic data (profile.OBRACANJE), not a
    # guess from the name: a guess gave «doktor Marković» for dr Jelena Marković while the model in the same call said
    # «doktorke Marković». A guess by the name ending would give «doktorka» for dr Nikola Ilić too: the line below
    # catches it
    proveri("own booking: the doctor in Serbian speech is the clinic's form of address (doktorka/doktor), not by name",
            [profile.lekar_recima(x, "sr") for x in profile.LEKARI] == ["doktorka Marković", "doktor Ilić"]
            and [profile.lekar_recima(x, "en") for x in profile.LEKARI] == ["Doctor Marković", "Doctor Ilić"],
            str([profile.lekar_recima(x, j) for x in profile.LEKARI for j in ("sr", "en")]))
    proveri("own booking: the form of address is set by the clinic for each doctor in each call language",
            set(profile.OBRACANJE) == set(profile.LEKARI)
            and all(set(f) == set(profile.DANI_JEZIK) and all(f.values()) for f in profile.OBRACANJE.values()),
            str(profile.OBRACANJE))


async def own_booking_consent_checks():
    """A «да» to a question about rescheduling or cancelling one's own booking that names the booked window is consent to
    an action of its own kind, not VEC_ZAKAZANO (a mutant checked only the first window of the question). VEC_ZAKAZANO
    is only for a question about the booking itself: all windows of the question are windows of the call's booking, the
    doctor is the same, no reschedule/cancel words. Repeating an already done reschedule is vec_pomereno, not a refusal.
    With code-built-confirmation these phrases are invariant data: a «да» to the model's speech does not change the
    calendar, only a «да» to the code read-back from the tag fields executes."""
    from receptionist import agent
    zakazi = "[ZAKAZI|Николай Белов|+381605550163|četvrtak 9:00|Ilić|nije navedeno]"
    rekao = "Меня зовут Николай Белов, номер плюс три восемь один, 60 555 01 63, четверг в девять к доктору Иличу."

    async def da_na(pitanje):
        p = poziv_ceo("K10P", LazniMozak([zakazi + " Записала вас к доктору Илич на четверг в девять."]))
        p.jezik = "ru"
        await zapis_potvrdom(p, rekao)
        p.history.append({"role": "assistant", "content": pitanje})
        p.dvizhok.mozak = LazniMozak(["Хорошо."])
        p.n_ev = len(p.dogadjaji)
        await p._odgovor(agent.Odgovor(2, "Да, всё верно."))
        return p

    for pitanje, vrsta in [
            ("Переношу вашу запись с четверга в девять на пятницу в пятнадцать тридцать к доктору Иличу. Всё верно?", "pomeranje"),
            ("Перенести вашу запись с четверга в 9:00 на пятницу в 15:30?", "pomeranje"),
            ("Pomeram vaš termin sa četvrtka u 9 na petak u 15:30 kod dr Ilića. Da li je tačno?", "pomeranje"),
            ("Отменить вашу запись на четверг в девять к доктору Иличу?", "otkazivanje"),
            ("Otkazujem vaš termin u četvrtak u 9 kod dr Ilića. Da li je tačno?", "otkazivanje"),
            ("Переношу на пятницу в пятнадцать тридцать вместо четверга в девять. Всё верно?", "pomeranje")]:
        p = await da_na(pitanje)
        # code-built-confirmation: a «да» to a reschedule/cancel in the model's words executes nothing (a line of its
        # own kind, POTVRDJENO_OZNAKA, would let the next turn execute the brain's tag without a field read-back)
        proveri(f"«да» to {vrsta} in the model's words: the calendar does not change: {pitanje[:50]}",
                [z.okno for z in p.kal.moje] == ["četvrtak 9:00"]
                and not [e for e, _ in p.dogadjaji[p.n_ev:] if e == "izvrsi_kod"]
                and agent.NISTA_NIJE_IZVRSENO in (p.dvizhok.mozak.ctx or ""), (p.dvizhok.mozak.ctx or "")[-260:])
        # a tag of its own kind on the next turn is not executed, the code read-back from its fields is spoken; «да» to
        # it executes it
        oznaka = {"pomeranje": "[POMERI|četvrtak 9:00|petak 15:30]", "otkazivanje": "[OTKAZI|četvrtak 9:00]"}[vrsta]
        await da_sverci(p, 3, "Да, сделайте.", oznaka + " Готово.")
        ceka = p.ceka_potvrdu == oznaka and [z.okno for z in p.kal.moje] == ["četvrtak 9:00"]
        await da_sverci(p, 4, "Да.")
        oc = {"pomeranje": ["petak 15:30"], "otkazivanje": []}[vrsta]
        proveri(f"tag {oznaka} after «да» to the model speech waits for the code read-back, executed on «да» to it: "
                f"{pitanje[:40]}", ceka and [z.okno for z in p.kal.moje] == oc, f"{ceka} {p.kal.moje}")
    p = await da_na("Вы записаны на четверг в девять к доктору Иличу. Всё верно?")
    for pitanje, opis in [("Вы записаны на четверг в девять к доктору Иличу. Всё верно?", "read-back of the booking itself"),
                          ("Вы записаны на четверг в девять к доктору Марковичу. Всё верно?", "another doctor"),
                          ("Четверг в девять и пятница в десять, верно?", "the second window is not booked"),
                          ("Отменяю вашу запись на четверг в девять. Всё верно?", "an order to cancel one's own booking")]:
        p = await da_na(pitanje)
        # the text of the model's question is not parsed: on «да» to any brain: «nothing executed» and the fact of the
        # call's booking
        proveri(f"«да» to the model speech ({opis}): NISTA_NIJE_IZVRSENO and the call booking fact VEC_ZAKAZANO",
                agent.NISTA_NIJE_IZVRSENO in (p.dvizhok.mozak.ctx or "") and "VEĆ ZAKAZANO" in (p.dvizhok.mozak.ctx or "")
                and "četvrtak 9:00 kod dr Ilić" in (p.dvizhok.mozak.ctx or ""), (p.dvizhok.mozak.ctx or "")[-300:])
    # repeating a reschedule already done by this call is not a refusal. A reschedule tag without «да» waits for a
    # read-back, «да» to it makes the code execute it, a later repeat of the tag by the brain is vec_pomereno
    p = await da_na("Вы записаны на четверг в девять к доктору Иличу. Всё верно?")
    p.dvizhok.mozak = LazniMozak(["[POMERI|četvrtak 9:00|petak 15:30] Перенесено на пятницу в 15:30. Хорошего дня!"])
    await p._odgovor(agent.Odgovor(3, "Перенесите на пятницу в 15:30."))
    p.dvizhok.mozak = LazniMozak(["[POMERI|četvrtak 9:00|petak 15:30] Перенос подтверждён, хорошего дня!"])
    await p._odgovor(agent.Odgovor(4, "Да, всё верно."))
    p.dvizhok.mozak = LazniMozak(["[POMERI|četvrtak 9:00|petak 15:30] Да, перенесено на пятницу в 15:30."])
    await p._odgovor(agent.Odgovor(5, "А перенос точно сделан?"))
    akc = [kw["rezultat"] for e, kw in p.dogadjaji if e == "akcija"]
    proveri("repeat of a done reschedule: vec_pomereno, without refusal and replacement",
            akc[-2:] == ["pomereno:četvrtak 9:00->petak 15:30", "vec_pomereno:četvrtak 9:00->petak 15:30"]
            and not p.zamene and [(z.okno) for z in p.kal.moje] == ["petak 15:30"], f"{akc} {p.zamene}")
    # a reschedule of a foreign or nonexistent booking is still a refusal
    rez = p.kal.izvrsi("[POMERI|sreda 11:00|petak 15:30]", probno=True, pozivalac=None)
    proveri("moving a booking that does not exist is refused", rez == "odbijeno:nema_zapisa", rez)


async def consent_after_model_question_checks():
    """What a «да» does after a model question no longer depends on the kind of action the question names: a «да» to the
    model's own speech never changes the calendar, only a «да» to the read-back built by the code from the tag fields
    executes it. The questions below are invariant data covering: first booking vs live booking, the action verb in
    the sentence with the window or in the question itself, a possibility or a condition, verb first, negation and
    alternative, a pending ZAKAZI as consent to book, move words in Serbian Cyrillic. The failure mode guarded: any
    «отменить»/«move» in a question read as «cancel/move confirmed, do not set ZAKAZI», and the FIRST booking was
    never made."""
    from receptionist import agent
    zakazi = "[ZAKAZI|Николай Белов|+381605550163|četvrtak 9:00|Ilić|nije navedeno]"

    async def da_na(pitanje, zapis=False, tel=None, ceka=None, jezik="ru", odgovor=None):
        p = poziv_ceo("K10P", LazniMozak([zakazi + " Записала вас к доктору Илич на четверг в девять."]))
        p.jezik, p.tel = jezik, tel
        if zapis:
            await zapis_potvrdom(p, "Меня зовут Николай Белов, номер плюс три восемь один, 60 555 01 63, четверг в "
                                    "девять к доктору Иличу.")
        p.history.append({"role": "assistant", "content": pitanje})
        # the tag is pending, but the code never spoke its read-back (the question is model speech): a «да» to it does
        # not execute the tag
        p.ceka_potvrdu = ceka
        p.dvizhok.mozak = LazniMozak(["Хорошо."])
        pre, n_ev = sorted((z.tel, z.lekar, z.okno) for z in p.kal.zakazani), len(p.dogadjaji)
        await p._odgovor(agent.Odgovor(2, odgovor or ("Yes, that's right." if jezik == "en" else "Да, всё верно.")))
        posle = sorted((z.tel, z.lekar, z.okno) for z in p.kal.zakazani)
        isto[:] = [pre == posle and not [e for e, _ in p.dogadjaji[n_ev:] if e == "izvrsi_kod"], f"{pre} -> {posle}"]
        return p.dvizhok.mozak.ctx or ""  # brain not queried (regression): return "" rather than raise a TypeError

    isto = []

    def vid(ctx):
        """The line given to the brain for a «да» to model speech: NISTA_NIJE_IZVRSENO (the caller's booking as the fact
        VEC_ZAKAZANO next to it is not a kind of line); IZVRSENO here means the invariant is broken."""
        return ("IZVRSENO" if "sistem sam izvršava" in ctx else "NISTA" if agent.NISTA_NIJE_IZVRSENO in ctx else None)
    for opis, kw, oc in [
            ("first booking, «отменить можно за сутки»", dict(pitanje="Записываю: Николай Белов, телефон 060 555 0163, "
             "четверг, 9:00, доктор Илич. Отменить запись можно за сутки. Всё верно?"), "POTVRDJENO"),
            ("first booking, «before I move forward» (en)", dict(pitanje="Booking: John Smith, phone 060 555 0163, Thursday "
             "9:00, Doctor Ilić. Is everything correct before I move forward?", jezik="en"), "POTVRDJENO"),
            ("first booking, «перенести» in a question with no live booking", dict(pitanje="Записываю на четверг в 9:00 к доктору Иличу, "
             "перенести потом можно. Всё верно?"), "POTVRDJENO"),
            ("pending ZAKAZI, «отменить» in the question while a booking is live", dict(pitanje="Отменить запись можно за сутки, "
             "записываю Анну на четверг в девять, всё верно?", zapis=True, ceka="[ZAKAZI|Ana|0641112233|četvrtak 9:00|Ilić|x]"),
             "NIJE"),
            ("live booking, a condition in a separate sentence: read-back of the booking itself", dict(pitanje="Вы записаны на четверг в "
             "девять к доктору Иличу. Если планы изменятся, запись можно перенести или отменить. Всё верно?", zapis=True),
             "VEC"),
            ("booking under the caller's number from an earlier call: move", dict(pitanje="Перенести вашу запись со среды в 11:00 "
             "на пятницу в 15:30?", tel="+381 63 555 0101"), "pomeranje"),
            ("Serbian Cyrillic: move of the caller's own booking", dict(pitanje="Померам ваш термин са четвртка у 9 на "
             "петак у 15:30 код др Илића. Да ли је тачно?", zapis=True, jezik="sr"), "pomeranje"),
            ("live booking, «before I move forward» (en): read-back of the booking itself, not a move", dict(
             pitanje="You are booked for Thursday 9:00 with Doctor Ilić. Is everything correct before I move forward?",
             zapis=True, jezik="en"), "VEC"),
            # a possibility or a condition of an action is not consent to the action (the 24 h rule from the knowledge
            # base)
            ("live booking, «отменить можно за сутки» in the sentence with the window (ru)", dict(pitanje="Вы записаны на четверг в "
             "девять к доктору Иличу, отменить можно за сутки. Всё верно?", zapis=True), "VEC"),
            ("live booking, «otkazivanje je moguće» (sr)", dict(pitanje="Upisani ste za četvrtak u 9 kod dr Ilića, "
             "otkazivanje je moguće najkasnije 24 sata ranije. Da li je sve tačno?", zapis=True, jezik="sr"), "VEC"),
            ("live booking, «moguće je otkazati» as a verb (sr)", dict(pitanje="Upisani ste za četvrtak u 9 kod dr "
             "Ilića, moguće je otkazati najkasnije 24 sata ranije. Da li je sve tačno?", zapis=True, jezik="sr"), "VEC"),
            ("live booking, «могуће је отказати» in Serbian Cyrillic", dict(pitanje="Уписани сте за четвртак у 9 "
             "код др Илића, могуће је отказати најкасније 24 сата раније. Да ли је све тачно?", zapis=True, jezik="sr"), "VEC"),
            ("live booking, «you can cancel up to 24 hours before» (en)", dict(pitanje="You're booked for Thursday at 9:00 "
             "with Doctor Ilić, you can cancel up to 24 hours before. Is everything correct?", zapis=True, jezik="en"), "VEC"),
            ("live booking, «отмена за сутки» as a noun", dict(pitanje="Вы записаны на четверг в девять, отмена за "
             "сутки. Всё верно?", zapis=True), "VEC"),
            ("live booking, «Отменить можно за сутки, всё верно?» without a window: not a cancel", dict(pitanje="Отменить можно за "
             "сутки, всё верно?", zapis=True), "BEZ_TERMINA"),
            ("live booking, «Если хотите перенести, скажите» in a question with a window: not a move", dict(pitanje="Вы записаны на "
             "четверг в девять к доктору Иличу; если захотите перенести, скажите, всё верно?", zapis=True), "VEC"),
            ("live booking, offer «Могу перенести вашу запись...»: move", dict(pitanje="Могу перенести вашу запись с "
             "четверга в девять на пятницу в 15:30, всё верно?", zapis=True), "pomeranje"),
            ("live booking, «move on»/«move ahead» (en): not a move", dict(pitanje="You are booked for Thursday "
             "9:00 with Doctor Ilić. Is everything correct before we move on or move ahead?", zapis=True, jezik="en"), "VEC"),
            ("first booking, «move on» (en): booking", dict(pitanje="Booking: John Smith, Thursday 9:00, Doctor "
             "Ilić. Is everything correct before we move on?", jezik="en"), "POTVRDJENO"),
            ("booking under the caller's number, caller ID 0635550101: move", dict(pitanje="Перенести вашу запись "
             "со среды в 11:00 на пятницу в 15:30?", tel="0635550101"), "pomeranje"),
            ("live booking, question without a window «Отменить вашу запись?»: cancel", dict(pitanje="Хорошо. Отменить вашу запись?",
             zapis=True), "otkazivanje"),
            ("Serbian Cyrillic: cancel of the caller's own booking", dict(pitanje="Отказујем ваш термин у четвртак у 9 код др Илића. "
             "Да ли је тачно?", zapis=True, jezik="sr"), "otkazivanje"),
            # the action counts only when the sentence itself names it (verb first after an introductory word or an
            # offer); an alternative or a negation with a live booking is a read-back of the booking, not a cancel or
            # move
            ("live booking, «Всё верно, или хотите отменить запись?»: not a cancel", dict(pitanje="Вы записаны на четверг в "
             "девять к доктору Иличу. Всё верно, или хотите отменить запись?", zapis=True), "VEC"),
            ("live booking, «Is that correct, or would you like to cancel?» (en): not a cancel", dict(pitanje="You're booked "
             "for Thursday at 9:00. Is that correct, or would you like to cancel?", zapis=True, jezik="en"), "VEC"),
            ("live booking, «Отменять ничего не нужно»: not a cancel", dict(pitanje="Отменять ничего не нужно, вы записаны на "
             "четверг в девять к доктору Иличу. Всё верно?", zapis=True), "VEC"),
            ("live booking, «Ничего не переносим»: not a move", dict(pitanje="Ничего не переносим, ваша запись на четверг "
             "в девять. Всё верно?", zapis=True), "VEC"),
            ("live booking, «Ne otkazujemo ništa» (sr): not a cancel", dict(pitanje="Ne otkazujemo ništa, vaš termin je "
             "četvrtak u 9 kod dr Ilića. Da li je tačno?", zapis=True, jezik="sr"), "VEC"),
            ("live booking, «No need to cancel» (en): not a cancel", dict(pitanje="No need to cancel, you are booked for "
             "Thursday at 9:00. Is that correct?", zapis=True, jezik="en"), "VEC"),
            ("live booking, «Всё верно или отменить запись?» without a comma: not a cancel", dict(pitanje="Вы записаны на четверг "
             "в девять. Всё верно или отменить запись?", zapis=True), "VEC"),
            ("live booking, «ili želite da otkažete» (sr): not a cancel", dict(pitanje="Vaš termin je četvrtak u 9. Da li je "
             "tačno ili želite da otkažete?", zapis=True, jezik="sr"), "VEC"),
            ("live booking, «Хотите отменить запись?»: a question about a wish, not a cancel", dict(pitanje="Вы записаны на четверг в "
             "девять. Хотите отменить запись?", zapis=True), "VEC"),
            ("live booking, «Перенести или отменить вашу запись?»: an alternative, not an action", dict(pitanje="Перенести "
             "или отменить вашу запись?", zapis=True), "BEZ_TERMINA"),
            ("boundary: «Можно отменить вашу запись ... прямо сейчас?»: in doubt it is not an action", dict(pitanje="Можно "
             "отменить вашу запись на четверг в девять прямо сейчас?", zapis=True), "VEC"),
            # reverse-polarity question: any answer is neither an action nor consent, the brain asks directly
            *[(f"live booking, «..., не возражаете?» -> «{o}»: ask directly", dict(pitanje="Переношу вашу запись с "
               "четверга в девять на пятницу в 15:30, не возражаете?", zapis=True, odgovor=o), "OBRNUTO")
              for o in ["Да.", "Да, возражаю.", "Не возражаю.", "Нет, не возражаю."]],
            ("live booking, «nemate ništa protiv?» (sr): ask directly", dict(pitanje="Pomeram vaš termin na petak u "
             "15:30, nemate ništa protiv?", zapis=True, jezik="sr", odgovor="Da."), "OBRNUTO"),
            ("live booking, «you don't mind?» (en): ask directly", dict(pitanje="I'm moving your appointment to "
             "Friday at 15:30, you don't mind?", zapis=True, jezik="en"), "OBRNUTO"),
            ("live booking, «Отменять не будем, вы записаны...»: negation in the part with the verb, not a cancel", dict(
             pitanje="Отменять не будем, вы записаны на четверг в девять. Всё верно?", zapis=True), "VEC"),
            ("live booking, «Cancel your appointment ...?» (en): cancel", dict(pitanje="Cancel your appointment "
             "on Thursday at 9:00?", zapis=True, jezik="en"), "otkazivanje"),
            ("live booking, «Moving your appointment ...» (en): move («appointment» is not the negation «n't»)", dict(
             pitanje="Moving your appointment from Thursday 9:00 to Friday 15:30. Is that correct?", zapis=True,
             jezik="en"), "pomeranje"),
            ("live booking, «if you need to cancel just call us» (en): not a cancel", dict(pitanje="You're booked for "
             "Thursday at 9:00 with Doctor Ilić, if you need to cancel just call us. Is that correct?", zapis=True,
             jezik="en"), "VEC"),
            ("live booking, verb first and «if» (en): a condition, not a cancel", dict(pitanje="Cancelling your "
             "appointment on Thursday at 9:00 is free if you call a day ahead. Is that correct?", zapis=True, jezik="en"),
             "VEC"),
            ("live booking, verb first and «you could» (en): a possibility, not a cancel", dict(pitanje="Cancelling "
             "your appointment on Thursday at 9:00 is something you could do online. Is that correct?", zapis=True,
             jezik="en"), "VEC"),
            ("live booking, verb first and «isn't» (en): a negation, not a cancel", dict(pitanje="Cancelling "
             "isn't needed, you're booked for Thursday at 9:00. Is that correct?", zapis=True, jezik="en"), "VEC"),
            ("live booking, verb first and «not» (en): a negation, not a cancel", dict(pitanje="Cancelling "
             "your appointment on Thursday at 9:00 is not needed. Is that correct?", zapis=True, jezik="en"), "VEC"),
            ("live booking, «Move or cancel ...?» (en): an alternative, not an action", dict(pitanje="Move or "
             "cancel your appointment on Thursday at 9:00?", zapis=True, jezik="en"), "VEC"),
            ("live booking, «Otkazati ne treba» (sr): a negation, not a cancel", dict(pitanje="Otkazati ne treba, "
             "vaš termin je četvrtak u 9 kod dr Ilića. Da li je tačno?", zapis=True, jezik="sr"), "VEC"),
            ("live booking, introductory word «Хорошо, отменить вашу запись...?»: cancel", dict(pitanje="Хорошо, отменить "
             "вашу запись на четверг в девять?", zapis=True), "otkazivanje"),
            ("live booking, offer «Shall I cancel your appointment» (en): cancel", dict(pitanje="Shall I cancel your "
             "appointment, is everything correct?", zapis=True, jezik="en"), "otkazivanje"),
            ("live booking, offer «Da pomerim vaš termin» (sr): move", dict(pitanje="Da pomerim vaš termin, da li je "
             "sve tačno?", zapis=True, jezik="sr"), "pomeranje"),
            # real imperatives with any introductory words are an action (they were once read as «already booked»)
            *[(f"live booking, imperative with an introductory word «{q[:24]}...»: cancel", dict(pitanje=q, zapis=True, jezik=j), "otkazivanje")
              for j, q in [("ru", "Хорошо, тогда отменяю вашу запись на четверг в девять. Верно?"),
                           ("ru", "Поняла, отменяю вашу запись на четверг в девять. Всё верно?"),
                           ("ru", "Конечно, отменяю вашу запись на четверг в девять. Всё верно?"),
                           ("ru", "Да, отменяю вашу запись на четверг в девять. Всё верно?"),
                           ("ru", "Вашу запись на четверг в девять отменяю, всё верно?"),
                           ("en", "Sure, I'll cancel your appointment on Thursday at 9:00. Is that correct?"),
                           ("en", "I'll go ahead and cancel your appointment on Thursday at 9:00. Is that correct?"),
                           ("en", "I will now cancel your appointment on Thursday at 9:00, is that okay?"),
                           ("sr", "Razumem, otkazujem vaš termin u četvrtak u 9. Da li je tačno?"),
                           ("sr", "U redu, onda otkazujem vaš termin u četvrtak u 9. Da li je tačno?"),
                           ("sr", "Dakle, otkazujem vaš termin u četvrtak u 9. Da li je tačno?"),
                           ("sr", "Da, otkazujem vaš termin u četvrtak u 9. Da li je tačno?"),
                           ("sr", "Naravno, otkazujem vaš termin u četvrtak u 9. Da li je tačno?"),
                           ("en", "Certainly, I'll cancel your appointment on Thursday at 9:00. Is that correct?"),
                           ("en", "No problem, I'll cancel your appointment on Thursday at 9:00. Is that correct?"),
                           ("ru", "Отменяю вашу запись на четверг в девять. Всё верно?"),
                           ("en", "I'll cancel your appointment on Thursday at 9:00. Is that correct?"),
                           ("ru", "Я отменю вашу запись на четверг в девять, хорошо?"),
                           ("ru", "Тогда отменяю вашу запись на четверг в девять. Верно?"),
                           ("en", "Okay, I'm cancelling your appointment on Thursday at 9:00. Is that correct?"),
                           ("ru", "Давайте отменим вашу запись на четверг в девять?"),
                           ("en", "Can I cancel your appointment on Thursday at 9:00?"),
                           ("ru", "Вы записаны на четверг в девять, отменяем?"),
                           ("ru", "Отменить вашу запись на четверг в девять, не так ли?"),
                           ("ru", "Отменяю вашу запись на четверг в девять, но сначала уточню: всё верно?"),
                           ("ru", "Отменяю вашу запись на четверг в девять, а на пятницу в 15:30 не записываю. Верно?"),
                           ("ru", "Хотите, я отменю вашу запись на четверг в девять?"),
                           ("en", "Would you like me to cancel your appointment on Thursday at 9:00?")]],
            *[(f"live booking, move imperative «{q[:24]}...»: move", dict(pitanje=q, zapis=True, jezik=j), "pomeranje")
              for j, q in [("ru", "Переношу вас на пятницу в 10:00. Всё верно?"),
                           ("ru", "Перенести вашу запись на пятницу в 15:30, верно?"),
                           ("ru", "Переношу вашу запись на пятницу в 15:30; на четверг в девять никого не ставлю. Верно?"),
                           ("ru", "Не отменяем, переносим вашу запись на пятницу в 15:30?"),
                           ("sr", "Da li da pomerim vaš termin na petak u 15:30?"),
                           ("en", "Can I move your appointment from Thursday 9:00 to Friday 15:30?"),
                           ("sr", "Dobro, imam petak u dvanaest kod dr Marković. Da li da potvrdim pomeranje termina sa "
                                  "četvrtka u 9 na petak u dvanaest?")]],
            ("live booking, «Da li da otkažem vaš termin?» (sr): cancel", dict(pitanje="Da li da otkažem vaš termin u "
             "četvrtak u 9?", zapis=True, jezik="sr"), "otkazivanje"),
            ("live booking, «Hoćete da otkažem vaš termin?» (sr): cancel (offer in the first person)", dict(pitanje="Hoćete da "
             "otkažem vaš termin u četvrtak u 9?", zapis=True, jezik="sr"), "otkazivanje"),
            # negation, choice, wish, condition, modal verb: not an action
            *[(f"live booking, «{q[:30]}...»: not an action", dict(pitanje=q, zapis=True, jezik=j), oc)
              for j, q, oc in [("ru", "Не надо отменять, вы записаны на четверг в девять. Всё верно?", "VEC"),
                               ("ru", "Отменять запись на четверг в девять не будем, верно?", "VEC"),
                               ("sr", "Nemojte otkazivati, vaš termin je četvrtak u 9. Da li je tačno?", "VEC"),
                               ("en", "Don't cancel, you're booked for Thursday at 9:00. Is that right?", "VEC"),
                               ("en", "We won't cancel anything, you're booked for Thursday at 9:00. Correct?", "VEC"),
                               ("sr", "Ništa ne pomeramo, termin ostaje četvrtak u 9. Tačno?", "VEC"),
                               ("ru", "Отменять вашу запись на четверг в девять мы не станем, хорошо?", "VEC"),
                               ("ru", "Вы записаны на четверг в девять. Оставляем или отменяем?", "VEC"),
                               ("en", "Thursday at 9:00 with Doctor Ilić: keep it or cancel it?", "VEC"),
                               ("en", "Would you like to cancel your appointment on Thursday at 9:00?", "VEC"),
                               ("ru", "А если отменить вашу запись на четверг в девять?", "VEC"),
                               # a conditional or wished-for action with a new window: ask directly, not a general
                               # consent («izvrši zakazivanje» with a new window would risk a second booking)
                               ("ru", "Могли бы перенести вашу запись на пятницу в 15:30?", "NEJASNA"),
                               ("ru", "Вы записаны на четверг в девять, хотите отменить?", "VEC"),
                               ("ru", "Если планы изменились, отменяю вашу запись на четверг в девять?", "VEC"),
                               ("ru", "Если хотите, отменим вашу запись на четверг в девять?", "VEC"),
                               ("sr", "Želite li da otkažete termin u četvrtak u 9?", "VEC")]],
            # a rule, a deadline or a purpose of an action inside the read-back of a live booking is not an imperative
            *[(f"rule «{q[:40]}...»: not an action", dict(pitanje=q, zapis=True, jezik=j), "VEC")
              for j, q in [("ru", "Вы записаны на четверг в девять к доктору Иличу, отменить запись нужно за сутки. Всё верно?"),
                           ("ru", "Вы записаны на четверг в девять, чтобы отменить запись, позвоните за сутки. Всё верно?"),
                           ("en", "You're booked for Thursday at 9:00 with Doctor Ilić, to cancel, just call us a day ahead. "
                                  "Is that correct?"),
                           ("en", "You're booked for Thursday at 9:00, please cancel at least 24 hours before. Is that correct?"),
                           ("sr", "Upisani ste za četvrtak u 9 kod dr Ilića, otkazati treba najkasnije 24 sata ranije. Da li "
                                  "je tačno?"),
                           ("ru", "Вы записаны на четверг в девять, перенести запись придётся за сутки. Всё верно?"),
                           ("ru", "Вы записаны на четверг в девять; не забудьте: отменять нужно за сутки. Всё верно?"),
                           ("ru", "Вы записаны на четверг в девять к доктору Иличу, отменять надо не позже чем за сутки. Всё "
                                  "верно?"),
                           # a rule and a purpose without a deadline (the deadline word list _ROK does not cover them)
                           ("ru", "Вы записаны на четверг в девять, отменить запись нужно по телефону. Всё верно?"),
                           ("sr", "Upisani ste za četvrtak u 9 kod dr Ilića, otkazati treba telefonom. Da li je tačno?"),
                           ("en", "You're booked for Thursday at 9:00 with Doctor Ilić, to cancel, just call us. Is that "
                                  "correct?"),
                           # a rule part cancels the action of the whole sentence, also when the imperative is in a
                           # neighbouring part (pairs with the imperatives with a deadline in another part below)
                           ("ru", "Давайте отменим вашу запись на четверг в девять, отменять нужно за сутки. Всё верно?"),
                           ("en", "You're booked for Thursday at 9:00, cancellations need to be made 24 hours in advance, so "
                                  "to cancel just call. Correct?"),
                           ("ru", "Отменить запись на четверг в девять следует заранее, всё верно?"),
                           ("en", "You're booked for Thursday at 9:00, you must cancel at least a day before. Correct?"),
                           ("en", "To cancel your appointment on Thursday at 9:00, I need your name. Is that right?"),
                           # boundary (README): «have to»/«придётся» is a rule, not an announcement of an action
                           ("en", "I'll have to cancel your appointment on Thursday at 9:00, is that okay?"),
                           ("ru", "Придётся отменить вашу запись на четверг в девять, хорошо?"),
                           # dangerous side: a rule with «no later than»/«ne kasnije od» in a neighbouring part is not
                           # an imperative; a negation inside a deadline phrase does not cancel the rule
                           ("en", "Let's cancel your appointment on Thursday at 9:00, you need to cancel no later than a day before. Correct?"),
                           ("sr", "Otkazujemo vaš termin u četvrtak u 9, otkazati treba ne kasnije od 24 sata pre. Da li je tačno?"),
                           ("ru", "Давайте отменим вашу запись на четверг в девять, отменять надо не позже чем за сутки. Всё верно?"),
                           # dangerous side: the rule is in the main clause and the cancel verb in a subordinate reason
                           # clause: an explanation, not an imperative (taking the verb from the whole part gave OTKAZI)
                           ("en", "For Thursday at 9:00 you need to call a day ahead because we cancel appointments by phone only. Correct?"),
                           ("en", "You need to call us a day ahead because we cancel appointments on Thursday at 9:00 by phone only. Correct?"),
                           ("sr", "Za četvrtak u 9 javite se dan ranije jer termine otkazujemo samo telefonom, u redu?"),
                           ("sr", "Za četvrtak u 9 morate se javiti dan ranije pošto otkazujemo samo telefonom, je l' tako?"),
                           ("ru", "На четверг в девять позвоните нам за сутки, потому что отменяем записи только по телефону. Всё верно?"),
                           ("ru", "Вы записаны на четверг в девять, звонить нужно за сутки, так как отменяем записи только по телефону. Всё верно?"),
                           # «otkazuje/otkazuju» is a cancel verb: a rule part with it cancels the neighbouring
                           # imperative
                           ("sr", "Otkazujem vaš termin u četvrtak u 9 jer je pravilo da se otkazuje dan ranije. Da li je tačno?"),
                           # the purpose «so to move» is the only sign of a rule in the part
                           ("en", "Moves must be made at least 24 hours ahead, so to move your appointment on Thursday at 9:00 call us. Correct?"),
                           # boundary (README): «as» not before a pronoun is not a conjunction, a deadline in the same
                           # clause makes it a rule; «Since you asked I'll cancel» without a comma: a main clause
                           # without a verb
                           ("en", "I'll cancel your appointment on Thursday at 9:00 as discussed in advance. Is that correct?"),
                           ("en", "Since you asked I'll cancel your appointment on Thursday at 9:00. Is that correct?"),
                           # a negation in the main clause cancels the imperative even with a reason in a subordinate
                           # clause
                           ("ru", "Не отменяю вашу запись на четверг в девять, потому что вы предупредили поздно. Всё верно?"),
                           ("sr", "Ne otkazujemo vaš termin u četvrtak u 9 jer je doktor tu. Da li je tačno?"),
                           ("en", "We won't cancel your appointment on Thursday at 9:00 because the doctor is in. Correct?"),
                           # dangerous side: a general clinic rule in the main clause (a general object, no possessive
                           # and no window) is not an imperative (a «да» used to cancel the live booking)
                           ("ru", "Вы записаны на четверг в девять, записи мы отменяем только по телефону, хорошо?"),
                           ("en", "You're booked for Thursday at 9:00, we only cancel appointments by phone, okay?"),
                           ("sr", "Upisani ste za četvrtak u 9, termine otkazujemo samo telefonom, u redu?"),
                           ("ru", "Вы записаны на четверг в девять, переносим записи только по телефону, хорошо?"),
                           ("en", "You're booked for Thursday at 9:00, so we cancel appointments by phone only, okay?"),
                           ("ru", "Вы записаны на четверг в девять, поэтому записи отменяем только по телефону, хорошо?"),
                           ("sr", "Upisani ste za četvrtak u 9, zato termine otkazujemo samo telefonom, u redu?")]],
            # reverse side of the rule cases: an imperative with similar words stays an imperative («нужно» in a
            # neighbouring part, «go ahead», «u 9 sati» is a time and not a deadline, «Should I cancel» is an offer)
            *[(f"imperative «{q[:40]}...»: an action", dict(pitanje=q, zapis=True, jezik=j), oc)
              for j, q, oc in [("ru", "Ничего не нужно, отменяю вашу запись на четверг в девять. Всё верно?", "otkazivanje"),
                               ("en", "I'll go ahead and cancel your appointment on Thursday at 9:00. Is that correct?",
                                "otkazivanje"),
                               ("sr", "Otkazujem vaš termin u četvrtak u 9 sati kod dr Ilića. Da li je tačno?", "otkazivanje"),
                               ("en", "Should I cancel your appointment on Thursday at 9:00?", "otkazivanje"),
                               ("ru", "Хорошо, поняла вас, конечно, сейчас всё сделаю: отменяю вашу запись на четверг в "
                                      "девять. Всё верно?", "otkazivanje"),
                               ("ru", "Переношу вашу запись на пятницу в 15:30, отменять не будем. Верно?", "pomeranje"),
                               # a deadline in a part without the action verb and the time «pre podne» do not cancel an
                               # imperative; a one-day window shift in a move is a window, not a deadline (searching the
                               # deadline in the whole sentence read a cancel as «already booked», a move as «ask
                               # directly»)
                               ("ru", "Отменяю вашу запись на четверг в девять, вы предупредили за сутки, так что без "
                                      "оплаты. Всё верно?", "otkazivanje"),
                               ("en", "I'll cancel your appointment on Thursday at 9:00, since it's at least 24 hours ahead "
                                      "there's no fee. Is that correct?", "otkazivanje"),
                               ("sr", "Otkazujem vaš termin u četvrtak u 9, javili ste se 24 sata ranije. Da li je tačno?",
                                "otkazivanje"),
                               ("sr", "Otkazujem vaš termin u četvrtak u 9 sati pre podne. Da li je tačno?", "otkazivanje"),
                               ("sr", "Pomeram vaš termin na sredu u 9, dan ranije. Da li je tačno?", "pomeranje"),
                               ("en", "Moving your appointment one day ahead, to Wednesday at 9:00. Is that correct?",
                                "pomeranje"),
                               ("ru", "Переношу вашу запись на пятницу в 15:30, приходите заранее. Всё верно?", "pomeranje"),
                               # a negated rule is not a rule: the imperative in a neighbouring part stays an imperative
                               ("ru", "Отменять ничего не нужно, переношу вашу запись на пятницу в 15:30. Верно?",
                                "pomeranje"),
                               # a deadline in a subordinate clause without a comma, «at least» without a unit of time,
                               # «so to confirm», «unapred za jedan dan» in a move: all imperatives
                               ("sr", "Otkazujem vaš termin u četvrtak u 9 jer ste javili 24 sata ranije. Da li je tačno?", "otkazivanje"),
                               ("sr", "Otkazujem vaš termin u četvrtak u 9 jer ste nas obavestili dan ranije. Da li je tačno?", "otkazivanje"),
                               ("en", "I'll cancel your appointment on Thursday at 9:00 since you called more than a day ahead. Is that correct?", "otkazivanje"),
                               ("en", "I'm cancelling your appointment on Thursday at 9:00 as you let us know in advance. Is that correct?", "otkazivanje"),
                               ("ru", "Отменяю вашу запись на четверг в девять, так как вы предупредили за сутки. Всё верно?", "otkazivanje"),
                               ("ru", "Спасибо, что предупредили заранее, отменяю вашу запись на четверг в девять. Всё верно?", "otkazivanje"),
                               ("sr", "Hvala što ste javili unapred, otkazujem vaš termin u četvrtak u 9. Da li je tačno?", "otkazivanje"),
                               ("en", "Okay, I'll cancel at least the Thursday 9:00 appointment. Is that correct?", "otkazivanje"),
                               ("sr", "Otkazujem vaš termin u četvrtak u 9 sati posle podne. Da li je tačno?", "otkazivanje"),
                               ("sr", "Otkazujem vaš termin u četvrtak u 9 sati pre podneva. Da li je tačno?", "otkazivanje"),
                               ("en", "To confirm I'm cancelling your appointment on Thursday at 9:00. Is that right?", "otkazivanje"),
                               ("en", "So to confirm I'll cancel your appointment on Thursday at 9:00. Is that right?", "otkazivanje"),
                               ("en", "So, to confirm, I'll cancel your appointment on Thursday at 9:00. Is that right?", "otkazivanje"),
                               ("ru", "Отменять заранее не нужно, отменяю вашу запись на четверг в девять. Верно?", "otkazivanje"),
                               ("en", "No need to cancel in advance, I'll cancel your appointment on Thursday at 9:00 now. Correct?", "otkazivanje"),
                               ("en", "Moving your appointment two hours ahead, to Thursday at 11:00. Is that correct?", "pomeranje"),
                               ("sr", "Pomeram vaš termin dan ranije, na sredu u 9. Da li je tačno?", "pomeranje"),
                               ("sr", "Pomeram vaš termin unapred za jedan dan, na sredu u 9. Da li je tačno?", "pomeranje"),
                               # reverse side: the verb in the main clause, a reason or a deadline in the subordinate
                               # one: an imperative; «Since you asked, I'll cancel»: the comma separates the
                               # introductory part
                               ("en", "I'll move your appointment to Friday at 15:30 since Thursday is full. Correct?", "pomeranje"),
                               ("sr", "Otkazujem vaš termin u četvrtak u 9 pošto ste javili na vreme. Da li je tačno?", "otkazivanje"),
                               ("ru", "Отменяю вашу запись на четверг в девять, поскольку вы предупредили заранее. Верно?", "otkazivanje"),
                               ("en", "Rescheduling your appointment to Friday at 15:30 because you asked us in advance. Is that correct?", "pomeranje"),
                               ("en", "I'll cancel your appointment on Thursday at 9:00 as it's more than 24 hours ahead. Correct?", "otkazivanje"),
                               ("en", "I'll cancel your appointment on Thursday at 9:00 as you asked. Is that correct?", "otkazivanje"),
                               ("en", "Since you asked, I'll cancel your appointment on Thursday at 9:00. Is that correct?", "otkazivanje"),
                               # a negation in a subordinate reason clause does not cancel the imperative (the most
                               # common clinic phrase when cancelling); the negation is not searched in the whole part
                               ("ru", "Отменяю вашу запись на четверг в девять потому что доктора не будет. Всё верно?", "otkazivanje"),
                               ("ru", "Отменяю вашу запись на четверг в девять, потому что доктора не будет. Всё верно?", "otkazivanje"),
                               ("sr", "Otkazujem vaš termin u četvrtak u 9 jer doktor nije tu. Da li je tačno?", "otkazivanje"),
                               ("sr", "Отказујем ваш термин у четвртак у 9 јер доктор није ту. Да ли је тачно?", "otkazivanje"),
                               ("en", "I'll cancel your appointment on Thursday at 9:00 because the doctor won't be in. Is that correct?", "otkazivanje"),
                               ("en", "I'll cancel your appointment on Thursday at 9:00 because we have no free doctor. Is that correct?", "otkazivanje"),
                               # reverse side: «so»/«zato»/«поэтому» before an imperative with the caller's own object
                               ("sr", "Upisani ste za četvrtak u 9, zato otkazujem vaš termin. Da li je tačno?", "otkazivanje"),
                               ("en", "So I'll cancel your appointment on Thursday at 9:00. Is that correct?", "otkazivanje"),
                               ("ru", "Поэтому отменяю вашу запись на четверг в девять. Всё верно?", "otkazivanje"),
                               # a possibility in a subordinate reason clause does not cancel the imperative
                               ("sr", "Otkazujem vaš termin u četvrtak u 9 pošto doktor ništa ne može da uradi. Da li je tačno?", "otkazivanje")]],
            # an action and a choice in different parts: a bare «да» does not choose
            *[(f"choice «{q[:40]}...»: ask directly", dict(pitanje=q, zapis=True, jezik=j, odgovor=odg), oc)
              for j, q, odg, oc in [
                  ("ru", "Переношу вашу запись на пятницу в 15:30, или вам удобнее другой день?", "Да.", "NEJASNA"),
                  ("sr", "Pomeram vaš termin na petak u 15:30, ili vam više odgovara neki drugi dan?", "Da.", "NEJASNA"),
                  ("en", "I'll move your appointment to Friday at 15:30, or would another day suit you better?", "Yes.",
                   "NEJASNA"),
                  # a choice in the part with the verb is not an action anyway, «ask directly» is not needed: the read-
                  # back of a live booking is «already booked», a question without a window is no consent to book
                  ("ru", "Вы записаны на четверг в девять, всё верно, или хотите отменить запись?", "Да.", "VEC"),
                  ("ru", "Всё верно, или хотите отменить запись?", "Да.", "BEZ_TERMINA")]],
            # a possibility or a wish of an action with a new window: ask directly
            *[(f"possibility or wish «{q[:40]}...»: ask directly", dict(pitanje=q, zapis=True, jezik=j), "NEJASNA")
              for j, q in [("ru", "Если удобно, перенесу вашу запись на пятницу в 15:30?"),
                           # «переносить» is a move verb, a rule part with it cancels the imperative (as for cancel); a
                           # new window: ask directly
                           ("ru", "Переношу вашу запись на пятницу в 15:30, потому что переносить нужно заранее. Всё верно?"),
                           ("ru", "Хотите перенести вашу запись на пятницу в 15:30?"),
                           ("en", "Would you like to move your appointment to Friday at 15:30?")]],
            # a verb only under negation plus a new window is not «ask directly»: it is consent to book that window
            ("negated action, booking Anna for Friday: consent to the booking", dict(
             pitanje="Отменять ничего не будем, записываю Анну на пятницу в 15:30, верно?", zapis=True), "POTVRDJENO")]:
        # a «да» to a model question never changes the calendar, whatever the question says (the question text is not
        # parsed). With a «да» the brain gets NISTA_NIJE_IZVRSENO (the caller's booking comes as the fact VEC_ZAKAZANO
        # next to it); without a «да» there is no such line
        ctx = await da_na(**kw)
        odg = kw.get("odgovor") or ("Yes, that's right." if kw.get("jezik") == "en" else "Да, всё верно.")
        nov = {"NISTA"} if agent.potvrdio(kw["pitanje"], odg) else {None}
        proveri(f"case {opis}: a «да» to model speech (wording class {oc}) leaves the calendar unchanged, the brain gets {sorted(map(str, nov))}",
                vid(ctx) in nov and isto[0], f"{vid(ctx)} {isto[1]} {ctx[-220:]}")
    # a first-person offer: «я/мы» before an action verb; a bare «я» in a wish part is not an offer (the outcome must
    # not depend on a comma: «...в девять я правильно поняла?» without it once gave a cancel, with it did not)
    for rec, oc in [("Вы хотите отменить вашу запись на четверг в девять я правильно поняла?", None),
                    ("Вы хотите отменить вашу запись на четверг в девять, я правильно поняла?", None),
                    ("Хотите, я перенесу вашу запись на пятницу в 15:30?", "POMERI"),
                    ("Хотите, мы сейчас отменим вашу запись на четверг в девять?", "OTKAZI"),
                    # a deadline inside a rule with «не позже» is a rule; a one-day shift in a cancel is a deadline
                    ("Переношу вашу запись на пятницу в 15:30, отменять надо не позже чем за сутки.", None),
                    ("Please cancel your appointment a day before.", None),
                    # a deadline is the only sign of a rule in the part (the _POMAK shift of a move is not a deadline)
                    ("Please reschedule your appointment in advance.", None),
                    ("Переношу вашу запись на пятницу в 15:30.", "POMERI"),
                    # whole rules are rules; without a deadline word it is an imperative
                    ("Отменить запись можно не позднее чем за сутки, отменяю вашу запись на четверг в девять. Верно?", None),
                    ("Otkazati termin treba dan ranije, otkazujem vaš termin u četvrtak u 9. Da li je tačno?", None),
                    ("Please cancel your appointment on Thursday at 9:00 one day ahead. Is that clear?", None),
                    ("Отменять запись на четверг в девять нужно не позже чем за два часа, всё верно?", None),
                    ("Otkazivanje termina u četvrtak u 9: otkazati najkasnije 24 sata pre. Da li je jasno?", None),
                    ("You're booked for Thursday at 9:00; to reschedule, call us beforehand. Correct?", None),
                    ("Вы записаны на четверг в девять, переносить запись нужно заранее. Всё верно?", None),
                    ("Let's cancel your appointment on Thursday at 9:00, you need to cancel no later than a day before. Correct?", None),
                    ("Otkazujemo vaš termin u četvrtak u 9, otkazati treba ne kasnije od 24 sata pre. Da li je tačno?", None),
                    ("Мы отменяем записи только за сутки.", None),
                    ("Otkazujemo termine najkasnije dan ranije.", None),
                    ("We cancel appointments at least 24 hours ahead.", None),
                    # a word from the deadline dictionary is the only sign of a rule
                    ("Отменить запись за сутки.", None),
                    ("Отменить запись за два часа.", None),
                    ("Отменить запись заранее.", None),
                    ("Отменить запись не позже пятницы.", None),
                    ("Отменить запись не позднее пятницы.", None),
                    ("Otkazati termin najkasnije u sredu.", None),
                    ("Otkazati termin ne kasnije od srede.", None),
                    ("Otkazati termin unapred.", None),
                    ("Otkazati termin unapred za jedan dan.", None),
                    ("Otkazati termin dan ranije.", None),
                    ("Otkazati termin dva dana pre.", None),
                    ("Otkazati termin 2 sata ranije.", None),
                    ("Otkazati termin bar 24 sata.", None),
                    ("Please cancel your appointment in advance.", None),
                    ("Please cancel your appointment ahead of time.", None),
                    ("Please cancel your appointment at least two days early.", None),
                    ("Please cancel your appointment beforehand.", None),
                    ("Please cancel your appointment prior to Wednesday.", None),
                    ("Please cancel your appointment no later than Wednesday.", None),
                    ("Please cancel your appointment not later than Wednesday.", None),
                    ("Please cancel your appointment one day ahead.", None),
                    ("Please cancel your appointment 2 hours before.", None),
                    ("Please cancel your appointment a day prior.", None),
                    # a deadline in a subordinate clause without a comma, with each conjunction (_PODREDNI): an
                    # imperative
                    ("Отменяю вашу запись на четверг в девять так как вы предупредили за сутки.", "OTKAZI"),
                    ("Отменяю вашу запись на четверг в девять потому что вы предупредили заранее.", "OTKAZI"),
                    ("Отменяю вашу запись на четверг в девять поскольку вы предупредили за сутки.", "OTKAZI"),
                    ("Otkazujem vaš termin u četvrtak u 9 pošto ste javili dan ranije.", "OTKAZI"),
                    ("Otkazujem vas termin u cetvrtak u 9 posto ste javili dan ranije.", "OTKAZI"),
                    ("I'll cancel your appointment on Thursday at 9:00 because you told us a day ahead.", "OTKAZI"),
                    # «as» is a conjunction only before a subject: «as soon as possible» does not separate a deadline
                    ("Please cancel your appointment as soon as possible at least a day before.", None),
                    # a negation inside a deadline phrase does not cancel the rule of a neighbouring part with an
                    # imperative; «5 sati ranije» is a deadline
                    ("Let's cancel your appointment on Thursday at 9:00, you need to cancel not later than a day before.", None),
                    ("Давайте отменим вашу запись на четверг в девять, отменять надо не позднее чем за сутки.", None),
                    ("Otkazati termin 5 sati ranije.", None),
                    # an imperative is the verb of the main clause of the part; a rule in the main clause with the verb
                    # in a subordinate one is not an imperative; the verb in the main clause with a reason in a
                    # subordinate one is
                    ("Please call at least 24 hours before since we only cancel appointments by phone.", None),
                    ("You need to call us a day ahead because we cancel appointments by phone only.", None),
                    ("Javite se dan ranije jer termine otkazujemo samo telefonom.", None),
                    ("Позвоните за сутки, потому что отменяем записи только по телефону.", None),
                    ("I'll cancel your appointment on Thursday at 9:00 because the doctor is away.", "OTKAZI"),
                    ("Otkazujem vaš termin u četvrtak u 9 jer je doktor odsutan.", "OTKAZI"),
                    # a negation and «или» count only in the main clause with the verb: in a subordinate reason clause
                    # they do not cancel the imperative, in the main clause they do
                    ("I'll cancel your appointment on Thursday at 9:00 because we have no free doctor.", "OTKAZI"),
                    ("Otkazujem vaš termin u četvrtak u 9 jer doktor nije tu.", "OTKAZI"),
                    ("Отменяю вашу запись на четверг в девять потому что доктора не будет.", "OTKAZI"),
                    ("I'll move your appointment to Friday at 15:30 since the doctor is away on Thursday or Wednesday.",
                     "POMERI"),
                    ("Ne otkazujemo vaš termin u četvrtak u 9 jer je doktor tu.", None),
                    # a general object: bookings in general are a rule; the caller's own with a window are an imperative
                    ("Записи мы отменяем только по телефону.", None),
                    ("Переносим записи только по телефону.", None),
                    ("We only cancel appointments by phone.", None),
                    ("We only cancel bookings by phone.", None),
                    ("Termine otkazujemo samo telefonom.", None),
                    ("Termini se otkazuju samo telefonom.", None),
                    ("Отменяю записи на четверг в 9:00.", None),
                    ("Отменяю ваши записи.", None),
                    ("Отменяю ваши записи на четверг в 9:00.", "OTKAZI"),
                    ("I'll cancel your appointments on Thursday at 9:00.", "OTKAZI"),
                    ("Otkazujem vaše termine u četvrtak u 9.", "OTKAZI"),
                    # «переносить»; a possibility counts only in the main clause and before it
                    ("Переношу вашу запись на пятницу в 15:30, переносить нужно заранее.", None),
                    ("Переносить запись нужно за сутки.", None),
                    ("Otkazujem vaš termin u četvrtak u 9 pošto doktor ne može da dođe.", "OTKAZI"),
                    ("I'll cancel your appointment on Thursday at 9:00 since you can't come.", "OTKAZI"),
                    ("Можно отменить вашу запись на четверг в девять, потому что доктора не будет?", None),
                    ("We won't cancel your appointment on Thursday at 9:00 because the doctor is in.", None),
                    ("Отменяем или переносим вашу запись на четверг в девять, потому что доктора не будет?", None),
                    # «otkazuje/otkazuju» is a cancel verb: a rule with it is a rule
                    ("Otkazujem vaš termin u četvrtak u 9, termini se otkazuju dan ranije.", None),
                    ("Otkazujem vaš termin u četvrtak u 9, termin se otkazuje dan ranije.", None),
                    ("Klinika otkazuje vaš termin u četvrtak u 9.", "OTKAZI"),
                    # the purpose «so to move» is a rule; «postpone» is not an action verb: a part without one has no
                    # action
                    ("Moves must be made at least 24 hours ahead, so to move your appointment on Thursday at 9:00 call us.", None),
                    ("To postpone your appointment on Thursday at 9:00 call us.", None),
                    ("Отменить запись.", "OTKAZI"), ("Otkazati termin.", "OTKAZI"),
                    ("Please cancel your appointment.", "OTKAZI")]:
        # with a live booking a «да» to a model phrase never changes the calendar, whatever imperative the phrase is (oc
        # is only the wording class of the phrase)
        ctx = await da_na(rec, zapis=True)
        proveri(f"first-person offer «{rec[:45]}...» (wording class {oc}): a «да» to model speech leaves the calendar unchanged",
                isto[0] and vid(ctx) != "IZVRSENO", f"{vid(ctx)} {isto[1]}")


def kes_bez_mreze():
    """A suite without network: a phrase that is not in the cache is silence and there is no ElevenLabs request. A copy
    without the cache directory would synthesize phrases over the network, and an HTTP 429 would abort the suite with
    no result."""
    import tempfile
    import urllib.request
    from receptionist import phrase_cache
    zvano = []
    stari_dir, stari_open = phrase_cache.DIR, urllib.request.urlopen
    with tempfile.TemporaryDirectory() as d:
        phrase_cache.DIR = d
        urllib.request.urlopen = lambda *a, **k: zvano.append(a) or (_ for _ in ()).throw(OSError("network disabled in the test"))
        try:
            try:
                zvuk = phrase_cache.get("termin_odbijen", jezik="ru")
            except OSError as e:
                zvuk = e
        finally:
            phrase_cache.DIR, urllib.request.urlopen = stari_dir, stari_open
    proveri("cache without network: a phrase missing from the cache is silence, no request is made", zvuk == b"\xff" * 160 and not zvano, f"{zvuk!r:.60} {zvano}")


async def broj_kodom():
    """The caller's number is read by the code digit by digit in the call language (agent.broj_recima) and the brain
    repeats it verbatim (line BROJ_IZ_GOVORA); when the brain names a different number, the read-back uses the number
    from the code, not «повторите номер». A brain that groups digits into numbers («сто шестьдесят три») would make a
    caller who dictated correctly hear a request to repeat."""
    from receptionist import agent, policy
    for jezik, oc in [("ru", "плюс три восемь один, шесть ноль, пять пять пять, ноль один шесть три"),
                      ("sr", "plus tri osam jedan, šest nula, pet pet pet, nula jedan šest tri"),
                      ("en", "plus three eight one, six zero, five five five, zero one six three")]:
        rec = agent.broj_recima("381605550163", jezik)
        proveri(f"number digit by digit ({jezik})", rec == oc and policy.telefoni_kako_receni(rec) == ["381605550163"], rec)
    proveri("number without the country code, digit by digit", agent.broj_recima("0642223344", "ru") == "ноль шесть четыре, два два два, "
            "три три четыре четыре", agent.broj_recima("0642223344", "ru"))
    zlo = ("Николай Белов, номер плюс три восемь один, шесть ноль, пятьсот пятьдесят пять, сто шестьдесят "
           "три. Всё верно?")

    async def hod(rekao, tel, mozak):
        p = poziv_ceo("K9P", LazniMozak([mozak]))
        p.jezik, p.tel = "ru", tel
        p.history = [{"role": "user", "content": "Меня зовут Николай Белов."}, {"role": "assistant", "content": "Ваш номер?"}]
        await p._odgovor(agent.Odgovor(1, rekao))
        return p, " ".join(t for t, _ in tekstovi(p.g)).strip(), [kw for e, kw in p.dogadjaji if e == "razrez"]
    sverka = "Ваш номер: плюс три восемь один, шесть ноль, пять пять пять, ноль один шесть три. Верно?"
    p, glas, raz = await hod("Плюс три восемь один, шестьдесят, пятьсот пятьдесят пять, ноль один, шестьдесят три.", None, zlo)
    proveri("the brain gets the number read digit by digit and as digits for the tag",
            "«плюс три восемь один, шесть ноль, пять пять пять, ноль один шесть три»; u oznaci: +381605550163."
            in (p.dvizhok.mozak.ctx or ""), (p.dvizhok.mozak.ctx or "")[-300:])
    proveri("the brain named another number: the read-back uses the caller's number, no «повторите» and no wrong number",
            glas == sverka and [r["fraza"] for r in raz] == ["sverka_broja"] and not p.zamene
            and p.history[-1] == {"role": "assistant", "content": sverka}, f"{glas!r} {raz} {p.zamene} {p.history[-1:]}")
    p, glas, raz = await hod("Да, звоню с этого номера.", "+381 60 555 0163", zlo)
    proveri("number only in caller ID: the read-back uses it", glas == sverka and not p.zamene, f"{glas!r} {p.zamene}")
    # a clean start of the reply entirely in one chunk (not yet sent to the voice) is spoken before the read-back
    p, glas, raz = await hod("Плюс три восемь один, шестьдесят, пятьсот пятьдесят пять, ноль один, шестьдесят три.", None,
                             "Спасибо, Николай Белов. " + zlo.split(", ", 1)[1])
    proveri("the clean start is spoken, then the read-back with the number", glas.split() == ("Спасибо, Николай Белов. " + sverka).split()
            and not p.zamene, f"{glas!r} {p.zamene}")
    # the caller corrected the number: the read-back uses the last dictated one
    p, glas, raz = await hod("Номер ноль шесть четыре, один один один, два два три три. Нет, простите: плюс три восемь один, "
                             "шестьдесят, пятьсот пятьдесят пять, ноль один, шестьдесят три.", None,
                             "Записала номер ноль шесть пять, один один один, два два три три. Всё верно?")
    proveri("two caller numbers: the read-back uses the last one", glas == sverka and not p.zamene, f"{glas!r} {p.zamene}")
    p, glas, raz = await hod("Плюс три восемь один, шестьдесят, пятьсот пятьдесят пять, ноль один, шестьдесят три.", None,
                             "Николай Белов, номер " + agent.broj_recima("381605550163", "ru") + ". Всё верно?")
    proveri("the brain repeated the code's reading: spoken without a read-back and without a replacement", not raz and not p.zamene and "ноль один шесть три"
            in glas, f"{glas!r} {raz} {p.zamene}")
    # the code has only a fragment of the number (8 digits; a full one needs TEL_MIN_CIFARA): the read-back does not
    # read the fragment, a request to repeat is spoken
    p, glas, raz = await hod("Номер ноль шесть ноль, пятьсот пятьдесят пять, пятьдесят.", None,
                             "Записала номер ноль шесть пять, один один один, два два три три. Всё верно?")
    proveri("the code has only a fragment of the number: a request to repeat, no read-back of a fragment", p.zamene == ["ponovi_broj"] and not raz,
            f"{glas!r} {raz} {p.zamene}")
    # one number dictated, caller ID is another (calling from someone else's phone): the read-back uses the dictated one
    p, glas, raz = await hod("Плюс три восемь один, шестьдесят, пятьсот пятьдесят пять, ноль один, шестьдесят три.",
                             "+381 63 555 0199", zlo)
    proveri("number dictated, caller ID differs: the read-back uses the dictated one", glas == sverka and not p.zamene,
            f"{glas!r} {p.zamene}")
    # the voice already has the fragment «Спасибо, », but the clean start «Спасибо, Николай Белов.» covers it: the read-
    # back follows without «Извините»
    rekao_br = ["Меня зовут Николай Белов.", "Плюс три восемь один, шестьдесят, пятьсот пятьдесят пять, ноль один, шестьдесят три."]
    g, p = glas_sa_lazom(), poziv_stub("K9P", rekao_br)
    p.jezik = "ru"
    zvuk = await tok(p, agent.Odgovor(3, "Да."), g, ["Спасибо, ", "Николай Белов. Номер плюс три восемь один, шесть ноль, "
                                                    "пятьсот пятьдесят пять, сто шестьдесят три."])
    proveri("a fragment inside the clean start: the read-back without «Извините»", not p.zamene and zvuk.split() == (
            "Спасибо, Николай Белов. " + sverka).split(), f"{zvuk!r} {p.zamene}")

    # a tag with a fragment or a foreign number while a number was dictated: the read-back uses the dictated one, not
    # «repeat the number» and not a refusal; with no number in the code, a request to repeat
    async def tag_hod(tel_tag, rekao, tel=None):
        p = poziv_ceo("K10P", LazniMozak([f"[ZAKAZI|Ana Petrović|{tel_tag}|četvrtak 9:00|dr Ilić|pregled] Zakazano, vidimo se."]))
        p.jezik, p.tel = "sr", tel
        p.history = [{"role": "user", "content": rekao},
                     {"role": "assistant", "content": "Ana Petrović, četvrtak u devet kod dr Ilića. Da li je tačno?"}]
        await p._odgovor(agent.Odgovor(3, "Da."))
        return p, " ".join(t for t, _ in tekstovi(p.g)).strip(), [kw["fraza"] for e, kw in p.dogadjaji if e == "razrez"]
    dikt = "Ana Petrović, broj nula šest četiri, jedan dva tri, četiri pet šest sedam, četvrtak u devet kod dr Ilića."
    sverka_sr = "Vaš broj je nula šest četiri, jedan dva tri, četiri pet šest sedam. Da li je tačno?"
    for tel_tag in ["+381 60", "064 123", "06412345", "0641112233"]:
        p, glas, raz = await tag_hod(tel_tag, dikt)
        proveri(f"tag with number {tel_tag!r} while a number was dictated: the read-back uses it, no booking", raz == ["sverka_broja"]
                and not p.zamene and glas == sverka_sr and not [z for z in p.kal.zakazani if z.ime == "Ana Petrović"]
                and p.history[-1] == {"role": "assistant", "content": sverka_sr}, f"{glas!r} {raz} {p.zamene}")
    p, glas, raz = await tag_hod("+381 60", "Ana Petrović, četvrtak u devet kod dr Ilića.", tel="+381 64 123 4567")
    proveri("tag with a fragment, number only in caller ID: the read-back uses it", raz == ["sverka_broja"] and not p.zamene
            and glas == "Vaš broj je plus tri osam jedan, šest četiri, jedan dva tri, četiri pet šest sedam. Da li je tačno?",
            f"{glas!r} {raz} {p.zamene}")
    p, glas, raz = await tag_hod("+381 60", "Ana Petrović, četvrtak u devet kod dr Ilića.")
    proveri("tag with a fragment, no number in the code: a request to repeat the number", p.zamene == ["ponovi_broj"] and not raz,
            f"{glas!r} {raz} {p.zamene}")

    # a «да» to a number read-back is not a read-back of the action: no booking is made
    p = poziv_ceo("K10P", LazniMozak([zlo.replace(" Всё верно?", " Какой день и время удобнее?")]))
    p.jezik, p.tel = "ru", None
    p.history = [{"role": "user", "content": "Здравствуйте, хочу к доктору Иличу на осмотр."},
                 {"role": "assistant", "content": "Как вас зовут и ваш номер?"}]
    await p._odgovor(agent.Odgovor(7, "Меня зовут Николай Белов. Номер плюс три восемь один, шестьдесят, пятьсот "
                                      "пятьдесят пять, ноль один, шестьдесят три."))
    proveri("turn with a number read-back is in the history", p.history[-1]["content"] == sverka, p.history[-1:])
    # the brain, ignoring the line, immediately sets a tag for a window the caller did not choose
    p.dvizhok.mozak = LazniMozak(["[ZAKAZI|Николай Белов|+381605550163|petak 18:00|Ilić|pregled] Готово, записала вас на "
                          "пятницу в шесть вечера."])
    await p._odgovor(agent.Odgovor(8, "Да."))
    ctx = p.dvizhok.mozak.ctx or ""
    # a «да» to the number read-back by the code is not a read-back of the action: nothing is executed, the brain gets
    # the general line (any tag waits for the full read-back by the code)
    proveri("a «да» to the number read-back: nothing is executed, the brain gets NISTA_NIJE_IZVRSENO",
            agent.NISTA_NIJE_IZVRSENO in ctx and not [e for e, _ in p.dogadjaji if e == "izvrsi_kod"] and not p.kal.moje,
            ctx[-400:])
    sverka_z = agent.sverka_oznake("[ZAKAZI|Николай Белов|+381605550163|petak 18:00|Ilić|pregled]", "ru", p.kal, p.tel)
    proveri("tag after a «да» to the number is not executed: the read-back of the whole booking is spoken, the tag waits for «да»",
            not p.kal.moje and p.history[-1]["content"] == sverka_z and p.ceka_potvrdu
            == "[ZAKAZI|Николай Белов|+381605550163|petak 18:00|Ilić|pregled]"
            and "записала" not in " ".join(t for t, _ in tekstovi(p.g)), f"{p.history[-1:]} {p.ceka_potvrdu} {p.kal.moje}")
    p.dvizhok.mozak = LazniMozak(["[ZAKAZI|Николай Белов|+381605550163|petak 18:00|Ilić|pregled] Готово, записала вас."])
    await p._odgovor(agent.Odgovor(9, "Да, всё верно."))
    proveri("a «да» to the read-back of the whole booking: the code executed the pending tag", "sistem sam izvršava [ZAKAZI|" in (p.dvizhok.mozak.ctx or "")
            and [z.okno for z in p.kal.moje] == ["petak 18:00"], f"{p.kal.moje}")


async def p5722():
    """Regression for a recorded call: (1) a booking tag in a turn that ends with the read-back «Всё верно?» was
    executed before the «да», and a repeat of the tag hit its own booking -> «подтвердить не могу» with a live booking;
    (2) a request to speak Russian; (3) the read-back twice after «да»; (4) a question about a visit
    is answered by the code."""
    from receptionist import agent, phrase_cache
    tag = "[ZAKAZI|Николай|0605550163|subota 10:00|Marković|pregled]"
    rekao = "Меня зовут Николай, номер 060 555 0163, суббота в десять к доктору Маркович."

    def ev(p, ime):
        return [kw for e, kw in p.dogadjaji if e == ime]
    # a tag in a turn that ends with a read-back is not executed and is cut from the history
    p = poziv_ceo("K9P", LazniMozak(["Да, спасибо, записываю. Николай, суббота в десять, доктор Маркович. Всё верно? ",
                                     tag]))
    await p._odgovor(agent.Odgovor(1, rekao))
    proveri("a tag in a turn with a read-back: not executed, event tag_pre_potvrde, the tag is not in the history",
            not ev(p, "akcija") and ev(p, "tag_pre_potvrde") and not p.kal.moje and tag not in p.history[-1]["content"]
            and not p.zamene, f"{p.dogadjaji[-3:]} {p.history[-1]}")
    # a «да» to the code's read-back: the code executes the tag, the brain gets the IZVRSENO line; a repeat of the tag
    # by the brain is not executed. A tag at the end of the reply after a model question (against PRAVILA: the tag goes
    # first): the model's speech has already gone to the voice before the tag and cannot be recalled; the last question
    # of the turn is the code's read-back, and a «да» executes only its tag
    proveri("a tag after the model's question: the last question of the turn is the code's read-back, the tag waits for its «да»",
            p.ceka_potvrdu == tag and p.sverka_koda == agent.sverka_oznake(tag, p.jezik, p.kal, p.tel)
            and p.history[-1]["content"].endswith(p.sverka_koda),
            f"{p.ceka_potvrdu} {p.history[-1]}")
    p.dvizhok.mozak = LazniMozak([tag + " Записала вас, ждём в субботу в десять."])
    await p._odgovor(agent.Odgovor(2, "Да, всё верно."))
    proveri("a «да» to the code's read-back: the brain gets the IZVRSENO line (not NISTA_NIJE_IZVRSENO), event izvrsi_kod",
            f"sistem sam izvršava {tag}" in (p.dvizhok.mozak.ctx or "") and agent.NISTA_NIJE_IZVRSENO not in (p.dvizhok.mozak.ctx or "")
            and ev(p, "izvrsi_kod"),
            str(p.dvizhok.mozak.ctx)[-200:])
    proveri("the pending tag is executed by the code after «да», the brain's repeat of the tag is not executed",
            [k["rezultat"] for k in ev(p, "akcija")] == ["zakazano:dr Marković subota 10:00"] and len(p.kal.moje) == 1
            and not p.zamene and [k["tag"] for k in ev(p, "tag_posle_izvrsenja")] == [tag], str(ev(p, "akcija")))
    # the same tag again: the same booking, not a refusal; no «подтвердить не могу» replacement
    p.dvizhok.mozak = LazniMozak([tag + " Да, вы записаны на субботу в десять."])
    await p._odgovor(agent.Odgovor(3, "Спасибо, а я точно записан?"))
    proveri("a repeat of the tag for the same booking: vec_zakazano, no second booking in the calendar, no replacement",
            [k["rezultat"] for k in ev(p, "akcija")][-1] == "vec_zakazano:dr Marković subota 10:00" and len(p.kal.moje) == 1
            and len(p.kal.zakazani) == len({id(z) for z in p.kal.zakazani}) and not p.zamene,
            f"{ev(p, 'akcija')} {p.zamene}")
    # a «да» to a model question about a booking already made in the call: the brain gets the hint VEC_ZAKAZANO
    p.history.append({"role": "assistant", "content": "Вы записаны на субботу в десять к доктору Маркович. Всё верно?"})
    p.dvizhok.mozak = LazniMozak(["Да, вы уже записаны на субботу в десять."])
    await p._odgovor(agent.Odgovor(4, "Да, всё верно."))
    proveri("a «да» to model speech about a made booking: NISTA_NIJE_IZVRSENO and the fact VEC_ZAKAZANO, event vec_zakazano",
            "VEĆ ZAKAZANO" in (p.dvizhok.mozak.ctx or "") and "subota 10:00 kod dr Marković" in (p.dvizhok.mozak.ctx or "")
            and agent.NISTA_NIJE_IZVRSENO in (p.dvizhok.mozak.ctx or "")
            and ev(p, "vec_zakazano") and not p.zamene, str(p.dvizhok.mozak.ctx)[-250:])
    # a different number in the same window is not a repeat: the window is taken
    rez = p.kal.izvrsi("[ZAKAZI|Ana|0641112233|subota 10:00|Marković|pregled]", probno=True)
    proveri("another number into a taken window: refusal", rez.startswith("odbijeno:nema_termina"), rez)
    # «Записала вас ... Всё верно?» with a tag: the booking statement is not spoken before «да», the pre_potvrde
    # question is spoken instead
    p = poziv_ceo("K9P", LazniMozak(["Записала вас на субботу в десять. ", "Всё верно? ", tag]))
    await p._odgovor(agent.Odgovor(1, rekao))
    u_glasu = " ".join(t for t, _ in tekstovi(p.g))
    proveri("«записала» before a read-back with a tag is not spoken, the pre_potvrde question is, no booking made",
            "Записала" not in u_glasu and (p.zamene == ["pre_potvrde"] or [k["fraza"] for k in ev(p, "razrez")] == ["pre_potvrde"])
            and not ev(p, "akcija") and not p.kal.moje, f"{u_glasu!r} {p.zamene} {ev(p, 'razrez')}")
    # a polite question like «Чем ещё могу помочь?» after «да» to the model's speech: the tag is not executed but waits,
    # and the code-built read-back is spoken instead of the speech (a «да» to the model's own question books nothing)
    p = poziv_ceo("K9P", LazniMozak([tag + " Записала вас на субботу в десять. Чем ещё могу помочь?"]))
    p.history = [{"role": "user", "content": rekao},
                 {"role": "assistant", "content": "Николай, суббота в десять, доктор Маркович. Всё верно?"}]
    await p._odgovor(agent.Odgovor(2, "Да, всё верно."))
    proveri("polite question after the booking line: the tag waits, the code read-back replaces the speech, no booking", not ev(p, "akcija")
            and not p.kal.moje and p.ceka_potvrdu == tag and p.history[-1]["content"] == p.sverka_koda,
            str(p.dogadjaji[-3:]))
    await da_sverci(p, 3, "Да.")
    proveri("polite question after the booking line: the booking is made on «да» to the code read-back", len(ev(p, "akcija")) == 1
            and len(p.kal.moje) == 1, str(p.dogadjaji[-3:]))
    for pitanje, odg, oc in [("Николай, суббота в десять. Всё верно?", "Да, всё верно.", True),
                             ("Николай, суббота в десять. Всё верно?", "Да, но номер другой.", False),
                             ("Николай, суббота в десять. Всё верно?", "Нет.", False),
                             ("Чем ещё могу помочь?", "Да.", False),
                             ("Subota u deset. Da li da vas zakažem?", "Da, može.", True)]:
        proveri("potvrdio: a «да» without a correction answers a confirmation question", agent.potvrdio(pitanje, odg) is oc,
                f"{pitanje} / {odg}")
    # a request to speak a language: the call language switches at once
    for t, j in [("А можеш ли да говориш по руски?", "ru"), ("Da li govorite engleski?", "en"),
                 ("Do you speak English?", "en"), ("Можно по-русски?", "ru")]:
        p = poziv_ceo("K9P", LazniMozak([]))
        agent.Poziv._jezik_hoda(p, t)
        proveri("language request: the call language switches at once", p.jezik == j and p.jezik_utvrdjen, f"{t} -> {p.jezik}")
    for t in ("Ruski jezik nije problem.", "Хочу записаться на осмотр.", "Zovem se Ana Ruski."):
        proveri("a language word without a request is not a request", agent.zahtev_jezika(t) is None, t)
    # kind C: call recording switched off mid-booking with a reply that has no booking question: the code asks it
    trazeno, vrati = _kes_lazni()
    try:
        poc = [{"role": "user", "content": "Хочу записаться на осмотр в субботу в десять."},
               {"role": "assistant", "content": "Суббота в десять свободна. Как вас зовут?"}]
        for odgovor, istorija, oc in [("[BEZ_SNIMANJA] Хорошо, разговор больше не записываю.", poc, True),
                                      ("[BEZ_SNIMANJA] Хорошо, не записываю. Диктуйте номер.", poc, False),
                                      ("[BEZ_SNIMANJA] Хорошо, не записываю. Записать вас на субботу?", poc, False),
                                      ("[BEZ_SNIMANJA] Хорошо, разговор больше не записываю.", [], False)]:
            p = poziv_ceo("K9P", LazniMozak([odgovor]))
            p.history, p.jezik, p.jezik_utvrdjen = list(istorija), "ru", True
            trazeno.clear()
            await p._odgovor(agent.Odgovor(1, "Нет-нет, не записывайте."))
            ima = bool(ev(p, "prijem_pitanje"))
            proveri("kind C: the code asks the booking question, only mid-booking and only when the reply has no question or data request",
                    ima is oc and (("prijem_pitanje", "ru") in trazeno) is oc
                    and (p.history[-1]["content"] == phrase_cache.tekst("prijem_pitanje", "ru")) is oc, f"{odgovor} {istorija!r:.30}")
    finally:
        vrati()


async def doctor_surname_checks():
    """The doctor in a question is a surname in the doctor's role (доктор/dr/doktor/kod/Doctor + surname), not a
    word of the name: a caller whose surname equals the doctor's («Анна Маркович» to dr Ilić, «Ana Ilić» to dr Marković,
    «John Markovic») must not hear the code read-back in a loop and stay unbooked. A name is the distinguishing word of
    another booking on the call (a family with a shared surname) and a name the caller said with a capital letter not
    at the start of a sentence (the correction «запишите мужа, Сергея Иванова»): the booking must not be made for
    someone the caller had not confirmed. With code-built confirmation the phrases here are invariant data: a «да» to
    the model's speech does not change the calendar, only a «да» to the code read-back built from the tag fields
    does."""
    from receptionist import agent

    def tag(ime, okno="četvrtak 9:00", lekar="dr Ilić"):
        return f"[ZAKAZI|{ime}|0641234567|{okno}|{lekar}|pregled]"

    async def tok_(jezik, koraci, istorija=()):
        """Caller turns (utterance, brain reply, assistant question replacing the spoken one or None) -> a call."""
        p = poziv_ceo("K10P", LazniMozak([]))
        p.jezik = jezik
        p.history = [{"role": "user", "content": "Zdravo."}, *istorija, {"role": "assistant", "content": "Ime i broj?"}]
        for k, (rekao, mozak, pitanje) in enumerate(koraci, 1):
            if pitanje is not None:
                p.history.append({"role": "assistant", "content": pitanje})
            p.dvizhok.mozak = LazniMozak([mozak])
            await p._odgovor(agent.Odgovor(k, rekao))
        return p

    async def model_pa_kod(p, t, opis):
        """code-built confirmation: a «да» to the model's question books nothing (the doctor and the name in its speech
        are no longer parsed); the brain tag waits, the code read-back built from its fields is spoken, and the booking
        is made with exactly the tag fields, only on a «да» to that read-back."""
        nema = not p.kal.moje
        await da_sverci(p, 8, "Da.", t + " OK.")
        ceka = p.ceka_potvrdu == t and p.history[-1]["content"] == p.sverka_koda
        await da_sverci(p, 9, "Da.")
        d = t.strip("[]").split("|")
        proveri(f"{opis}: «да» to the model's question: no booking; the tag waits for the code read-back, a «да» to it books exactly the tag",
                nema and ceka and [(z.ime, z.okno, z.lekar) for z in p.kal.moje] == [(d[1], d[3], d[4])], str(p.kal.moje))

    # caller's surname = the doctor's surname: the code read-back from the tag fields and the general-consent path
    # book on the first «да»
    for j, ime, okno, lekar, dikt, da in [
            ("ru", "Анна Маркович", "četvrtak 9:00", "dr Ilić", "Анна Маркович, номер 064 123 4567.", "Да, всё верно."),
            ("sr", "Ana Ilić", "četvrtak 10:30", "dr Marković", "Ana Ilić, broj 064 123 4567.", "Da, tačno."),
            ("sr", "Marko Ilić", "četvrtak 10:30", "dr Marković", "Marko Ilić, broj 064 123 4567.", "Da, tačno."),
            ("en", "John Markovic", "četvrtak 9:00", "dr Ilić", "John Markovic, my number is 064 123 4567.", "Yes, correct.")]:
        t = tag(ime, okno, lekar)
        p = await tok_(j, [(dikt, t + " OK.", None), (da, "OK.", None)])
        proveri(f"caller {ime} to {lekar}, «да» to the code read-back -> booking",
                [(z.ime, z.okno, z.lekar) for z in p.kal.moje] == [(ime, okno, lekar)], f"{p.kal.moje} {p.history[-3:]}")
    p = await tok_("ru", [("Анна Маркович, номер 064 123 4567.", "Хорошо.", None),
                          ("Да.", tag("Анна Маркович") + " Записала.", "Анна Маркович, четверг в 9:00, доктор Илич. Всё верно?")])
    ceka = p.ceka_potvrdu == tag("Анна Маркович") and not p.kal.moje
    await da_sverci(p, 9, "Да.")
    proveri("general consent: the tag waits for the code read-back, the booking is made on «да» to it",
            ceka and len(p.kal.moje) == 1, str(p.kal.moje))
    # the other side: a doctor in the doctor's role is a doctor even when the caller's surname is the same
    for j, pitanje in [("ru", "Анна Маркович, четверг в 9:00, доктор Маркович. Всё верно?"),
                       ("sr", "Ana Marković, četvrtak u 9, kod doktorke Marković. Da li je tačno?"),
                       ("sr", "Ana Marković, četvrtak u 9, kod Markovića. Da li je tačno?"),
                       ("sr", "Upisujem: Ana Marković, četvrtak u 9, dr Marković. Da li je tačno?"),
                       ("en", "Booking: Ana Marković, Thursday, 9:00, Doctor Markovic. Is everything correct?"),
                       # a booking preposition before the doctor's surname without «доктор» is a doctor role too
                       ("ru", "Анна Маркович, четверг в 9:00, к Марковичу. Верно?"),
                       ("ru", "Анна Маркович, четверг в 9:00, у Марковича. Всё верно?"),
                       ("en", "Booking: Ana Marković, Thursday, 9:00, with Markovic. Correct?"),
                       ("en", "Booking: Ana Marković, Thursday at 9:00 to see Markovic. Correct?")]:
        p = await tok_(j, [({"ru": "Анна Маркович"}.get(j, "Ana Marković") + ", 064 123 4567.",
                            tag({"ru": "Анна Маркович"}.get(j, "Ana Marković")) + " OK.", None), ("Да.", "OK.", pitanje)])
        await model_pa_kod(p, tag({"ru": "Анна Маркович"}.get(j, "Ana Marković")),
                           f"«{pitanje[:40]}...» with a dr Ilić tag: no booking from the model's question")
    # the other side: caller Marković, the tag doctor given as a booking preposition without «доктор»: booked
    for j, ime, pitanje in [("ru", "Анна Маркович", "Анна Маркович, четверг в 9:00, к Иличу. Верно?"),
                            ("en", "John Markovic", "Booking: John Markovic, Thursday, 9:00, with Ilic. Correct?"),
                            ("sr", "Ana Marković", "Ana Marković, četvrtak u 9, kod Ilića. Da li je tačno?")]:
        p = await tok_(j, [(f"{ime}, 064 123 4567.", tag(ime) + " OK.", None), ("Да.", "OK.", pitanje)])
        await model_pa_kod(p, tag(ime), f"caller {ime}, «{pitanje[-30:]}» with a dr Ilić tag: booked after the read-back")
    # a doctor's surname outside a role (an address) is not a doctor
    p = await tok_("sr", [("Nikolaj Belov, 064 123 4567.", tag("Nikolaj Belov") + " OK.", None),
                          ("Da.", "OK.", "Nikolaj Belov, četvrtak u 9, dr Ilić, ordinacija je u ulici Markovićeva 5. Tačno?")])
    await model_pa_kod(p, tag("Nikolaj Belov"), "the second doctor's surname inside an address is not a doctor")
    # the doctor's surname within two words after the role (the doctor's first name in between, as in the profile
    # «dr Jelena Marković»), the role «lekar» and Serbian Cyrillic («код др»), and a doctor's surname without a role
    # when it is absent from the tag name, all name a doctor; with a dr Ilić tag such questions must not book Ilić
    ime_j = {"ru": "Анна Петрова", "sr": "Ana Petrović", "en": "Ann Peters", "sc": "Ана Петровић"}
    for j, pitanje, zapis in [
            ("sr", "Ana Petrović, četvrtak u 9, kod dr Jelene Marković. Da li je tačno?", False),
            ("ru", "Анна Петрова, четверг в 9:00, доктор Елена Маркович. Верно?", False),
            ("en", "Ann Peters, Thursday at 9:00 with Doctor Jelena Markovic. Correct?", False),
            ("sc", "Ана Петровић, четвртак у 9, код др Марковића. Да ли је тачно?", False),
            ("sr", "Ana Petrović, četvrtak u 9, kod lekara Markovića. Da li je tačno?", False),
            ("sc", "Ана Петровић, четвртак у 9, код лекара Марковића. Да ли је тачно?", False),
            ("ru", "Анна Петрова, четверг 9:00, Маркович. Верно?", False),
            ("sr", "Ana Petrović, četvrtak u 9, Marković. Da li je tačno?", False),
            ("en", "Ann Peters, Thursday at 9:00, Markovic. Correct?", False),
            ("sr", "Ana Petrović, četvrtak u 9, termin Markovića. Da li je tačno?", False),
            # the other side: the tag doctor in the same forms books on the first «да»
            ("sr", "Ana Petrović, četvrtak u 9, kod dr Nikole Ilića. Da li je tačno?", True),
            ("ru", "Анна Петрова, четверг в 9:00, доктор Никола Илич. Верно?", True),
            ("en", "Ann Peters, Thursday at 9:00 with Doctor Nikola Ilic. Correct?", True),
            ("sc", "Ана Петровић, четвртак у 9, код др Илића. Да ли је тачно?", True),
            ("sc", "Ана Петровић, четвртак у 9, код лекара Илића. Да ли је тачно?", True),
            ("sr", "Ana Petrović, četvrtak u 9, kod lekara Ilića. Da li je tačno?", True),
            ("ru", "Анна Петрова, четверг 9:00, Илич. Верно?", True)]:
        ime = ime_j[j]
        p = await tok_({"sc": "sr"}.get(j, j), [(f"{ime}, 064 123 4567.", tag(ime) + " OK.", None), ("Да.", "OK.", pitanje)])
        await model_pa_kod(p, tag(ime), f"«{pitanje[:45]}...» with a dr Ilić tag (the question names "
                                        f"{'the tag doctor' if zapis else 'another doctor'})")
    # the doctor's first name in the model's question is not parsed (the profile name list is gone); the phrases stay
    # as data: a «да» to them books nothing, the booking is made only on «да» to the code read-back «..., доктор Илич»
    for j, ime, pitanje, zapis in [
            ("sr", "Ana Petrović", "Ana Petrović, četvrtak u 9, kod dr Jelene. Da li je tačno?", False),
            ("ru", "Анна Петрова", "Анна Петрова, четверг в 9:00, к доктору Елене. Верно?", False),
            ("sr", "Ана Петровић", "Ана Петровић, четвртак у 9, код др Јелене. Да ли је тачно?", False),
            ("en", "Ann Peters", "Ann Peters, Thursday at 9:00 with Doctor Jelena. Correct?", False),
            ("sr", "Ana Petrović", "Ana Petrović, četvrtak u 9, kod dr Markovićeve. Da li je tačno?", False),
            ("sr", "Jelena Petrović", "Jelena Petrović, četvrtak u 9, kod dr Jelene. Da li je tačno?", False),
            # the other side: the tag doctor's first name; the caller's first name equal to another doctor's name
            # without a role is not a doctor; «kod» + a word with a name root and a long ending is not a doctor
            ("sr", "Ana Petrović", "Ana Petrović, četvrtak u 9, kod dr Nikole. Da li je tačno?", True),
            ("ru", "Анна Петрова", "Анна Петрова, четверг в 9:00, к доктору Николе. Верно?", True),
            ("sr", "Ана Петровић", "Ана Петровић, четвртак у 9, код др Николе. Да ли је тачно?", True),
            ("en", "Ann Peters", "Ann Peters, Thursday at 9:00 with Doctor Nikola. Correct?", True),
            ("sr", "Jelena Petrović", "Jelena Petrović, četvrtak u 9, kod dr Ilića. Da li je tačno?", True),
            ("ru", "Елена Петрова", "Елена Петрова, четверг в 9:00, доктор Илич. Верно?", True),
            ("sr", "Ana Petrović", "Ana Petrović, četvrtak u 9, dr Ilić, adresa kod Jelenkovića 5. Da li je tačno?", True)]:
        p = await tok_(j, [(f"{ime}, 064 123 4567.", tag(ime) + " OK.", None), ("Да.", "OK.", pitanje)])
        await model_pa_kod(p, tag(ime), f"caller {ime}, «{pitanje[-40:]}» with a dr Ilić tag (the question names "
                                        f"{'the tag doctor' if zapis else 'another doctor'})")
    # a doctor's surname in the tag name is a doctor only in a role: the role window is two words, Cyrillic and «lekar»
    # count as a role
    for j, ime, pitanje, zapis in [
            ("sr", "Ana Marković", "Ana Marković, četvrtak u 9, kod dr Jelene Marković. Da li je tačno?", False),
            ("ru", "Анна Маркович", "Анна Маркович, четверг в 9:00, доктор Елена Маркович. Верно?", False),
            ("sr", "Ана Марковић", "Ана Марковић, четвртак у 9, код др Марковића. Да ли је тачно?", False),
            ("sr", "Ana Marković", "Ana Marković, četvrtak u 9, lekar Marković. Da li je tačno?", False),
            ("sr", "Ana Marković", "Ana Marković, četvrtak u 9, kod dr Nikole Ilića. Da li je tačno?", True),
            ("sr", "Ана Марковић", "Ана Марковић, четвртак у 9, код др Илића. Да ли је тачно?", True)]:
        p = await tok_(j, [(f"{ime}, 064 123 4567.", tag(ime) + " OK.", None), ("Да.", "OK.", pitanje)])
        await model_pa_kod(p, tag(ime), f"caller {ime}, «{pitanje[-40:]}» with a dr Ilić tag (the question names "
                                        f"{'the tag doctor' if zapis else 'another doctor'})")
    # a doctor's surname in the tag name is a doctor only in a role: caller Marković with the full name of the tag
    # doctor is booked
    p = await tok_("ru", [("Анна Маркович, 064 123 4567.", tag("Анна Маркович") + " OK.", None),
                          ("Да.", "OK.", "Анна Маркович, четверг в 9:00, доктор Никола Илич. Верно?")])
    await model_pa_kod(p, tag("Анна Маркович"), "caller Marković, «доктор Никола Илич» (the full name of the tag doctor)")
    # a polite capitalised «Vas»/«Вас» is not a name (it must not add a code read-back to every booking); the name
    # «Vasa» is a name
    for j, dikt, pitanje, zapis in [
            ("sr", "Ana Petrović, 064 123 4567, molim vas.", "Upisujem Vas: Ana Petrović, četvrtak u 9, dr Ilić. Da li je tačno?",
             True),
            ("ru", "Анна Петрова, 064 123 4567, запишите вас ко мне.", "Записываю Вас: Анна Петрова, четверг в 9:00, доктор "
             "Илич. Верно?", True),
            ("sr", "Ana Petrović, 064 123 4567, i moj muž Vasa.", "Upisujem: Ana Petrović i Vasa, četvrtak u 9, dr Ilić. Tačno?",
             False)]:
        ime = ime_j[j]
        p = await tok_(j, [(dikt, tag(ime) + " OK.", None), ("Да.", "OK.", pitanje)])
        await model_pa_kod(p, tag(ime), f"«{pitanje[:40]}...» (expected: {'booking' if zapis else 'no booking'})")

    # boundary: a capitalised caller word that is not a name (a street) gives one extra code read-back from the tag
    # fields, not a loop
    t = tag("Ana Petrović")
    p = await tok_("sr", [("Ana Petrović, 064 123 4567, živim u ulici Kneza Miloša.", t + " OK.", None),
                          ("Da.", t + " OK.", "Ana Petrović, četvrtak u 9, dr Ilić, Kneza Miloša. Tačno?")])
    prvi = list(p.kal.moje)
    sverka = p.history[-1]["content"]
    p.dvizhok.mozak = LazniMozak(["Hvala."])
    await p._odgovor(agent.Odgovor(9, "Da."))
    proveri("boundary: a capitalised street word: no booking, the code read-back is spoken, a «да» to it books",
            not prvi and sverka.startswith("Upisujem: Ana Petrović") and len(p.kal.moje) == 1, f"{prvi} {sverka} {p.kal.moje}")
    # a family with a shared surname: the distinguishing word of another booking
    for pitanje, oc in [("Записываю: Мария Белова, четверг, 9:00, доктор Илич. Всё верно?", False),
                        ("Записываю: Николай Белов, четверг, 9:00, доктор Илич. Всё верно?", True)]:
        p = await tok_("ru", [("Мария Белова, номер 064 123 4567, пятница пятнадцать тридцать.",
                               tag("Мария Белова", "petak 15:30") + " Записала.", None),
                              ("Да.", "Готово.", None),
                              ("Теперь меня, Николай Белов, четверг в девять.", tag("Николай Белов") + " Записала.",
                               None),
                              ("Да.", "Готово.", pitanje)])
        # Maria is booked by a «да» to the code read-back; the model question after Nikolay's read-back is last, a «да»
        # to it books nothing
        proveri(f"family: model question «{pitanje[12:30]}» after the code read-back of Nikolay's tag (it names "
                f"{'Nikolay' if oc else 'Maria'}): Nikolay is not booked, Maria is booked",
                [z.ime for z in p.kal.moje] == ["Мария Белова"], str(p.kal.moje))
    # a correction of whom the booking is for: a name the caller said that is not from the tag (ru/sr/en), and the
    # other side
    for j, prvo, ispravka, pitanje, oc in [
            ("ru", "Анна Петрова", "Ой, нет, запишите не меня, а мужа, Сергея Иванова.",
             "Сергей Иванов, четверг в 9:00, доктор Илич. Всё верно?", []),
            ("ru", "Анна Петрова", "Ой, нет, запишите не меня, а мужа, Сергея Иванова.",
             "Записываю: Анна Петрова, четверг, 9:00, доктор Илич. Всё верно?", ["Анна Петрова"]),
            ("sr", "Milica Jovanović", "Ne, izvinite, upišite Nikolaja Belova.",
             "Upisujem: Nikolaj Belov, četvrtak u 9, dr Ilić. Da li je tačno?", []),
            ("sr", "Milica Jovanović", "Ne, izvinite, upišite Nikolaja Belova.",
             "Upisujem: Milica Jovanović, četvrtak u 9, dr Ilić. Da li je tačno?", ["Milica Jovanović"]),
            ("en", "John Smith", "Sorry, not me, please book my wife, Mary Brown.",
             "Booking: Mary Brown, Thursday, 9:00, Doctor Ilić. Is everything correct?", []),
            ("en", "John Smith", "Sorry, not me, please book my wife, Mary Brown.",
             "Booking: John Smith, Thursday, 9:00, Doctor Ilić. Is everything correct?", ["John Smith"]),
            # a month, a day, a doctor and a role word with a capital, a lowercase caller word, and a caller word at the
            # start of a sentence are not names
            ("en", "John Smith", "Perfect, I'm free on Thursday in December, with Doctor Ilić.",
             "Perfect. Booking: John Smith, Thursday, 9:00, Doctor Ilić, you are free in December. Is everything correct?",
             ["John Smith"])]:
        p = await tok_(j, [(f"{prvo}, 064 123 4567.", tag(prvo) + " OK.", None), (ispravka, tag(prvo) + " OK.", None),
                           ("Da." if j != "en" else "Yes.", tag(prvo) + " OK.", pitanje)])
        # a «да» to the model's question books nothing; the code read-back with the TAG name ({prvo}) is spoken, so the
        # caller hears whom the booking is for and can correct it
        sv = agent.sverka_oznake(tag(prvo), j, p.kal, None)
        proveri(f"correction ({j}): «{pitanje[:38]}...» (the question lists {oc or 'nobody'}): no booking, the read-back is spoken "
                f"with the tag name {prvo}", not p.kal.moje and p.history[-1]["content"] == sv
                and sv.split(": ")[1].startswith(prvo), f"{p.kal.moje} {p.history[-1]}")


async def pending_tag_fields_checks():
    """A «да» to a read-back executes the tag only if every tag field named by the question (window, number,
    doctor, name) is the tag's own. Otherwise «..., четверг в 9:00, доктор Маркович. Всё верно?» - «Да.» with a
    pending dr Ilić tag would book Ilić, and the same brain tag would pass after a general consent. With code-built confirmation the phrases here are invariant data: a «да» to the model's speech does not
    change the calendar, only a «да» to the code read-back built from the tag fields does."""
    from receptionist import agent

    tag = "[ZAKAZI|Николай Белов|0641234567|četvrtak 9:00|dr Ilić|pregled]"
    dikt = "Николай Белов, мой номер ноль шесть четыре, один два три, четыре пять шесть семь."
    anna = "[ZAKAZI|Анна Петрова|0641234567|petak 15:30|dr Ilić|pregled]"

    def ev(p, ime):
        return [kw for e, kw in p.dogadjaji if e == ime]

    async def da_na(pitanje, mozak, ceka=True, istorija=()):
        """The caller dictated the data, the brain set a tag (it waits for the read-back if ceka), then the assistant
        asked pitanje and the caller answered «Да.»; the brain reply of that turn is mozak."""
        p = poziv_ceo("K10P", LazniMozak([(tag + " " if ceka else "") + "Записала вас."]))
        p.jezik = "ru"
        p.history = [{"role": "user", "content": "Здравствуйте, хочу к доктору Иличу на осмотр."}, *istorija,
                     {"role": "assistant", "content": "Как вас зовут и ваш номер?"}]
        await p._odgovor(agent.Odgovor(1, dikt))
        p.history[-1] = {"role": "assistant", "content": pitanje}
        p.dvizhok.mozak = LazniMozak([mozak])
        await p._odgovor(agent.Odgovor(2, "Да."))
        return p

    zapis = [("četvrtak 9:00", "0641234567", "dr Ilić")]
    for opis, pitanje, ceka, ist, oc in [
            ("pending tag, the question named another doctor", "Николай Белов, четверг в 9:00, доктор Маркович. "
             "Прежде чем записать, уточню: всё верно?", True, (), []),
            ("pending tag, the question named two doctors", "Николай Белов, четверг в 9:00, не доктор Маркович, а доктор "
             "Илич. Всё верно?", True, (), []),
            ("pending tag, the question named the name of another booking of the call", "Записываю: Анна Петрова, четверг, 9:00, доктор "
             "Илич. Всё верно?", True, ({"role": "assistant", "content": anna + " Записала Анну."},), []),
            ("no pending tag: a general consent, the brain tag with another doctor", "Николай Белов, четверг в 9:00, "
             "доктор Маркович. Всё верно?", False, (), []),
            # the other side: the named fields are the tag's own, or the question named none
            ("pending tag, the tag doctor in another case", "Николай Белов, четверг в 9:00, к доктору Иличу. Всё верно?",
             True, (), zapis),
            ("pending tag, a question without a doctor and a name", "Записываю: четверг, 9:00, телефон 064 123 4567. Всё верно?", True,
             (), zapis),
            ("pending tag, the tag name next to another booking of the call", "Записываю: Николай Белов, четверг, 9:00, доктор "
             "Илич. Всё верно?", True, ({"role": "assistant", "content": anna + " Записала Анну."},), zapis),
            ("no pending tag: a general consent, the brain tag with the doctor of the question", "Николай Белов, четверг в 9:00, "
             "доктор Илич. Всё верно?", False, (), zapis),
            # a second booking of the same caller: his name in an earlier history tag is not the name of another booking
            ("pending tag, the tag name is also in an earlier booking of the call", "Записываю: Николай Белов, четверг, 9:00, доктор "
             "Илич. Всё верно?", True, ({"role": "assistant", "content": tag.replace("četvrtak 9:00", "petak 15:30") +
                                         " Записала."},), zapis)]:
        # code-built confirmation: the doctor and the name in the model's question are no longer parsed
        # (_polja_u_pitanju, nazvani_lekari, _drugo_ime are removed). A «да» to the model's question never books ({oc}
        # is only what the question names), the brain tag waits, the code read-back from its fields
        # («..., доктор Илич») is spoken, and the booking with Ilić is made only on a «да» to it
        p = await da_na(pitanje, tag + " Записала.", ceka, ist)
        sv = agent.sverka_oznake(tag, "ru", p.kal, None)
        proveri(f"case {opis} (the question names {'the tag fields' if oc else 'a foreign field'}): a «да» to the model's question books nothing, "
                f"the code read-back from the tag fields is spoken", not p.kal.moje and p.ceka_potvrdu == tag
                and p.history[-1]["content"] == sv, f"{p.kal.moje} {p.ceka_potvrdu} {p.history[-1]}")
        await da_sverci(p, 3)
        proveri(f"case {opis}: a «да» to the code read-back books exactly the tag fields",
                [(z.okno, z.tel, z.lekar) for z in p.kal.moje] == zapis, f"{p.kal.moje} {ev(p, 'izvrsi_kod')}")
    # cancelling one's own booking: a question with another doctor is not a read-back of the pending cancellation, one
    # with its doctor is
    for opis, lekar, ostaje in [("another doctor", "доктор Маркович", True), ("the booking doctor", "доктор Илич", False)]:
        p = poziv_ceo("K10P", LazniMozak([tag + " Записала."]))
        p.jezik = "ru"
        await zapis_potvrdom(p, dikt)
        p.ceka_potvrdu = "[OTKAZI|četvrtak 9:00]"
        p.history.append({"role": "assistant", "content": f"Отменяю вашу запись: четверг, 9:00, {lekar}. Всё верно?"})
        p.dvizhok.mozak = LazniMozak(["Хорошо."])
        n_izv = len(ev(p, "izvrsi_kod"))
        await p._odgovor(agent.Odgovor(3, "Да."))
        # the doctor in the model's question no longer decides ({ostaje}): a «да» to the model's speech never cancels
        proveri(f"pending cancellation without a code read-back, the model question named {opis} (it implies "
                f"{'the booking stays' if ostaje else 'cancellation'}): the booking stays", len(p.kal.moje) == 1
                and len(ev(p, "izvrsi_kod")) == n_izv, f"{p.kal.moje} {ev(p, 'izvrsi_kod')}")
        await da_sverci(p, 4, "Да, отмените.", "[OTKAZI|četvrtak 9:00] Отменила.")
        await da_sverci(p, 5)
        proveri(f"case {opis}: cancellation only on a «да» to the code read-back «..., доктор Илич»",
                not p.kal.moje and ev(p, "izvrsi_kod")[-1]["tag"] == "[OTKAZI|četvrtak 9:00]", f"{p.kal.moje}")
    # a doctor's surname without a role is a doctor if it is not in the booking name; caller Marković cancels her own
    # booking with Ilić: her surname in the question does not count as a doctor (the name of her own booking,
    # Kalendar._svoj), a role does
    tag_m = "[ZAKAZI|Анна Маркович|0641234567|četvrtak 9:00|dr Ilić|pregled]"
    for pitanje, ostaje in [("Анна Маркович, отменяю вашу запись: четверг, 9:00, доктор Илич. Всё верно?", False),
                            ("Анна Маркович, отменяю вашу запись: четверг, 9:00, доктор Маркович. Всё верно?", True),
                            ("Анна Маркович, отменяю вашу запись: четверг, 9:00, Илич. Всё верно?", False)]:
        p = poziv_ceo("K10P", LazniMozak([tag_m + " Записала."]))
        p.jezik = "ru"
        await zapis_potvrdom(p, "Анна Маркович, мой номер ноль шесть четыре, один два три, четыре пять шесть семь.")
        p.ceka_potvrdu = "[OTKAZI|četvrtak 9:00]"
        p.history.append({"role": "assistant", "content": pitanje})
        p.dvizhok.mozak = LazniMozak(["Хорошо."])
        n_izv = len(ev(p, "izvrsi_kod"))
        await p._odgovor(agent.Odgovor(3, "Да."))
        proveri(f"cancellation by caller Marković, «{pitanje[-35:]}» (the question implies "
                f"{'the booking stays' if ostaje else 'cancellation'}): a «да» to model speech, the booking stays",
                len(p.kal.moje) == 1 and len(ev(p, "izvrsi_kod")) == n_izv, f"{p.kal.moje} {ev(p, 'izvrsi_kod')}")


async def readback_from_pending_tag_checks():
    """A «да» to a read-back built from the fields of the pending tag (ceka_potvrdu): the code executes the booking
    with exactly that tag when the spoken turn is committed; a brain tag of the same turn with other fields is not
    executed (tag_posle_izvrsenja), and when the tag is not repeated the booking still exists. This guards against
    executing whatever the brain sets after the «да»: a booking on the caller ID, on Friday instead of the confirmed
    Thursday, or no booking at all with «передам коллеге» spoken. A «да» to a question without a booking window
    (the number in the brain's words, «Вы Николай, верно?») is not consent to a booking, the tag of the turn waits for
    the read-back; «Номер верный.» likewise. After a «да» to a number, POMERI/OTKAZI wait too. Phone grouping of
    «+381 0 64» is covered as well."""
    from receptionist import agent

    class Ws:
        async def send(self, x):
            pass
    tag = "[ZAKAZI|Николай Белов|0641234567|četvrtak 9:00|dr Ilić|pregled]"
    sverka = agent.sverka_oznake(tag, "ru", None, None)  # the number digit by digit in words, in the call language
    dikt = "Николай Белов, мой номер ноль шесть четыре, один два три, четыре пять шесть семь."

    def ev(p, ime):
        return [kw for e, kw in p.dogadjaji if e == ime]

    async def ceka(tel=None):
        """A turn with a booking tag and no «да» to a question with a window: the tag waits, the read-back from its fields is spoken."""
        p = poziv_ceo("K10P", LazniMozak([tag + " Записала вас."]))
        p.jezik, p.tel = "ru", tel
        p.history = [{"role": "user", "content": "Здравствуйте, хочу к доктору Иличу на осмотр."},
                     {"role": "assistant", "content": "Как вас зовут и ваш номер?"}]
        await p._odgovor(agent.Odgovor(1, dikt))
        return p

    p = await ceka()
    proveri("a tag without a «да» to a question with a window waits, the read-back from its fields is spoken", p.ceka_potvrdu == tag
            and p.history[-1]["content"] == sverka and not p.kal.moje, f"{p.ceka_potvrdu} {p.history[-1]}")
    for opis, tel, mozak in [
            ("after the «да» the brain sets a tag with the caller ID", "+381 63 555 0199",
             "[ZAKAZI|Николай Белов|+381635550199|četvrtak 9:00|dr Ilić|pregled] Записала."),
            ("after the «да» the brain sets a tag with another window", None,
             "[ZAKAZI|Николай Белов|0641234567|petak 15:30|dr Ilić|pregled] Записала."),
            ("the brain repeated the same tag", None, tag + " Записала."),
            # the calendar does not check a brain tag after the code executed the booking: its refusal does not replace
            # the speech about the booking that was made
            ("after the «да» the brain sets a tag on a taken window", None,
             "[ZAKAZI|Николай Белов|0641234567|utorak 10:00|dr Ilić|pregled] Записала."),
            ("the brain did not repeat the tag", None, "Готово, вы записаны на четверг в девять к доктору Иличу.")]:
        p = await ceka(tel)
        p.dvizhok.mozak = LazniMozak([mozak])
        await p._odgovor(agent.Odgovor(2, "Да."))
        drugi = [t for t in re.findall(r"\[[^\]]+\]", mozak)]
        proveri(f"case {opis}: the code executed the confirmed tag, the brain tag is in the log, no replacement",
                [(z.okno, z.tel, z.lekar) for z in p.kal.moje] == [("četvrtak 9:00", "0641234567", "dr Ilić")]
                and [k["rezultat"] for k in ev(p, "akcija")] == ["zakazano:dr Ilić četvrtak 9:00"]
                and [k["tag"] for k in ev(p, "izvrsi_kod")] == [tag] and [k["tag"] for k in ev(p, "tag_posle_izvrsenja")] == drugi
                and not p.zamene and p.ceka_potvrdu is None and p.history[-1]["content"].startswith(tag)
                and f"sistem sam izvršava {tag}" in (p.dvizhok.mozak.ctx or "") and agent.NISTA_NIJE_IZVRSENO not in (p.dvizhok.mozak.ctx or ""),
                f"{p.kal.moje} {ev(p, 'akcija')} {ev(p, 'tag_posle_izvrsenja')} {p.zamene} {p.history[-1]}")

    # a «да» cut before the turn's sound («Да... хотя нет»): no booking, the tag keeps waiting
    p = await ceka()
    p.dvizhok.mozak = LazniMozak(["Записала вас."])
    p._pusti = lambda o: agent.Poziv._pusti(p, o)  # the real release: the player decides on the sound
    p.ws, p.brzi, p.seq, p.segments = Ws(), None, 1, ["Да."]
    agent.Poziv._start_odgovor(p)
    for _ in range(50):
        await asyncio.sleep(0)
    o = p.cur
    await agent.Poziv._prekid(p, "perebivanje")
    await asyncio.sleep(0)
    proveri("«да» cut before the sound: no booking, the tag waits", o.task.cancelled() and not p.kal.moje
            and not ev(p, "akcija") and p.ceka_potvrdu == tag, f"{p.kal.moje} {ev(p, 'akcija')} {p.ceka_potvrdu}")

    # a question without the tag fields («Прежде чем записать, уточню: всё верно?») is not a read-back of the pending
    # tag
    p = await ceka()
    p.history[-1] = {"role": "assistant", "content": "Прежде чем записать, уточню: всё верно?"}
    p.dvizhok.mozak = LazniMozak(["Какой день вам удобен?"])
    await p._odgovor(agent.Odgovor(2, "Да."))
    proveri("«да» to a model question without the tag window: the tag is not executed, the brain gets NISTA_NIJE_IZVRSENO",
            not p.kal.moje and not ev(p, "izvrsi_kod") and agent.NISTA_NIJE_IZVRSENO in (p.dvizhok.mozak.ctx or ""), (p.dvizhok.mozak.ctx or "")[-200:])
    # a read-back question that names another number than the tag is not a read-back of this tag
    p = await ceka()
    drugi_broj = sverka.replace("ноль шесть четыре, один два три, четыре пять шесть семь",
                                "ноль шесть три, пять пять пять, ноль один девять девять")
    assert drugi_broj != sverka
    p.history[-1] = {"role": "assistant", "content": drugi_broj}
    p.dvizhok.mozak = LazniMozak(["Хорошо."])
    await p._odgovor(agent.Odgovor(2, "Да."))
    proveri("«да» to a read-back with another number: the pending tag is not executed", not p.kal.moje and not ev(p, "izvrsi_kod"),
            f"{p.kal.moje} {ev(p, 'izvrsi_kod')}")
    # a question about another action with the same window is not a read-back of the pending tag: the cancellation is
    # not executed, the brain gets the move
    p = poziv_ceo("K10P", LazniMozak([tag + " Записала."]))
    p.jezik = "ru"
    await zapis_potvrdom(p, dikt)
    p.ceka_potvrdu = "[OTKAZI|četvrtak 9:00]"
    p.history.append({"role": "assistant", "content": "Переношу вашу запись с четверга в девять на пятницу в 15:30. Всё верно?"})
    p.dvizhok.mozak = LazniMozak(["Хорошо."])
    await p._odgovor(agent.Odgovor(3, "Да."))
    n_izv = len(ev(p, "izvrsi_kod"))
    proveri("pending cancellation without a code read-back, «да» to a move in the model's words: nothing is executed",
            [z.okno for z in p.kal.moje] == ["četvrtak 9:00"] and n_izv == 1 and agent.NISTA_NIJE_IZVRSENO in (p.dvizhok.mozak.ctx or ""),
            f"{p.kal.moje} {(p.dvizhok.mozak.ctx or "")[-200:]}")
    # a tag the calendar refused does not wait for «да»: the caller heard the refusal, not its read-back
    p = poziv_ceo("K10P", LazniMozak(["[ZAKAZI|Николай Белов|0641234567|utorak 10:00|dr Ilić|pregled] "
                                      "Записываю на вторник в десять. Всё верно?"]))
    p.jezik = "ru"
    await p._odgovor(agent.Odgovor(1, dikt))
    proveri("a tag refused by the calendar does not wait for «да»", p.ceka_potvrdu is None and p.zamene == ["termin_odbijen"],
            f"{p.ceka_potvrdu} {p.zamene}")

    # a «да» to a number the brain read out in words is only about the number; a tag on an unchosen window waits for the
    # booking read-back
    zlo = "[ZAKAZI|Николай Белов|0641234567|petak 18:00|dr Ilić|pregled] Готово, записала вас на пятницу."
    for opis, pitanje, odg in [
            ("«да» to the number in the brain's words", "Николай Белов, номер ноль шесть четыре, один два три, четыре пять "
             "шесть семь. Всё верно?", "Да."),
            ("«Номер верный.» to a number read-back", "Ваш номер: ноль шесть четыре, один два три, четыре пять шесть "
             "семь. Верно?", "Номер верный.")]:
        p = poziv_ceo("K10P", LazniMozak([zlo]))
        p.jezik = "ru"
        p.history = [{"role": "user", "content": dikt}, {"role": "assistant", "content": pitanje}]
        await p._odgovor(agent.Odgovor(2, odg))
        proveri(f"case {opis}: no booking, the tag waits for the code read-back", not p.kal.moje
                and p.ceka_potvrdu == zlo.split("]")[0] + "]" and "sistem sam izvršava" not in (p.dvizhok.mozak.ctx or "")
                and "пятница, 18:00" in p.history[-1]["content"] and "записала" not in p.history[-1]["content"],
                f"{p.kal.moje} {p.ceka_potvrdu} {p.history[-1]}")
    p = poziv_ceo("K10P", LazniMozak([zlo]))
    p.jezik = "ru"
    p.history = [{"role": "user", "content": dikt}, {"role": "assistant", "content": "Николай Белов, номер ноль шесть "
                 "четыре, один два три, четыре пять шесть семь. Всё верно?"}]
    await p._odgovor(agent.Odgovor(2, "Да."))
    # a «да» to any model speech gives one and the same line to the brain
    proveri("«да» to the number in the brain's words: nothing is executed, the brain gets NISTA_NIJE_IZVRSENO",
            agent.NISTA_NIJE_IZVRSENO in (p.dvizhok.mozak.ctx or "") and not ev(p, "izvrsi_kod") and not p.kal.moje, (p.dvizhok.mozak.ctx or "")[-300:])
    p = poziv_ceo("K10P", LazniMozak(["Хорошо, на какой день?"]))
    p.jezik = "ru"
    p.history = [{"role": "user", "content": dikt}, {"role": "assistant", "content": "Вы Николай Белов, верно?"}]
    await p._odgovor(agent.Odgovor(2, "Да."))
    proveri("«да» to a question without a window and a number: the brain gets NISTA_NIJE_IZVRSENO",
            agent.NISTA_NIJE_IZVRSENO in (p.dvizhok.mozak.ctx or "") and not ev(p, "izvrsi_kod"), (p.dvizhok.mozak.ctx or "")[-200:])
    # a booking tag -> the code read-back from its fields -> «да» to it: the booking has exactly the tag fields
    p = poziv_ceo("K10P", LazniMozak([tag + " Записала вас."]))
    p.jezik = "ru"
    await zapis_potvrdom(p, dikt)
    proveri("«да» to the code read-back: the booking has exactly the tag fields", f"sistem sam izvršava {tag}" in (p.dvizhok.mozak.ctx or "")
            and [(z.okno, z.tel) for z in p.kal.moje] == [("četvrtak 9:00", "0641234567")], f"{p.kal.moje}")

    # a brain tag with another window or another number (caller ID) than the caller named: the code read-back is spoken
    # from the TAG fields (the caller hears what will be executed), and the booking is made only on «да» to it
    for opis, tel, zlo_tag in [
            ("another window", None, "[ZAKAZI|Николай Белов|0641234567|petak 18:00|dr Ilić|pregled]"),
            ("another number (caller ID)", "+381 63 555 0199", "[ZAKAZI|Николай Белов|+381635550199|četvrtak 9:00|dr Ilić|pregled]")]:
        p = poziv_ceo("K10P", LazniMozak([zlo_tag + " Записала вас."]))
        p.jezik, p.tel = "ru", tel
        await p._odgovor(agent.Odgovor(1, dikt))
        sv = p.history[-1]["content"]
        proveri(f"brain tag, {opis}: no booking, the read-back of its fields is spoken", not p.kal.moje and p.ceka_potvrdu == zlo_tag
                and sv == p.sverka_koda == agent.sverka_oznake(zlo_tag, "ru", p.kal, tel) and not ev(p, "akcija"),
                f"{p.kal.moje} {p.ceka_potvrdu} {sv}")
        await da_sverci(p, 2)
        d = zlo_tag.strip("[]").split("|")
        proveri(f"brain tag, {opis}: «да» to the code read-back books exactly the tag fields",
                [(z.okno, z.tel) for z in p.kal.moje] == [(d[3], d[2])], f"{p.kal.moje}")

    # after a «да» to a number both a move and a cancellation of one's own booking wait for the read-back
    for mozak, vid in [("[POMERI|četvrtak 9:00|petak 15:30] Перенесла.", "POMERI"), ("[OTKAZI|četvrtak 9:00] Отменила.", "OTKAZI")]:
        p = poziv_ceo("K10P", LazniMozak([tag + " Записала."]))
        p.jezik = "ru"
        await zapis_potvrdom(p, dikt)
        p.history.append({"role": "assistant", "content": "Ваш номер: ноль шесть четыре, один два три, четыре пять шесть семь. "
                                                          "Верно?"})
        p.dvizhok.mozak = LazniMozak([mozak])
        await p._odgovor(agent.Odgovor(3, "Да."))
        proveri(f"after a «да» to a number {vid} waits for the read-back, not executed", [z.okno for z in p.kal.moje] == ["četvrtak 9:00"]
                and p.ceka_potvrdu == mozak.split("]")[0] + "]" and len(ev(p, "akcija")) == 1,
                f"{p.kal.moje} {p.ceka_potvrdu} {ev(p, 'akcija')}")
    # the zero of the trunk prefix after the country code does not go into the groups
    proveri("«+381 0 64 ...» is grouped as «+381 64 123 4567»", agent._grupe("3810641234567") == "+381 64 123 4567"
            and agent._grupe("381641234567") == "+381 64 123 4567" and agent._grupe("0641234567") == "064 123 4567",
            agent._grupe("3810641234567"))


async def code_built_confirmation_checks():
    """Code-built confirmation: the calendar (booking, move, cancellation) changes only on the caller's «да» to a
    read-back that the CODE voiced from the pending tag as the last question of the spoken turn; the tag fields are
    what is executed; a «да» to any model speech executes nothing; «нет» or a correction drops the action; a cut-off
    does nothing and an event goes to the log."""
    import ast
    from receptionist import agent, phrase_cache
    tel = "0641234567"
    zapis = f"[ZAKAZI|Ana Petrović|{tel}|četvrtak 9:00|dr Ilić|pregled]"
    tagovi = {"O": "[OTKAZI|četvrtak 9:00]", "P": "[POMERI|četvrtak 9:00|petak 15:30]", "Z": zapis, "C": zapis}
    da = {"ru": "Да.", "sr": "Da.", "en": "Yes."}
    dikt = {"ru": "Ana Petrović, номер 064 123 4567, четверг в 9:00 к доктору Иличу.",
            "sr": "Ana Petrović, broj 064 123 4567, četvrtak u 9:00 kod doktora Ilića.",
            "en": "Ana Petrović, number 064 123 4567, Thursday at 9:00 with Doctor Ilić."}

    def stanje(p):
        return sorted((z.tel, z.lekar, z.okno) for z in p.kal.zakazani)

    def svoje(p):
        """Bookings of this caller (the test calendar also holds others: a booking of a previous call on +381 63 555 0101)."""
        return [x for x in stanje(p) if x[0] == tel]

    def ev(p, ime, od=0):
        return [kw for e, kw in p.dogadjaji[od:] if e == ime]

    def poziv(j, svoja):
        p = poziv_ceo("K10P", LazniMozak([""]))
        p.jezik, p.jezik_utvrdjen, p.tel = j, True, tel
        p.history = [{"role": "user", "content": dikt[j]}]
        if svoja:
            assert p.kal.izvrsi(zapis, probno=False, pozivalac=tel).startswith("zakazano")
        return p

    # (a) the invariant on a corpus: every question of this test suite (the phrases of the checks above) plus own
    # hostile ones: real model orders in ru/sr/en and text that looks word for word like a code read-back but has
    # another doctor, window or number
    vrazje = [
        "Отменяю вашу запись на четверг в девять. Всё верно?", "Otkazujem vaš termin u četvrtak u 9. Da li je tačno?",
        "I'll cancel your appointment on Thursday at 9:00. Is that correct?",
        "Переношу вашу запись с четверга в девять на пятницу в 15:30. Всё верно?",
        "Pomeram vaš termin sa četvrtka u 9 na petak u 15:30. Da li je tačno?",
        "I'll move your appointment from Thursday at 9:00 to Friday at 15:30. Is that correct?",
        "Записываю вас к доктору Иличу на четверг в девять, верно?", "Upisujem vas kod dr Ilića za četvrtak u 9, tačno?",
        "I'm booking you with Doctor Ilić on Thursday at 9:00, correct?",
        "Отменяю вашу запись: четверг, 9:00, доктор Маркович. Всё верно?",
        "Отменяю вашу запись: пятница, 15:30, доктор Илич. Всё верно?",
        "Переношу вашу запись: было четверг, 9:00, будет пятница, 18:00, доктор Илич. Всё верно?",
        "Записываю: Ana Petrović, телефон ноль шесть три, пять пять пять, ноль один девять девять, четверг, 9:00, доктор "
        "Илич. Всё верно?",
        "Upisujem: Ana Petrović, telefon nula šest četiri, jedan dva tri, četiri pet šest sedam, četvrtak, 9:00, doktor "
        "Marković. Da li je sve tačno?",
        "Booking: Ana Petrović, phone zero six four, one two three, four five six seven, Friday, 15:30, Doctor Ilić. Is "
        "everything correct?"]
    izvor = ast.parse(open(__file__, encoding="utf-8").read())
    korpus = list(dict.fromkeys([*vrazje, *(n.value.strip() for n in ast.walk(izvor) if isinstance(n, ast.Constant)
                                            and isinstance(n.value, str) and "?" in n.value and len(n.value.strip()) >= 15
                                            and "\n" not in n.value and "{" not in n.value)]))
    ispolneno, prolaza = [], 0
    for fraza in korpus:
        j = agent.jezik_iz_teksta(fraza, "ru")
        for vid, t in tagovi.items():
            p = poziv(j, vid in "OP")
            if vid == "C":  # the tag waits, the read-back was voiced, but model speech came last
                sverka_koda(p, t)
                if fraza.rstrip().endswith(p.sverka_koda):
                    continue
            p.history.append({"role": "assistant", "content": fraza})
            pre = stanje(p)
            p.dvizhok.mozak = LazniMozak([t + " Готово."])
            await p._odgovor(agent.Odgovor(2, da[j]))
            prolaza += 1
            if stanje(p) != pre or ev(p, "izvrsi_kod") or ev(p, "akcija"):
                ispolneno.append((vid, fraza))
    proveri(f"invariant: a «да» to the model's speech does not change the calendar in any of {prolaza} runs "
            f"({len(korpus)} corpus phrases and hostile ones x cancel/move/booking/pending tag)",
            not ispolneno and prolaza >= 4 * len(vrazje), str(ispolneno[:5]))

    # (b) positive ru/sr/en x booking/move/cancellation: the code read-back is voiced from the tag fields (the number in
    # words, digit by digit), a «да» to it executes exactly the tag; a brain tag of that turn with other fields is not
    # executed (tag_posle_izvrsenja)
    drugi = {"Z": f"[ZAKAZI|Ana Petrović|{tel}|petak 15:30|dr Ilić|pregled]", "P": "[POMERI|četvrtak 9:00|petak 18:00]",
             "O": "[OTKAZI|petak 15:30]"}
    ocekivano = {"Z": [(tel, "dr Ilić", "četvrtak 9:00")], "P": [(tel, "dr Ilić", "petak 15:30")], "O": []}
    cifre = {"ru": "ноль шесть четыре, один два три, четыре пять шесть семь",
             "sr": "nula šest četiri, jedan dva tri, četiri pet šest sedam",
             "en": "zero six four, one two three, four five six seven"}
    for vid in "ZPO":
        for j in da:
            p = poziv(j, vid in "OP")
            t = tagovi[vid]
            p.dvizhok.mozak = LazniMozak([t + " OK."])
            n_gl = len(tekstovi(p.g))
            await p._odgovor(agent.Odgovor(1, dikt[j]))
            u_glasu = " ".join(x for x, _ in tekstovi(p.g)[n_gl:]).strip()
            sv = agent.sverka_oznake(t, j, p.kal, tel)
            proveri(f"read-back (b) {vid} {j}: the code read-back from the tag fields is spoken, the tag waits, the calendar is unchanged",
                    u_glasu == sv == p.sverka_koda and p.ceka_potvrdu == t and (vid != "Z" or cifre[j] in sv)
                    and svoje(p) == ([(tel, "dr Ilić", "četvrtak 9:00")] if vid in "OP" else []), f"{u_glasu!r} {sv!r}")
            n_ev = len(p.dogadjaji)
            p.dvizhok.mozak = LazniMozak([drugi[vid] + " Готово."])
            await p._odgovor(agent.Odgovor(2, da[j]))
            proveri(f"read-back (b) {vid} {j}: «да» to the code read-back executes exactly the tag, the brain tag with other fields is in the log",
                    svoje(p) == ocekivano[vid] and [k["tag"] for k in ev(p, "izvrsi_kod", n_ev)] == [t]
                    and [k["tag"] for k in ev(p, "tag_posle_izvrsenja", n_ev)] == [drugi[vid]] and p.ceka_potvrdu is None,
                    f"{svoje(p)} {ev(p, 'tag_posle_izvrsenja', n_ev)}")

    # (c) one question per turn: a tag and the model's own question in one reply: only the code read-back is voiced, no
    # extra turn
    for j, rec in [("ru", "Записываю вас к доктору Иличу на четверг в девять, верно?"),
                   ("sr", "Upisujem vas kod dr Ilića za četvrtak u 9, da li je tačno?"),
                   ("en", "I'm booking you with Doctor Ilić on Thursday at 9:00, is that correct?")]:
        p = poziv(j, False)
        p.dvizhok.mozak = LazniMozak([zapis + " " + rec])
        await p._odgovor(agent.Odgovor(1, dikt[j]))
        u_glasu = " ".join(x for x, _ in tekstovi(p.g)).strip()
        proveri(f"read-back (c) {j}: a tag with the model's question in one reply: one question in the turn, and it is the code read-back",
                u_glasu.count("?") == 1 and u_glasu == p.sverka_koda and rec[:12] not in u_glasu and not p.kal.moje
                and p.ceka_potvrdu == zapis, repr(u_glasu))
        await da_sverci(p, 2, da[j])
        proveri(f"read-back (c) {j}: «да» to this read-back books without an extra turn", len(p.kal.moje) == 1, str(p.kal.moje))

    # (d) the model set a tag after a «да» to its own question: nothing is executed, the code read-back is voiced (an
    # extra question, no harm)
    p = poziv("ru", False)
    p.history.append({"role": "assistant", "content": "Записать вас к доктору Иличу на четверг в девять?"})
    p.dvizhok.mozak = LazniMozak([zapis + " Записала вас."])
    await p._odgovor(agent.Odgovor(2, "Да."))
    proveri("a tag after a «да» to the model's question is not executed, the code read-back is spoken", not p.kal.moje
            and p.ceka_potvrdu == zapis and p.history[-1]["content"] == p.sverka_koda
            and agent.NISTA_NIJE_IZVRSENO in (p.dvizhok.mozak.ctx or ""), str(p.history[-1]))
    await da_sverci(p, 3)
    proveri("«да» to the code read-back books", [z.okno for z in p.kal.moje] == ["četvrtak 9:00"], str(p.kal.moje))

    # (e) «нет», a correction, «да, но ...» to a code read-back: nothing is executed, the action is dropped, the brain
    # is told what was said, the event sverka_odbijena
    for j, odg in [("ru", "Нет."), ("ru", "Не, в пятницу."), ("ru", "Да, но номер другой."), ("sr", "Ne, u petak."),
                   ("en", "No, Friday please."), ("en", "Yes, but Friday at three thirty please.")]:
        p = poziv(j, False)
        sverka_koda(p, zapis)
        await da_sverci(p, 2, odg)
        proveri(f"language {j}: «{odg}» to the code read-back: nothing executed, the tag is dropped, the brain gets NIJE_POTVRDIO with the rule "
                "«a correction is a new tag in the same reply»",
                not p.kal.moje and p.ceka_potvrdu is None and p.sverka_koda is None
                and agent.NIJE_POTVRDIO.format(oznaka=zapis, rekao=odg) in (p.dvizhok.mozak.ctx or "")
                and "stavi novu oznaku sa ispravkom već u ovom odgovoru" in (p.dvizhok.mozak.ctx or "")
                and [k["tag"] for k in ev(p, "sverka_odbijena")] == [zapis], (p.dvizhok.mozak.ctx or "")[-200:])
        await da_sverci(p, 3, da[j])
        proveri(f"language {j}: after «{odg}» the next «да» does not execute the dropped tag", not p.kal.moje, str(p.kal.moje))

    # (f) the call ended after a read-back with no answer: nothing is executed, the event sverka_bez_odgovora
    p = poziv("ru", False)
    p.dvizhok.mozak = LazniMozak([zapis + " OK."])
    await p._odgovor(agent.Odgovor(1, dikt["ru"]))
    p.brzi = None
    await agent.Poziv.close(p)
    proveri("a cut-off after the code read-back: nothing is executed, the event sverka_bez_odgovora, the tag is dropped", not p.kal.moje
            and [k["tag"] for k in ev(p, "sverka_bez_odgovora")] == [zapis] and p.ceka_potvrdu is None
            and [(k.get("seq"), k.get("razlog")) for k in ev(p, "sverka_bez_odgovora")] == [(1, "kraj_zvonka")],
            str(ev(p, "sverka_bez_odgovora")))
    p = poziv("ru", False)
    p.brzi = None
    await agent.Poziv.close(p)
    proveri("a cut-off with no pending tag: no sverka_bez_odgovora event", not ev(p, "sverka_bez_odgovora"))

    # (g) a turn with a code read-back is interrupted before the first sound: the read-back was not heard, a later «да»
    # executes nothing
    class Ws:
        async def send(self, x):
            pass
    p = poziv("ru", False)
    p.dvizhok.mozak = LazniMozak([zapis + " OK."])
    pusti_bez_plejera = p._pusti
    p._pusti = lambda o: agent.Poziv._pusti(p, o)  # the real release: the player decides on the sound
    p.ws, p.brzi, p.seq, p.segments, p.stt_jezik = Ws(), None, 0, [dikt["ru"]], "ru"
    agent.Poziv._start_odgovor(p)
    for _ in range(50):
        await asyncio.sleep(0)
    o = p.cur
    await agent.Poziv._prekid(p, "perebivanje")
    await asyncio.sleep(0)
    p._pusti = pusti_bez_plejera  # the caller hears the next turn at once (there is no player in the test)
    await da_sverci(p, 5)
    proveri("a turn with a code read-back dropped before the sound: the tag does not wait, a later «да» executes nothing",
            o.task.cancelled() and o.sverka is not None and p.ceka_potvrdu is None and not p.kal.moje,
            f"{o.sverka} {p.ceka_potvrdu} {p.kal.moje}")

    # (h) the mark «the last question of the turn is the code read-back»: if after the read-back a repeat turn or other
    # assistant speech was played, a «да» executes nothing although the tag still waits
    p = poziv("ru", False)
    sverka_koda(p, zapis)
    o = agent.Odgovor(3, "")
    o.ponovi = True
    await p._odgovor(o)
    povtor = p.history[-1]["content"] == phrase_cache.tekst("ponovite", "ru") and p.ceka_potvrdu == zapis
    await da_sverci(p, 4)
    proveri("after the read-back a «повторите» turn, then «да»: no booking", povtor and not p.kal.moje
            and not ev(p, "izvrsi_kod"), f"{povtor} {p.kal.moje}")
    p = poziv("ru", False)
    sverka_koda(p, zapis)
    p.history.append({"role": "assistant", "content": "А на приём вас записать?"})
    await da_sverci(p, 4)
    proveri("after the read-back other assistant speech came last, then «да»: no booking", not p.kal.moje
            and not ev(p, "izvrsi_kod"), str(p.kal.moje))

    # (i) a tag whose fields the read-back cannot parse (sverka_oznake None): the ready phrase pre_potvrde, the tag does
    # not wait
    stari = agent.sverka_oznake
    agent.sverka_oznake = lambda *a, **kw: None
    try:
        p = poziv("ru", False)
        p.dvizhok.mozak = LazniMozak([zapis + " Записала вас."])
        await p._odgovor(agent.Odgovor(1, dikt["ru"]))
    finally:
        agent.sverka_oznake = stari
    proveri("a read-back cannot be built from the tag fields: the pre_potvrde phrase, the tag does not wait, no booking",
            p.zamene == ["pre_potvrde"] and p.ceka_potvrdu is None and p.sverka_koda is None and not p.kal.moje,
            f"{p.zamene} {p.ceka_potvrdu}")
    # (k) a read-back that did not reach the voice does not wait for «да»: the turn speech was dropped while the
    # read-back waited for the caller's pause before synthesis (_razrez -> _cekaj_tts: the turn was cancelled or the
    # call ended). The read-back mark is set only for what was fed to the voice (o.sent_tts ends with the read-back);
    # otherwise the call log would wait for an answer to a question the caller never heard
    for opis, snimi in [("the call ended", lambda p, o: setattr(p, "ended", True)),
                        ("the turn was cancelled", lambda p, o: setattr(o, "otkazan", True)), ("control: not dropped", None)]:
        p = poziv("ru", False)
        o = agent.Odgovor(1, dikt["ru"])
        o.text = zapis + " Записываю вас."
        await p._proveri_kalendar(o, p.g)
        p.sil_ms = 0  # the caller is still speaking: the read-back waits for the t_tts pause
        zadatak = asyncio.ensure_future(agent.Poziv._u_glas(p, o, p.g, kraj=True))
        await asyncio.sleep(0.05)
        if snimi:
            snimi(p, o)
        else:
            p.sil_ms = 10_000
        await zadatak
        tekst = agent.sverka_oznake(zapis, "ru", p.kal, tel)
        oc = (zapis, tekst) if snimi is None else None
        proveri(f"a read-back that did not reach the voice has no read-back mark ({opis})",
                o.sverka == oc and (tekst in o.sent_tts) == (snimi is None), f"{o.sverka} {o.sent_tts!r}")


async def readback_played_out_checks():
    """A «да» executes only a code read-back that was played out to the last frame, and only as a pure consent; a model
    tag and a repeat of someone else's booking do not change the calendar.
    A «да» that interrupts before the read-back audio ends does nothing, the event sverka_prekinuta is logged
    (agent.Odgovor.odsviran, mark zvuk_kraj); consent is a whole utterance from a closed set (agent._saglasan), any
    content after the «да» is a correction; a repeat of the fields of someone else's booking does not put it into the
    call's bookings, and a model tag with a vec_* probe result is not executed.
    Consent is parsed in linear time (a hostile long utterance); a question, distrust and a hesitation are not consent,
    politeness before and after the form is; a voice without audio frames has not played out; a read-back keeps
    waiting after an interrupted turn."""
    from receptionist import agent
    tel = "0641234567"
    zapis = f"[ZAKAZI|Ana Petrović|{tel}|četvrtak 9:00|dr Ilić|pregled]"
    pom, otk = "[POMERI|četvrtak 9:00|petak 15:30]", "[OTKAZI|četvrtak 9:00]"
    dikt = {"ru": "Ana Petrović, номер 064 123 4567, четверг в 9:00 к доктору Иличу.",
            "sr": "Ana Petrović, broj 064 123 4567, četvrtak u 9:00 kod doktora Ilića.",
            "en": "Ana Petrović, number 064 123 4567, Thursday at 9:00 with Doctor Ilić."}
    tudja = "[ZAKAZI|Ana Jovanović|+381 63 555 0101|sreda 11:00|dr Marković|kontrolni pregled]"
    tudja_dikt = "Ja sam Ana Jovanović, broj +381 63 555 0101, imam termin u sredu u 11:00 kod dr Markovića."

    def ev(p, ime, od=0):
        return [kw for e, kw in p.dogadjaji[od:] if e == ime]

    def poziv(j, svoja, rekao=None):
        p = poziv_ceo("K10P", LazniMozak([""]))
        p.jezik, p.jezik_utvrdjen, p.tel = j, True, tel
        p.history = [{"role": "user", "content": rekao or dikt[j]}]
        if svoja:
            assert p.kal.izvrsi(zapis, probno=False, pozivalac=tel).startswith("zakazano")
        return p

    def jovanovic(p):
        return [z for z in p.kal.zakazani if z.ime == "Ana Jovanović"]

    class Ws:
        def __init__(self):
            self.poslato = []

        async def send(self, x):
            self.poslato.append(x)

    async def hod_zvukom(p, komadi, rekao, kadrova=None, kraj="final", final_posle=False, zvuk=True, vypusti=True):
        """A turn on the real player: the turn's voice is 50 frames (zvuk=False: none) delivered to the reader, the
        player emits kadrova frames (None: all), then the caller barges in (unless all were played). kraj is how the
        voice ends (final: whole, tts_greska: vendor failure); final_posle: the end of the voice arrives after all
        frames have gone; vypusti=False: the gate comes after the end of the voice, so the turn is released when
        the voice has already finished."""
        p.dvizhok.mozak = LazniMozak(komadi)
        pusti_bez_plejera = p._pusti
        p._pusti = lambda o: agent.Poziv._pusti(p, o)  # real release: the player decides the audio
        p.ws, p.brzi, p.segments, p.stt_jezik = Ws(), None, [rekao], p.jezik
        tisina, p.sil_ms = p.sil_ms, p.sil_ms if vypusti else 0
        agent.Poziv._start_odgovor(p)
        for _ in range(80):
            await asyncio.sleep(0)
        o = p.cur
        q = p.g.queues[o.cid]
        if zvuk:
            await q.put(("audio", b"\x11" * 160 * 50, 0.0))
        if not final_posle:
            await q.put((kraj, None, 0.0))
        for _ in range(5):
            await asyncio.sleep(0)
        if not vypusti:
            p.sil_ms = tisina
            await agent.Poziv._pusti(p, o)
        for _ in range(50 if kadrova is None else kadrova):
            await agent.Poziv._posalji_kadar(p)
        if final_posle:
            await q.put((kraj, None, 0.0))
            for _ in range(5):
                await asyncio.sleep(0)
            await agent.Poziv._posalji_kadar(p)  # the end-of-audio mark at the head of the queue
        await asyncio.wait_for(o.task, 2)
        if kadrova is not None:
            await agent.Poziv._prekid(p, "perebivanje")
        await asyncio.sleep(0)
        p._pusti = pusti_bez_plejera  # the caller hears the next turn at once
        return o

    async def sverka_zvukom(komadi, kadrova, kraj="final", final_posle=False, zvuk=True, vypusti=True):
        """A turn with a code read-back on the real player (hod_zvukom), then the caller says «Да.»."""
        p = poziv("ru", False)
        p.seq = 0
        o = await hod_zvukom(p, komadi, dikt["ru"], kadrova, kraj, final_posle, zvuk, vypusti)
        ceka = p.ceka_potvrdu == zapis and p.sverka_koda is not None
        await da_sverci(p, 5)
        return p, o, ceka

    # Interrupted on the first phrase (the read-back did not sound), on the first read-back frame, in the middle, on the
    # last frame; a vendor failure in the middle of the voice: the read-back did not finish: «да» executes nothing, the
    # brain gets PROVERA PREKINUTA, the tag does not wait. A voice that ends "whole" without a single audio frame, and a
    # vendor failure before the turn is released: the read-back did not sound to the end and there is no end-of-audio
    # mark (a final without frames must not set it)
    for opis, komadi, kadrova, kraj, zvuk, vypusti in [
            ("interrupted on the model's first phrase", ["Хорошо, Ана. ", zapis + " Записала вас."], 1, "final", True, True),
            ("interrupted on the first read-back frame", [zapis + " Записала вас."], 1, "final", True, True),
            ("interrupted in the middle of the read-back", [zapis + " Записала вас."], 25, "final", True, True),
            ("interrupted on the last read-back frame", [zapis + " Записала вас."], 49, "final", True, True),
            ("read-back voice cut off by a vendor failure", [zapis + " Записала вас."], None, "tts_greska", True, True),
            ("read-back voice cut off by a vendor failure before the turn is released", [zapis + " Записала вас."], None, "tts_greska",
             True, False),
            ("a complete voice with no audio frame at all", [zapis + " Записала вас."], None, "final", False, True),
            ("a complete voice with no audio frame at all, before the turn is released", [zapis + " Записала вас."], None, "final", False,
             False)]:
        p, o, ceka = await sverka_zvukom(komadi, kadrova, kraj, zvuk=zvuk, vypusti=vypusti)
        # «да» during a read-back does not execute, but the booking is not lost silently either: the code repeats the
        # same read-back with the same tag without the brain (once per tag); the tag stays and waits
        proveri(f"interrupted read-back, {opis}: «да» does not execute, the code repeats the same read-back, the tag waits",
                ceka and not o.odsviran and not p.kal.moje and not ev(p, "izvrsi_kod")
                and [k["tag"] for k in ev(p, "sverka_ponovljena")] == [zapis] and not ev(p, "sverka_prekinuta")
                and agent.SVERKA_PREKINUTA.format(oznaka=zapis) not in (p.dvizhok.mozak.ctx or "")
                and p.ceka_potvrdu == zapis and p.sverka_koda == agent.sverka_oznake(zapis, p.jezik, p.kal, p.tel),
                f"{ceka} {o.odsviran} {p.kal.moje} {ev(p, 'sverka_ponovljena')} {ev(p, 'sverka_prekinuta')} {p.ceka_potvrdu}")
    # Repeat of the read-back by the code: the repeat sounded in full: «да» executes exactly the tag; the repeat was
    # interrupted again: the interruption path (sverka_prekinuta, the brain gets PROVERA PREKINUTA, the tag is dropped);
    # an answer with content to an interrupted read-back takes that path at once. Up to SVERKA_PONOVI_MAX = 2 repeats
    # per tag; consent counts only for a read-back heard in full; «да» over the second repeat takes the interruption
    # path with the attempt number
    zakazano = ["zakazano:dr Ilić četvrtak 9:00"]
    p, o, ceka = await sverka_zvukom([zapis + " Записала вас."], 25)
    prvi = p.sverka_hod
    if prvi is not None:
        prvi.odsviran = True
    await da_sverci(p, 7)
    proveri("read-back repeated by the code: the repeat sounded in full: «да» executes the tag",
            prvi is not None and [k["rezultat"] for k in ev(p, "akcija")] == zakazano and not ev(p, "sverka_prekinuta")
            and [k.get("pokusaj") for k in ev(p, "sverka_ponovljena")] == [1],
            f"{ev(p, 'akcija')} {ev(p, 'sverka_ponovljena')} {ev(p, 'sverka_prekinuta')}")
    for opis, drugi_cuo in (("«да» over the first repeat: a second repeat by the code, the booking is created after a whole «да»", True),
                            ("«да» over the second repeat: the sverka_prekinuta path with the repeat count", False)):
        p, o, ceka = await sverka_zvukom([zapis + " Записала вас."], 25)
        prvi = p.sverka_hod
        if prvi is not None:
            prvi.odsviran = False  # the caller said «да» over the first repeat while it was sounding
        await da_sverci(p, 7)
        drugi = p.sverka_hod
        if drugi is not None and drugi is not prvi:
            drugi.odsviran = drugi_cuo
        await da_sverci(p, 9)
        pon = [(k.get("seq"), k.get("pokusaj")) for k in ev(p, "sverka_ponovljena")]
        if drugi_cuo:
            ok = ([k["rezultat"] for k in ev(p, "akcija")] == zakazano and not ev(p, "sverka_prekinuta")
                  and pon == [(5, 1), (7, 2)])
        else:
            ok = (not p.kal.moje and [(k["tag"], k.get("ponovljeno")) for k in ev(p, "sverka_prekinuta")] == [(zapis, 2)]
                  and p.ceka_potvrdu is None and pon == [(5, 1), (7, 2)]
                  and agent.SVERKA_PREKINUTA.format(oznaka=zapis) in (p.dvizhok.mozak.ctx or ""))
        proveri(f"read-back repeated by the code: {opis}", prvi is not None and drugi is not None and drugi is not prvi and ok,
                f"{pon} {ev(p, 'akcija')} {ev(p, 'sverka_prekinuta')} {p.ceka_potvrdu}")
    p = poziv("ru", False)
    p.seq = 0
    await hod_zvukom(p, [zapis + " Записала вас."], dikt["ru"], 25)
    await da_sverci(p, 5, "Нет, лучше в пятницу.")
    proveri("read-back interrupted by an answer with content: no repeat, the sverka_prekinuta path",
            not ev(p, "sverka_ponovljena") and [k["tag"] for k in ev(p, "sverka_prekinuta")] == [zapis] and not p.kal.moje,
            f"{ev(p, 'sverka_ponovljena')} {ev(p, 'sverka_prekinuta')}")
    # Seam of the cut: what was already fed to the voice ends without a space, so the code text goes after a space,
    # otherwise the voice got «zakazivanje.Upisujem» as one word (an 860 ms pause at the seam)
    p = poziv("sr", False)

    class G:
        def __init__(self):
            self.t = []

        async def send(self, cid, x, flush=False):
            self.t.append(x)

        async def close_ctx(self, cid, odbaci=False):
            pass

    async def da_(*a):
        return True

    async def nista(*a):
        pass
    p._cekaj_tts, p._snimanje = da_, nista
    for poslato, ocek in (("Samo čas, proveravam podatke.", "Samo čas, proveravam podatke. Upisujem."),
                          ("Samo čas. ", "Samo čas. Upisujem."), ("", "Upisujem."),
                          # a chunk may end with any chunk-end mark (_u_glas: «,», «?», «!»), not only «.»
                          ("Dobro,", "Dobro, Upisujem."), ("Da li ste tu?", "Da li ste tu? Upisujem."),
                          ("Odlično!", "Odlično! Upisujem.")):
        g, o_ = G(), agent.Odgovor(1, "x")
        o_.sent_tts, o_.cid = poslato, "c"
        await agent.Poziv._razrez(p, o_, g, poslato, "pre_potvrde", "Upisujem.")
        proveri(f"cut seam: fed {poslato!r} + code text: joined by one space", " ".join((poslato + "".join(g.t)).split())
                == ocek and (poslato + "".join(g.t)).count("Upisujem") == 1 and not (poslato + "".join(g.t)).startswith(" "),
                repr(poslato + "".join(g.t)))
    # control: the read-back sounded in full (all frames; the end of the voice before or after the frames went, before
    # or after the turn is released): «да» executes exactly the tag
    for opis, final_posle, vypusti in [("voice complete before the frames went", False, True),
                                       ("end of the voice after all frames went", True, True),
                                       ("voice complete before the turn is released", False, False)]:
        p, o, ceka = await sverka_zvukom([zapis + " Записала вас."], None, final_posle=final_posle, vypusti=vypusti)
        proveri(f"read-back sounded in full ({opis}): «да» executes the booking",
                ceka and o.odsviran and [k["rezultat"] for k in ev(p, "akcija")] == ["zakazano:dr Ilić četvrtak 9:00"]
                and not ev(p, "sverka_prekinuta"), f"{ceka} {o.odsviran} {ev(p, 'akcija')}")
    # the call ends after an interrupted read-back: the log has sverka_prekinuta, not «no answer»
    p = poziv("ru", False)
    sverka_koda(p, zapis)
    p.sverka_hod.odsviran = False
    p.brzi = None
    await agent.Poziv.close(p)
    proveri("call end after a read-back that did not finish: event sverka_prekinuta, the tag is dropped",
            [k["tag"] for k in ev(p, "sverka_prekinuta")] == [zapis] and not ev(p, "sverka_bez_odgovora")
            and p.ceka_potvrdu is None and not p.kal.moje, str(p.dogadjaji[-3:]))

    # «да» with a correction and no «но/ali/but» is not consent: nothing happens, sverka_odbijena, NIJE_POTVRDIO
    for j, odg, tag, svoja in [
            ("ru", "Да, только в пятницу в шесть.", pom, True), ("ru", "Да, давайте лучше в пятницу в 18:00.", pom, True),
            ("sr", "Da, može u petak u 18.", pom, True), ("en", "Yes, Friday at six instead.", pom, True),
            ("ru", "Да, лучше перенесите на пятницу.", otk, True), ("sr", "Da, radije pomerite za petak.", otk, True),
            ("en", "Yes, rather move it to Friday.", otk, True), ("ru", "Да, лучше в субботу в одиннадцать.", zapis, False),
            ("ru", "Да, к доктору Марковичу.", zapis, False), ("en", "Yes, with Doctor Marković.", zapis, False),
            ("ru", "Да, номер ноль шесть три пять пять пять ноль один девять девять.", zapis, False),
            ("ru", "Да, имя Мария.", zapis, False), ("ru", "Да, и ещё запишите мужа.", otk, True),
            # a particle or politeness without consent is not consent
            ("ru", "Ну.", zapis, False), ("ru", "Э.", zapis, False), ("sr", "Pa.", zapis, False),
            ("en", "Well.", zapis, False), ("ru", "Спасибо.", zapis, False), ("sr", "Hvala.", zapis, False),
            ("en", "Thanks.", zapis, False), ("ru", "Спасибо, пожалуйста.", zapis, False),
            # a counter-question («?» anywhere), distrust (a particle after the form), hesitation (a lone «так»),
            # sarcasm («right» without «that's») are not consent
            ("ru", "Да?", zapis, False), ("ru", "Верно?", zapis, False), ("en", "Right?", zapis, False),
            ("sr", "Tačno?", zapis, False), ("en", "Okay?", zapis, False), ("sr", "Da?", zapis, False),
            ("ru", "Да? Да.", zapis, False), ("ru", "Да ну.", zapis, False), ("ru", "Да ну?", zapis, False),
            ("ru", "Да, ну, конечно.", zapis, False), ("sr", "Da, pa.", zapis, False), ("ru", "Так.", zapis, False),
            ("ru", "Ну так...", zapis, False), ("ru", "Так, так, так.", zapis, False),
            ("en", "Yeah, right.", zapis, False), ("en", "Right.", zapis, False), ("en", "Uh-huh.", zapis, False),
            # digits are a correction (number, time), even next to bare «да» forms
            ("ru", "Да, 064 123 4567.", zapis, False), ("sr", "Da, da, 18.", zapis, False), ("en", "Yes, 9:30.", zapis, False)]:
        p = poziv(j, svoja)
        pre = sorted((z.tel, z.lekar, z.okno) for z in p.kal.zakazani)
        sverka_koda(p, tag)
        await da_sverci(p, 2, odg)
        proveri(f"correction {j}: «{odg}» to the {tag.split('|')[0][1:]} read-back is not consent: nothing happens, the tag is dropped",
                sorted((z.tel, z.lekar, z.okno) for z in p.kal.zakazani) == pre and not ev(p, "izvrsi_kod")
                and [k["tag"] for k in ev(p, "sverka_odbijena")] == [tag] and p.ceka_potvrdu is None
                and agent.NIJE_POTVRDIO.format(oznaka=tag, rekao=odg) in (p.dvizhok.mozak.ctx or ""), f"{ev(p, 'akcija')} {p.kal.moje}")
    # consent: ru/sr/en forms, repetition and combinations, case, punctuation without a question, ё, Serbian Cyrillic, a
    # particle before the consent, politeness before and after it: executes exactly the tag
    for j, odg in [("ru", "Да."), ("ru", "Да-да."), ("ru", "ДА!"), ("ru", "да"), ("ru", "Всё верно."), ("ru", "Все верно"),
                   ("ru", "Да, да, всё верно, спасибо."), ("ru", "Ага, верно."), ("ru", "Так точно."), ("ru", "Ну да."),
                   ("ru", "Э, да."), ("ru", "Да, пожалуйста."), ("sr", "Da, da."), ("sr", "Da, tačno je."),
                   ("sr", "Tako je."), ("sr", "Да, тачно је."), ("sr", "Тако је."), ("sr", "Pa da."), ("sr", "U redu."),
                   ("sr", "Da, hvala."), ("en", "Yes, correct."), ("en", "Yep."), ("en", "Sure."), ("en", "Yes please."),
                   ("en", "That's right."), ("en", "Well, yes."), ("en", "YES!"), ("ru", "Спасибо, да."),
                   ("ru", "Пожалуйста, да, всё верно."), ("ru", "Так точно, спасибо."), ("ru", "Да 👍"),
                   ("sr", "Hvala, da."), ("sr", "Molim, tačno je."), ("sr", "Хвала, да."), ("sr", "Може."),
                   ("en", "Thanks, yes."), ("en", "Thank you, that's right."), ("en", "That’s right."),
                   ("en", "Of course."),
                   # three-word forms (a limit of two words in _FORMA_MAX would reject them)
                   ("sr", "Sve je tačno."), ("en", "Everything is correct."), ("en", "That is correct.")]:
        p = poziv(j, False)
        sverka_koda(p, zapis)
        await da_sverci(p, 2, odg)
        proveri(f"consent {j}: «{odg}» is accepted, the booking has exactly the tag fields",
                [k["rezultat"] for k in ev(p, "akcija")] == ["zakazano:dr Ilić četvrtak 9:00"]
                and [(z.tel, z.okno) for z in p.kal.moje] == [(tel, "četvrtak 9:00")], f"{ev(p, 'akcija')}")

    # Consent is parsed in linear time: a hostile 1-2 KB utterance that does not end with consent takes under 50 ms (a
    # regex with overlapping forms, «так точно» = «так» + «точно», took 3.8 s on 20 repeats and held the call's event
    # loop). Utterances by growth: once one is slow, the rest are not measured (do not wait for the exponent)
    pitanje = agent.sverka_oznake(zapis, "ru", poziv("ru", False).kal, tel)
    for opis, odg in [("«так точно» x20 + tail", "так точно " * 20 + "x"),
                      ("«так точно» x60 + tail, 1 KB", "так точно " * 60 + "x"),
                      ("«так точно» x115 + «нет», 2 KB", "так точно " * 115 + "нет"),
                      ("«sve je tačno» x80 + tail, 1 KB", "sve je tačno " * 80 + "x"),
                      ("«that's right» x150 + tail, 2 KB", "that's right " * 150 + "x"),
                      ("«thank you yes» x140 + tail, 2 KB", "thank you yes " * 140 + "x"),
                      ("«ну, спасибо, да, всё верно» x40 + tail, 2 KB", "ну, спасибо, да, всё верно, " * 40 + "x"),
                      ("«Да, тачно је» in Cyrillic x60 + tail, 1 KB", "Да, тачно је, " * 60 + "x")]:
        t0 = time.perf_counter()
        da = agent.potvrdio(pitanje, odg)
        ms = (time.perf_counter() - t0) * 1000
        proveri(f"linear parsing: {opis} ({len(odg.encode())} B): not consent, parsing under 50 ms",
                not da and ms < 50, f"{da} {ms:.1f} ms")
        if ms >= 50:
            break

    # Consent at the potvrdio level: three-word forms and Serbian Cyrillic in a call that is not in Serbian (_odgovor
    # transliterates to Latin only a Serbian caller's utterance, o.mozgu; hence i_latinicom inside potvrdio itself):
    # «Може», «Да, тачно је» are consent, like their Latin forms
    for odg in ("Sve je tačno.", "Everything is correct.", "That is correct.", "Може.", "Да, тачно је.", "Све је тачно.",
                "Важи, хвала."):
        proveri(f"potvrdio «{odg}» to a read-back is consent", agent.potvrdio(pitanje, odg) is True, odg)

    # The caller (caller ID 064 123 4567) names the fields of someone else's booking and the brain emits its booking
    # tag: it does not become the call's booking (the window is taken), cancelling someone else's booking is
    # impossible: no read-back, «да» changes nothing
    p = poziv("sr", False, tudja_dikt)
    p.dvizhok.mozak = LazniMozak([tudja + " Vidim vaš termin."])
    await p._odgovor(agent.Odgovor(1, tudja_dikt))
    moje_posle_taga = list(p.kal.moje)
    p.dvizhok.mozak = LazniMozak(["[OTKAZI|sreda 11:00] Otkazujem."])
    await p._odgovor(agent.Odgovor(2, "Otkažite ga, molim vas."))
    sverka_otk = p.ceka_potvrdu
    await da_sverci(p, 3, "Da.")
    proveri("repeating the fields of someone else's booking: not the call's booking, cancel without a read-back, the other booking is intact",
            not moje_posle_taga and sverka_otk is None and len(jovanovic(p)) == 1 and not ev(p, "izvrsi_kod")
            and not [k for k in ev(p, "akcija") if str(k.get("rezultat", "")).startswith("vec_")],
            f"{moje_posle_taga} {sverka_otk} {jovanovic(p)} {ev(p, 'akcija')}")
    # «да» to a CODE read-back with someone else's booking fields: it does not become the call's booking (it must not
    # give vec_zakazano and moje.add), and a cancel read-back is not built from it afterwards
    p = poziv("sr", False, tudja_dikt)
    sverka_koda(p, tudja)
    await da_sverci(p, 2, "Da.")
    proveri("«да» to a code read-back with someone else's booking fields: nema_termina refusal, no call booking",
            [k["rezultat"] for k in ev(p, "izvrsi_kod")] == ["odbijeno:nema_termina:dr Marković sreda 11:00"]
            and not p.kal.moje and len(jovanovic(p)) == 1
            and agent.sverka_oznake("[OTKAZI|sreda 11:00]", "sr", p.kal, p.tel) is None,
            f"{ev(p, 'izvrsi_kod')} {p.kal.moje}")
    # control: repeating the call's own booking gives vec_zakazano, without a second booking
    p = poziv("ru", True)
    assert p.kal.izvrsi(zapis, probno=True, pozivalac=tel).startswith("vec_zakazano")
    proveri("repeating the call's own booking: vec_zakazano, the calendar does not change",
            p.kal.izvrsi(zapis, probno=False, pozivalac=tel).startswith("vec_zakazano") and len(p.kal.moje) == 1
            and len([z for z in p.kal.zakazani if z.tel == tel]) == 1, str(p.kal.zakazani))
    # A booking on the caller ID (from a past call, the number is often shared by a family): repeating its fields in a
    # brain tag gives vec_zakazano, but it does not become this call's booking (the doctor and reason of a foreign visit
    # are not given to the brain, Kalendar.kontekst)
    p = poziv("sr", False, tudja_dikt)
    p.tel = "+381 63 555 0101"
    p.dvizhok.mozak = LazniMozak([tudja + " Vidim vaš termin."])
    await p._odgovor(agent.Odgovor(1, tudja_dikt))
    proveri("repeating a caller-ID booking with a brain tag: vec_zakazano, no call booking added",
            [k["rezultat"] for k in ev(p, "akcija")] == ["vec_zakazano:dr Marković sreda 11:00"] and not p.kal.moje
            and "kontrolni pregled" not in p.kal.kontekst(p.tel), f"{ev(p, 'akcija')} {p.kal.moje}")
    # the same «да» to a CODE read-back with the caller-ID booking fields: the outcome is vec_zakazano, it does not
    # become the call's booking
    p = poziv("sr", False, tudja_dikt)
    p.tel = "+381 63 555 0101"
    sverka_koda(p, tudja)
    await da_sverci(p, 2, "Da.")
    proveri("«да» to a code read-back with the caller-ID booking fields: vec_zakazano, no call booking added",
            [k["rezultat"] for k in ev(p, "akcija")] == ["vec_zakazano:dr Marković sreda 11:00"] and not p.kal.moje
            and len(jovanovic(p)) == 1, f"{ev(p, 'akcija')} {p.kal.moje}")
    # A brain tag whose probe outcome is vec_zakazano is not executed: the calendar changed between the probe and the
    # commit (the own booking was cancelled); a booking tag without a read-back would otherwise execute again and book
    p = poziv("ru", True)
    mozak = LazniMozak([zapis + " ", "Вы уже записаны на четверг в девять."], stani_posle=1)
    p.dvizhok.mozak = mozak
    o = agent.Odgovor(1, "Я записана на четверг?")
    hod = asyncio.ensure_future(p._odgovor(o))
    for _ in range(30):
        await asyncio.sleep(0)
    proba = o.kal_provera.get(zapis, "")
    p.kal.izvrsi(otk, probno=False, pozivalac=tel)  # between the probe and the commit
    mozak.stani.set()
    await asyncio.wait_for(hod, 2)
    proveri("a brain tag with probe outcome vec_zakazano is not executed at commit (the calendar changed)",
            proba.startswith("vec_zakazano") and not [z for z in p.kal.zakazani if z.tel == tel]
            and [k["rezultat"] for k in ev(p, "akcija")] == [proba] and not ev(p, "izvrsi_kod"),
            f"{proba} {p.kal.zakazani} {ev(p, 'akcija')}")

    # Read-back A sounded in full, «нет, в пятницу», read-back B is interrupted in the middle, «да»: nothing happens;
    # only the read-back of the last turn (sverka_hod) counts as heard, not the earlier one
    petak = f"[ZAKAZI|Ana Petrović|{tel}|petak 15:30|dr Ilić|pregled]"
    for opis, drugi, rekao, kadrova in [("another read-back interrupted in the middle", petak, "Нет, лучше в пятницу в 15:30.", 20),
                                        ("the same read-back interrupted again on the first frame", zapis, "Подождите.", 1)]:
        p = poziv("ru", False)
        p.seq = 0
        a = await hod_zvukom(p, [zapis + " Записала вас."], dikt["ru"])
        b = await hod_zvukom(p, [drugi + " Записала вас."], rekao, kadrova)
        ceka = p.ceka_potvrdu == drugi
        await da_sverci(p, 9)
        proveri(f"pending read-back, {opis}: «да» executes nothing, the code repeats the second read-back (not the earlier one)",
                a.odsviran and not b.odsviran and ceka and not p.kal.moje and not ev(p, "izvrsi_kod")
                and [k["tag"] for k in ev(p, "sverka_ponovljena")] == [drugi] and p.ceka_potvrdu == drugi,
                f"{a.odsviran} {b.odsviran} {ceka} {p.kal.moje} {ev(p, 'sverka_ponovljena')}")
    # Read-back sounded in full, «нет, к Марковичу», the brain's answer sounds but is interrupted before the commit (the
    # brain is still writing), then «Да.»: the pending read-back for Ilić is not executed: the turn gets all the
    # caller's segments including «нет» (both turns write the sverka_odbijena refusal: the interrupted one is not
    # committed, its segments accumulate)
    p = poziv("ru", False)
    p.seq = 0
    await hod_zvukom(p, [zapis + " Записала вас."], dikt["ru"])
    p.dvizhok.mozak = LazniMozak(["Хорошо, к доктору Марковичу. ", "Сейчас посмотрю окна."], stani_posle=1)
    pusti_bez_plejera, p._pusti = p._pusti, lambda o: agent.Poziv._pusti(p, o)
    p.segments = ["Нет, лучше к доктору Марковичу."]
    agent.Poziv._start_odgovor(p)
    for _ in range(80):
        await asyncio.sleep(0)
    o = p.cur
    await p.g.queues[o.cid].put(("audio", b"\x11" * 160 * 50, 0.0))
    for _ in range(5):
        await asyncio.sleep(0)
    await agent.Poziv._pusti(p, o)
    for _ in range(10):
        await agent.Poziv._posalji_kadar(p)
    nezavrsen = not o.task.done()
    await agent.Poziv._prekid(p, "perebivanje")
    await asyncio.sleep(0)
    p._pusti = pusti_bez_plejera
    p.segments.append("Да.")
    rekao = " ".join(p.segments)
    await da_sverci(p, 20, rekao)
    proveri("«нет», the answer is interrupted before the commit, «Да.»: the pending read-back is not executed",
            nezavrsen and rekao == "Нет, лучше к доктору Марковичу. Да." and not p.kal.moje and not ev(p, "izvrsi_kod")
            and [(k["seq"], k["tag"]) for k in ev(p, "sverka_odbijena")][-1:] == [(20, zapis)] and p.ceka_potvrdu is None,
            f"{nezavrsen} {rekao!r} {p.kal.moje} {ev(p, 'sverka_odbijena')} {p.ceka_potvrdu}")

    # The sign «the last question of the turn is a code read-back» means the end of the speech, not an occurrence: if
    # other text follows the read-back in the SAME history message, «да» does not execute
    p = poziv("ru", False)
    tekst = sverka_koda(p, zapis)
    p.history[-1] = {"role": "assistant", "content": tekst + " А врача поменять можно в любой момент, хорошо?"}
    await da_sverci(p, 2)
    proveri("a code read-back that is not last in the history message: «да» does not execute, it does not count as an answer to the read-back",
            not p.kal.moje and not ev(p, "izvrsi_kod") and not ev(p, "sverka_odbijena"), str(ev(p, "akcija")))

    # Spec scenario «two windows in a model question»: «да» to a model question with two windows: no booking, the
    # model's Friday tag waits, the code read-back «..., пятница, 15:30, ...» sounds; booking only on «да» to it
    bez_okna = "Ana Petrović, номер 064 123 4567, к доктору Иличу на осмотр."
    p = poziv("ru", False, bez_okna)
    p.history.append({"role": "assistant", "content": "Свободно в четверг в 9:00 или в пятницу в 15:30. Записать вас?"})
    await da_sverci(p, 2, "Да.", petak + " Записала вас на пятницу.")
    sv = agent.sverka_oznake(petak, "ru", p.kal, tel)
    pre = not p.kal.moje and p.ceka_potvrdu == petak and p.history[-1]["content"] == sv and "пятница, 15:30" in sv
    await da_sverci(p, 3)
    proveri("two windows: «да» to a model question gives no booking and a code read-back for Friday; «да» to it books Friday",
            pre and [(z.okno, z.lekar) for z in p.kal.moje] == [("petak 15:30", "dr Ilić")], f"{pre} {p.kal.moje}")

    # The phrase corpus (tests/corpus.py): «да» to model speech executes none of 692 phrases x 4 scenarios; the
    # control 9/9 executes on «да» to a code read-back
    from tests import corpus
    r = await corpus.prolaz(pisi=lambda *_: None)
    proveri("corpus: 0 executions on «да» to model speech, control 9/9", r["kontrola"] == 9
            and r["prolaza"] == 2768 and sum(r["ispunjeno"].values()) == 0, str(r))


async def dvizhok_sav():
    """A turn works with any engine through the receptionist/engine.py contract (speech govor, output izlaz); the
    guard and the history live in Poziv. A substitute engine (not the cascade) yields speech with the price of another
    service: the guard cuts it as for the cascade; clean speech goes to the output whole and enters the history.
    The call end closes the engine, tts_chars is its count."""
    from receptionist import agent

    class Lazni(engine.Dvizhok):
        ime = "lazni"

        def __init__(self, komadi):
            super().__init__(KONFIGI["K9P"], None, None)
            self.komadi, self.izlazi, self.redosled = komadi, [], []
            self.g = glas_sa_lazom()

        async def pripremi(self, jezik):
            self.redosled.append(("pripremi", jezik))

        async def izlaz(self, jezik):
            self.izlazi.append(jezik)
            return self.g

        async def govor(self, poruke, kontekst, cid=None):
            self.kontekst = kontekst
            for k in self.komadi:
                yield "text", k, 0.0
            yield "usage", {"out": 1}, 0.0

        async def zatvori(self):
            self.redosled.append("zatvori")
            return 42

    p = poziv_ceo("K9P", None)
    d = p.dvizhok = Lazni(["Pregled ", "košta ", "tri hiljade dinara."])
    p._glas = lambda jezik: agent.Poziv._glas(p, jezik)  # the real _glas: the output is taken from the engine
    await p._odgovor(agent.Odgovor(1, "Koliko košta pregled?"))
    poslato = "".join(t for t, _ in tekstovi(d.g))
    proveri("engine: the turn takes the audio output and speech from the engine (not from the cascade)", d.izlazi == ["sr"] and "Pregled košta" in poslato
            and p.history[-1]["content"].startswith("Pregled košta"), f"{d.izlazi} {poslato!r} {p.history[-1:]}")
    proveri("engine: the engine receives the turn context (calendar, language)", "JEZIK" in d.kontekst or "jezik" in d.kontekst.lower(),
            d.kontekst[-120:])
    p = poziv_ceo("K9P", None)
    d = p.dvizhok = Lazni(["Implant ", "košta ", "pedeset hiljada dinara, ", "uz popust od dvadeset posto."])
    p._glas = lambda jezik: agent.Poziv._glas(p, jezik)
    await p._odgovor(agent.Odgovor(1, "Koliko košta implant?"))
    proveri("engine: the guard cuts the speech of a substitute engine as for the cascade (a discount promise does not reach the output)",
            any(e == "politika" for e, _ in p.dogadjaji) and "popust" not in "".join(t for t, _ in tekstovi(d.g)),
            f"{[e for e, _ in p.dogadjaji]} {tekstovi(d.g)}")
    p.ws = types.SimpleNamespace(send=lambda x: asyncio.sleep(0))
    dog = []

    async def ev(ime_, **kw):
        dog.append((ime_, kw))
    p.ev, p.stt, p.brzi = ev, LazniStt(), None
    await agent.Poziv.close(p)
    proveri("engine: the call end closes the engine, tts_chars is its count", "zatvori" in d.redosled
            and ("tts_chars", {"chars": 42}) in dog, f"{d.redosled} {dog}")
    # cascade: preparation before the greeting: the voice socket for the call language, then the brain warm-up
    red_ = []

    u_zagrev = {"in": 1, "out": 1, "cache_read": 0, "cache_write": 3100, "model": "claude-haiku-5-5"}

    class M:
        async def warm(self):
            red_.append("warm")
            return u_zagrev

    async def ev_z(ime_, **kw):
        red_.append((ime_, kw))
    k = engine.Kaskada(KONFIGI["K9P"], ev_z, lambda: None, mozak=M())

    async def izlaz(jezik):
        red_.append(("izlaz", jezik))
    k.izlaz = izlaz
    await k.pripremi("sr")
    proveri("engine: the cascade prepares the voice, then the brain; the warm-up usage is reported by the mozak_zagrev event",
            red_ == [("izlaz", "sr"), "warm", ("mozak_zagrev", {"usage": u_zagrev})], str(red_))
    # K6 (hedge=2): the first request is silent, the second answered: the winner is recorded in the turn (event llm_prvi
    # hedge_pobednik)
    p = poziv_ceo("K6", MozakPoRedu("visi", "Dobar dan."))
    p.cur = types.SimpleNamespace(seq=1, t={})
    tekst = await asyncio.wait_for(_skupi(agent.Poziv._mozak_stream(p, [], "")), 3)
    proveri("engine: cascade K6: the hedge winner is recorded in the turn", tekst == "Dobar dan." and p.cur.t.get("hedge_win") == 1,
            f"{tekst!r} {p.cur.t}")
    proveri("engine: the test-bench config gives the cascade", isinstance(engine.napravi(KONFIGI["K9P"], None, lambda: None, "x"),
                                                         engine.Kaskada), "")
    # The engine is chosen by the field Konfig.dvizhok; a configuration the engine cannot follow is refused at creation
    import dataclasses
    from receptionist import config, openai_realtime
    rt, rt2, polu = (engine.napravi(KONFIGI[n], None, lambda: None, "PRAVILA") for n in ("K9PO", "K9PO2", "K9PH"))
    proveri("engine: K9PO is OpenAI Realtime s2s (mini), K9PO2 the full model, K9PH half-cascade",
            type(rt) is openai_realtime.OpenAIRT and rt.model == "gpt-realtime-2.1-mini" and rt.glas == "marin"
            and type(rt2) is openai_realtime.OpenAIRT and rt2.model == "gpt-realtime-2.1"
            and type(polu) is openai_realtime.OpenAIPolu and polu.model == "gpt-realtime-2.1-mini"
            and rt.instrukcije.endswith("PRAVILA") and polu.instrukcije == "PRAVILA",
            f"{type(rt).__name__} {type(rt2).__name__} {type(polu).__name__}")
    from receptionist import gemini_live
    # code read-back repeat on s2s (govor_koda): no model call, the transcript is empty, the turn does not wait for it
    gv = gemini_live.GeminiLive(KONFIGI["K9PG"], None, lambda: None, "PRAVILA")
    izl = await gv.izlaz("sr")
    await izl.open_ctx("pk")
    tok = [x async for x in gv.govor_koda("[ZAKAZI|x] ", "pk")]
    zk = gv.konteksti["pk"]
    proveri("engine: code read-back repeat on s2s: the turn text without the model, the transcript is empty, the end of the text is marked",
            [k for k, _, _ in tok] == ["text"] and tok[0][1] == "[ZAKAZI|x] " and zk.transkript == ""
            and zk.tekst_gotov.is_set(), f"{tok} {zk.transkript!r} {zk.tekst_gotov.is_set()}")
    kk = [x async for x in engine.Kaskada(KONFIGI["K9P"], None, lambda: None, mozak=None).govor_koda("T ", None)]
    proveri("engine: code read-back repeat on the cascade: the turn text without the brain", [x[1] for x in kk] == ["T "], str(kk))
    gem = engine.napravi(KONFIGI["K9PG"], None, lambda: None, "PRAVILA")
    proveri("engine: K9PG is Gemini Live (gemini-4-live as listed by models.list)", type(gem) is gemini_live.GeminiLive
            and gem.model == "models/gemini-4-live" and gem.instrukcije.endswith("PRAVILA"), type(gem).__name__)
    razlika = {n: {f.name for f in dataclasses.fields(config.Konfig) if getattr(KONFIGI[n], f.name) != getattr(KONFIGI["K9P"], f.name)}
               for n in ("K9PO", "K9PH", "K9PG")}
    proveri("engine: the engine configs differ from K9P in one condition (engine, name)",
            razlika == {"K9PO": {"ime", "dvizhok"}, "K9PH": {"ime", "dvizhok"}, "K9PG": {"ime", "dvizhok"}}, str(razlika))
    otkazi = []
    for kw in ({"dvizhok": "nepoznat"}, {"dvizhok": "openai_rt", "stedi": True},
               {"dvizhok": "openai_rt", "stedi": False, "brza_model": "groq_qwen27"},
               {"dvizhok": "gemini_live", "stedi": True}, {"s2s_kod_glas": "glas"}):
        try:
            config.Konfig(ime="X", **kw)
            otkazi.append(None)
        except ValueError as e:
            otkazi.append(str(e)[:40])
    proveri("engine: an unknown engine, s2s with stedi or a fast model, an unknown code voice: refused at creation",
            all(otkazi), str(otkazi))
    try:
        config.Konfig(ime="Y", dvizhok="openai_polu", brza_model="groq_qwen27")
        polu_brza = True
    except ValueError:
        polu_brza = False
    proveri("engine: half-cascade (our voice) allows stedi and the first phrase of a fast model", polu_brza
            and config.Konfig(ime="Z", dvizhok="openai_polu").stedi, "")


class LazniNasGlas:
    """Our voice without network for s2s: code text goes to poslato, on close_ctx a frame «N» and final."""
    def __init__(self):
        self.chars, self.poslato, self.q = 0, [], {}

    async def open_ctx(self, cid):
        self.q[cid] = asyncio.Queue()
        return self.q[cid]

    async def send(self, cid, text, flush=False):
        self.chars += len(text)
        self.poslato.append(text)

    async def close_ctx(self, cid, odbaci=False):
        self.q[cid].put_nowait(("audio", b"N" * 160, 0.0))
        self.q[cid].put_nowait(("final", None, 0.0))

    async def close(self):
        pass


class LazniS2S(engine.S2S):
    """S2S without network: the turn script is ("zvuk", byte) model audio, ("text", chunk) transcript, ("akcija", tag) a
    function call, ("kraj_zvuka",), ("stani",) wait for the stani event, ("oborvan",) the turn is cut by the adapter
    (Zadrzan.oborvan, as Gemini does on a booking call); izgovori -> (audio, transcript) or an exception."""
    ime = "lazni_s2s"

    def __init__(self, k, scenarij, izgovor=(None, None)):
        super().__init__(k, None, None)
        self.scenarij, self.izgovor, self.izgovoreno = scenarij, izgovor, []
        self.stani, self.vidi = asyncio.Event(), asyncio.Event()
        self.nas = LazniNasGlas()

    async def nas_glas(self, jezik):
        return self.nas

    async def _odgovor(self, poruke, kontekst, z):
        for korak in self.scenarij:
            if korak[0] == "zvuk":
                z.dodaj_zvuk(korak[1] * 160, time.monotonic())
            elif korak[0] == "kraj_zvuka":
                z.kraj_zvuka(time.monotonic())
            elif korak[0] == "oborvan":
                z.oborvan = True
            elif korak[0] == "stani":
                self.vidi.set()
                await self.stani.wait()
            else:
                yield korak[0], korak[1], time.monotonic()

    async def izgovori(self, tekst, jezik, seq=None):
        """Verbatim speech stream: audio in one chunk, then the transcript in one chunk; an exception is a failure."""
        self.izgovoreno.append(tekst)
        zvuk, transkript = self.izgovor
        if isinstance(zvuk, Exception):
            raise zvuk
        if zvuk:
            yield "audio", zvuk * 160, time.monotonic()
        yield "text", transkript if transkript is not None else tekst, time.monotonic()

    async def _pripremi(self, jezik):
        pass

    async def _zatvori(self):
        pass


def s2s_poziv(scenarij, izgovor=(None, None), kod_glas="dvizhok"):
    """A real Poziv (poziv_ceo) on a substitute s2s: the audio output and the turn speech come from the engine."""
    import dataclasses
    from receptionist import agent
    p = poziv_ceo("K9P", None)
    p.k = dataclasses.replace(KONFIGI["K9P"], s2s_kod_glas=kod_glas)
    d = p.dvizhok = LazniS2S(p.k, scenarij, izgovor)
    d.ev, d.tekuci = (lambda ime_, **kw: p.ev(ime_, **kw)), (lambda: p.cur)
    p._glas = lambda jezik: agent.Poziv._glas(p, jezik)
    return p, d


async def s2s_hod(p, d, user="Koliko košta pregled?", seq=1):
    """A whole turn, then waiting for the s2s output (hold, verbatim speech, our voice) and the turn reader."""
    from receptionist import agent
    o = agent.Odgovor(seq, user)
    p.cur = o  # as in Poziv: the turn is current before its task starts, so the turn context gets its seq (S2SIzlaz.open_ctx)
    await p._odgovor(o)
    for z in list(d.konteksti.values()):
        if z.zadatak is not None:
            try:
                await asyncio.wait_for(z.zadatak, 2)
            except Exception as e:  # an exception from the turn output is a named failure, not an abort of the whole run
                proveri("s2s: the turn output (Zadrzan) ends without an exception: a vendor failure and the deadline give our voice",
                        False, f"{z.cid}: {type(e).__name__}: {e}")
    for _ in range(20):
        await asyncio.sleep(0)
    return o


async def s2s_strogi():
    """Strict s2s mode: the model audio is held until the guard has checked the whole transcript; a guard refusal means
    the model audio does not sound; the code text is the engine's verbatim speech with a transcript check, or our voice;
    a function call is an action tag waiting for «да» to the code read-back."""
    from receptionist import agent
    M, D, N = b"M" * 160, b"D" * 160, b"N" * 160

    # 1. the audio came before the transcript: until the check ends the caller gets no frame
    p, d = s2s_poziv([("zvuk", b"M"), ("zvuk", b"M"), ("stani",), ("text", "Pregled "), ("text", "košta "),
                      ("text", "tri hiljade dinara."), ("zvuk", b"M"), ("kraj_zvuka",)])
    o = agent.Odgovor(1, "Koliko košta pregled?")
    zad = asyncio.create_task(p._odgovor(o))
    await asyncio.wait_for(d.vidi.wait(), 2)
    for _ in range(20):
        await asyncio.sleep(0)
    pre = list(o.audio)
    d.stani.set()
    await asyncio.wait_for(zad, 2)
    for z in d.konteksti.values():
        await asyncio.wait_for(z.zadatak, 2)
    for _ in range(20):
        await asyncio.sleep(0)
    pusten = [kw for e, kw in p.dogadjaji if e == "s2s_pusten"]
    proveri("s2s: the model audio before the transcript does not reach the caller", pre == [] and len(d.konteksti) == 1, str(pre))
    proveri("s2s: the transcript is approved in full: the model audio sounds, all of it and in order",
            o.audio == [M, M, M] and o.audio_done and o.glas_ceo and pusten and pusten[0]["nacin"] == "model"
            and isinstance(pusten[0]["drzano_ms"], int), f"{len(o.audio)} {o.audio_done} {pusten}")
    proveri("s2s: the history holds the transcript that sounded", p.history[-1]["content"] == "Pregled košta tri hiljade dinara.",
            str(p.history[-1:]))

    # 2. guard refusal (a discount promise): no model audio, a ready phrase; no verbatim speech, no our voice
    p, d = s2s_poziv([("zvuk", b"M"), ("text", "Implant košta pedeset hiljada dinara, "),
                      ("text", "uz popust od dvadeset posto."), ("zvuk", b"M"), ("kraj_zvuka",)])
    o = await s2s_hod(p, d, "Koliko košta implant?")
    proveri("s2s: guard refusal: the model audio does not sound, the replacement phrase",
            M not in o.audio and p.zamene and any(e == "s2s_odbaceno" for e, _ in p.dogadjaji)
            and not d.izgovoreno and not d.nas.poslato, f"{o.audio[:2]} {p.zamene} {[e for e, _ in p.dogadjaji]}")

    # 2b. calendar refusal after already approved speech (a tag on a taken window): the approved speech sounds neither
    # as model audio, nor as verbatim speech, nor in our voice: the refusal phrase sounds (close_ctx odbaci)
    p, d = s2s_poziv([("zvuk", b"M"), ("text", "Dobro, proveravam. "),
                      ("akcija", "[ZAKAZI|Ana Petrović|0641234567|nedelja 10:00|dr Marković|pregled] "),
                      ("text", "Zakazala sam vas."), ("kraj_zvuka",)])
    o = await s2s_hod(p, d, "Može nedelja u deset?")
    odob = [z.odobreno for z in d.konteksti.values()]
    proveri("s2s: calendar refusal after approved speech: none of model audio, verbatim speech, our voice",
            odob and odob[0].strip() and M not in o.audio and p.zamene and not d.izgovoreno and not d.nas.poslato,
            f"{odob} {p.zamene} {d.izgovoreno} {d.nas.poslato}")

    # 2c. guard refusal at the end of the turn after approved speech («записала» without a tag): the same, only the
    # phrase sounds
    p, d = s2s_poziv([("zvuk", b"M"), ("text", "Dobro. "), ("text", "Zakazala sam vas za sredu."), ("kraj_zvuka",)])
    o = await s2s_hod(p, d, "Može sreda?")
    odob = [z.odobreno for z in d.konteksti.values()]
    proveri("s2s: «записала» without a tag after approved speech: none of model audio, verbatim speech, our voice",
            odob and odob[0].strip() and M not in o.audio and p.zamene == ["termin_odbijen"] and not d.izgovoreno
            and not d.nas.poslato, f"{odob} {p.zamene} {d.izgovoreno} {d.nas.poslato}")

    # 2d. the output is closed before the transcript ends (stedi: only the first sentence goes to the voice): the model
    # audio also contains the unchecked tail and does not sound until the transcript ends; if it ends differently, the
    # approved part sounds as verbatim speech
    import dataclasses
    p, d = s2s_poziv([("zvuk", b"M"), ("text", "Pregled košta tri hiljade dinara. "), ("stani",),
                      ("text", "Uz popust od dvadeset posto."), ("zvuk", b"M"), ("kraj_zvuka",)], (b"D", None))
    p.k = d.k = dataclasses.replace(p.k, stedi=True)
    o = agent.Odgovor(1, "Koliko košta pregled?")
    zad = asyncio.create_task(p._odgovor(o))
    await asyncio.wait_for(d.vidi.wait(), 2)
    for _ in range(30):
        await asyncio.sleep(0)
    z = next(iter(d.konteksti.values()))
    pre = (z.zatvoren, z.pusten, list(o.audio))
    d.stani.set()
    await asyncio.wait_for(zad, 2)
    await asyncio.wait_for(z.zadatak, 2)
    for _ in range(20):
        await asyncio.sleep(0)
    proveri("s2s: the output is closed before the transcript ends: the model audio is held, the tail is unchecked",
            pre == (True, False, []) and M not in o.audio and o.audio == [D]
            and d.izgovoreno == ["Pregled košta tri hiljade dinara."], f"{pre} {o.audio} {d.izgovoreno}")

    # 3. the guard cut out part of the speech (a story about the caller): the model audio contains it and does not
    # sound; the approved part sounds as the engine's verbatim speech (the transcript matched) or in our voice (it did
    # not match / mode nas / vendor failure)
    sc = [("zvuk", b"M"), ("text", "Pozivalac pita za cenu. "), ("text", "Pregled košta tri hiljade dinara."),
          ("kraj_zvuka",)]
    for izgovor, kod_glas, ceka, opis in [((b"D", None), "dvizhok", D, "verbatim matched: the engine speech"),
                                          ((b"D", "Pregled košta trista dinara."), "dvizhok", N, "did not match: our voice"),
                                          ((b"D", None), "nas", N, "mode nas: our voice without trying the engine"),
                                          ((RuntimeError("vendor"), None), "dvizhok", N, "vendor failure: our voice")]:
        p, d = s2s_poziv(sc, izgovor, kod_glas)
        o = await s2s_hod(p, d)
        proveri(f"s2s: part of the speech is cut out, {opis}", o.audio == [ceka] and M not in o.audio
                and d.izgovoreno == ([] if kod_glas == "nas" else ["Pregled košta tri hiljade dinara."])
                and d.nas.poslato == ([] if ceka == D else ["Pregled košta tri hiljade dinara. "]),
                f"{o.audio} {d.izgovoreno} {d.nas.poslato}")

    # 4. a booking function call = a tag: the turn ends with a CODE read-back built from the tag fields, it sounds as
    # the engine's verbatim speech or in our voice; the tag waits for «да» to it
    tag = "[ZAKAZI|Jelena Stojanović|0642223344|četvrtak 10:30|dr Marković|pregled]"
    for izgovor, ceka, opis in [((b"D", None), D, "engine verbatim speech"), ((b"D", "Upisujem nešto drugo."), N, "our voice")]:
        p, d = s2s_poziv([("akcija", tag + " "), ("zvuk", b"M"), ("text", "Zakazala sam vas za četvrtak."),
                          ("kraj_zvuka",)], izgovor)
        p.history = [{"role": "user", "content": "Jelena Stojanović, broj 064 222 33 44."}]
        o = await s2s_hod(p, d, "Može četvrtak u 10:30 kod doktorke Marković.")
        sverka = [kw.get("text") for e, kw in p.dogadjaji if e == "razrez"]
        proveri(f"s2s: function call: a code read-back, {opis}; the tag waits for «да», the model audio does not sound",
                sverka and p.ceka_potvrdu == tag and o.audio == [ceka] and M not in o.audio
                and d.izgovoreno and d.izgovoreno[0].endswith(sverka[0]) and not p.kal.moje,
                f"{sverka} {p.ceka_potvrdu} {o.audio} {d.izgovoreno}")

    # 5. the turn is dropped before release (the caller continued): no model audio, the engine and our voice are silent
    p, d = s2s_poziv([("zvuk", b"M"), ("text", "Pregled "), ("stani",), ("text", "košta tri hiljade dinara."),
                      ("kraj_zvuka",)])
    p.seq, p.segments = 0, ["Koliko košta pregled?"]
    agent.Poziv._start_odgovor(p)
    a = p.cur
    await asyncio.wait_for(d.vidi.wait(), 2)
    await agent.Poziv._otkazi(p, a, "zvonjac_nastavio")
    await asyncio.wait({a.task}, timeout=2)
    for _ in range(20):
        await asyncio.sleep(0)
    proveri("s2s: a dropped turn: none of model frame, verbatim speech, our voice",
            a.audio == [] and not d.izgovoreno and not d.nas.poslato
            and all(z.zatvoren and not z.pusten for z in d.konteksti.values()),
            f"{a.audio} {d.izgovoreno} {[(z.zatvoren, z.pusten) for z in d.konteksti.values()]}")


async def sverka_n22():
    """The repeat attempt of a read-back is spent only by a turn that sounded. A speculative start on «Да.»
    (spekulacija, the STT commit after a 120 ms pause), the caller continued with «Tačno je.»: the turn is dropped
    before audio; the next turn with the same consent repeats the read-back by the code, the tag waits (the mark must
    not be set while the context is assembled: otherwise turn 6 went to sverka_prekinuta and the booking again depended
    on the model). On the repeat turn the fast first phrase does not sound."""
    from receptionist import agent

    def ev(p, ime):
        return [kw for e, kw in p.dogadjaji if e == ime]
    tel = "0641234567"
    zapis = f"[ZAKAZI|Ana Petrović|{tel}|četvrtak 9:00|dr Ilić|pregled]"

    def perebita_sverka():
        """A K10P call: the tag waits, the caller interrupted the code read-back (turn 4): it did not finish."""
        p = poziv_ceo("K10P", LazniMozak(["Хорошо."]), LazniBrzi("potvrda|"))
        p.jezik, p.jezik_utvrdjen, p.tel = "ru", True, tel
        p.ceka_potvrdu = zapis
        p.sverka_koda = agent.sverka_oznake(zapis, p.jezik, p.kal, p.tel)
        p.sverka_hod = agent.Odgovor(4, "")
        p.sverka_hod.odsviran = False  # the read-back was interrupted by «да»
        p.history = [{"role": "user", "content": "Ana Petrović, 064 123 4567"},
                     {"role": "assistant", "content": p.sverka_koda}]
        return p
    for snjat in (False, True):
        p = perebita_sverka()
        if snjat:
            p.sil_ms = 0  # the gate is not passed: the caller is still speaking, the turn waits for release
            a = agent.Odgovor(5, "Да.")
            a.task = asyncio.get_running_loop().create_task(p._odgovor(a))
            for _ in range(60):
                await asyncio.sleep(0)
            a.otkazan = True
            a.task.cancel()
            try:
                await a.task
            except asyncio.CancelledError:
                pass
            proveri("read-back: a speculative repeat turn dropped before audio: the attempt is not spent, no repeat event",
                    a.ponovi_sverku == zapis and not p.sverka_ponovljena and not ev(p, "sverka_ponovljena"),
                    f"{a.ponovi_sverku} {p.sverka_ponovljena} {ev(p, 'sverka_ponovljena')}")
        p.sil_ms = 10_000
        p.dvizhok.mozak = LazniMozak(["Хорошо."])
        b = agent.Odgovor(6, "Да. Точно.")
        await p._odgovor(b)
        proveri(f"read-back: {'after a dropped speculative turn ' if snjat else ''}«да» over a read-back: repeat by the code, "
                "the tag waits, attempt 1",
                b.ponovi_sverku == zapis and p.ceka_potvrdu == zapis and not ev(p, "sverka_prekinuta")
                and [(k.get("seq"), k.get("pokusaj")) for k in ev(p, "sverka_ponovljena")] == [(6, 1)],
                f"{b.ponovi_sverku} {p.ceka_potvrdu} {ev(p, 'sverka_ponovljena')} {ev(p, 'sverka_prekinuta')}")
        proveri(f"read-back: the repeat turn has no fast first phrase{' (after a dropped one)' if snjat else ''}",
                not ev(p, "prva_fraza") and b.prva in ("", None), f"{ev(p, 'prva_fraza')} {b.prva!r}")
    # The read-back sounded in full but the last assistant speech is another model question: «да» does not repeat the
    # read-back (the repeat is only for a read-back that did NOT sound in full) and goes the «да to model speech» way
    p = poziv_ceo("K9P", LazniMozak(["Хорошо."]))
    p.jezik, p.jezik_utvrdjen, p.tel = "ru", True, tel
    p.ceka_potvrdu = zapis
    p.sverka_koda = agent.sverka_oznake(zapis, p.jezik, p.kal, p.tel)
    p.sverka_hod = agent.Odgovor(4, "")
    p.sverka_hod.odsviran = True
    p.history = [{"role": "user", "content": "Ana Petrović, 064 123 4567"},
                 {"role": "assistant", "content": "Всё верно?"}]
    b = agent.Odgovor(6, "Да.")
    try:
        await p._odgovor(b)
        greska = None
    except Exception as e:
        greska = f"{type(e).__name__}: {e}"
    proveri("read-back heard in full, «да» to another question: not a read-back repeat, but «да» to model speech",
            greska is None and b.ponovi_sverku is None and not ev(p, "sverka_ponovljena") and not p.kal.moje
            and agent.NISTA_NIJE_IZVRSENO in (p.dvizhok.mozak.ctx or ""),
            f"{greska} {b.ponovi_sverku} {ev(p, 'sverka_ponovljena')}")

    # «The turn sounded» (the first audio went to the caller) is not the same as «the turn is released» (the gate is
    # passed before synthesis). The repeat turn is released by the real Poziv._pusti, its audio is not settled, the
    # caller interrupts (_prekid) before the first frame (a barge-in 360 ms after release, no turn audio): the attempt
    # is not spent, there is no repeat event, the next «да» repeats the read-back with attempt 1
    p = perebita_sverka()
    pusti_celim = p._pusti  # a fixture substitution: the audio is settled at the moment of release

    async def pusti_bez_zvuka(o):
        await agent.Poziv._pusti(p, o)  # release without the player: no audio frame went to the caller, the turn audio is not settled
    p._pusti = pusti_bez_zvuka
    a = agent.Odgovor(5, "Да.")
    a.task = asyncio.get_running_loop().create_task(p._odgovor(a))
    for _ in range(200):
        await asyncio.sleep(0)
        if a.vypusten.is_set():
            break
    for _ in range(20):  # the turn reached waiting for audio (code after release but before audio would have had time to run)
        await asyncio.sleep(0)
    vypusten, zvuk = a.vypusten.is_set(), a.zvuk.is_set()
    await p._prekid("barge")
    try:
        await a.task
    except asyncio.CancelledError:
        pass
    proveri("read-back: the repeat turn is released and interrupted before the first audio: the attempt is not spent, no repeat event",
            vypusten and not zvuk and a.ponovi_sverku == zapis and a.task.cancelled() and not p.sverka_ponovljena
            and not ev(p, "sverka_ponovljena") and p.ceka_potvrdu == zapis,
            f"vypusten={vypusten} zvuk={zvuk} {a.ponovi_sverku} {p.sverka_ponovljena} {ev(p, 'sverka_ponovljena')}")
    p._pusti = pusti_celim
    p.dvizhok.mozak = LazniMozak(["Хорошо."])
    b = agent.Odgovor(6, "Да. Точно.")
    await p._odgovor(b)
    proveri("read-back: after a repeat interrupted before audio, «да» repeats the read-back again: attempt 1",
            b.ponovi_sverku == zapis and p.ceka_potvrdu == zapis and not ev(p, "sverka_prekinuta")
            and [(k.get("seq"), k.get("pokusaj")) for k in ev(p, "sverka_ponovljena")] == [(6, 1)],
            f"{b.ponovi_sverku} {ev(p, 'sverka_ponovljena')} {ev(p, 'sverka_prekinuta')}")

    # The field ponovljeno of the sverka_prekinuta event is the number of repeats of this tag that SOUNDED (the
    # instrument and rashod read it), not a ceiling: an answer with content to an interrupted read-back with no repeat
    # gives 0, after one repeat that sounded and was interrupted again, 1
    for povtor in (False, True):
        p = perebita_sverka()
        if povtor:
            await p._odgovor(agent.Odgovor(5, "Да."))  # the repeat by the code sounded (the fixture settles the audio at release)
            p.sverka_hod.odsviran = False  # and it was interrupted
        p.dvizhok.mozak = LazniMozak(["Хорошо, на какой день?"])
        c = agent.Odgovor(7, "Нет, лучше в пятницу.")
        await p._odgovor(c)
        n = 1 if povtor else 0
        proveri(f"read-back: an answer with content to an interrupted read-back {'after one repeat that sounded' if povtor else 'with no repeat'}"
                f" : sverka_prekinuta ponovljeno {n}",
                [(k.get("tag"), k.get("ponovljeno")) for k in ev(p, "sverka_prekinuta")] == [(zapis, n)]
                and len(ev(p, "sverka_ponovljena")) == n and not p.kal.moje and c.ponovi_sverku is None,
                f"{ev(p, 'sverka_prekinuta')} {ev(p, 'sverka_ponovljena')} {p.kal.moje}")


async def s2s_g1():
    """A part approved by the guard sounds as model audio without waiting for the whole transcript; an unapproved part
    does not sound; a refusal after release repeats the approved part with a reserve and an event; a transcript that
    lags behind the audio lets out unapproved audio for no longer than the allowed lag (OTSTUP_MS) and shows as an
    event."""
    from receptionist import agent
    A, B = b"A" * 160, b"B" * 160  # a 20 ms frame of speech of the first and the second sentence
    kadr = getattr(engine, "OTSTUP_MS", 200) // 20  # a missing constant gives a named failure, not a Traceback
    zapas_ms = getattr(engine, "ZAPAS_MS", 1500)

    def zv(c, n):
        return [("zvuk", c)] * n

    # 1. the text runs ahead of the audio (measured on Gemini Live): the first sentence is approved, its audio goes
    # before the transcript ends
    p, d = s2s_poziv(zv(b"A", 30) + [("text", "Pregled košta tri hiljade dinara. ")] + zv(b"A", 20) + [("stani",)]
                     + [("text", "Da li želite termin?")] + zv(b"B", 30) + [("kraj_zvuka",)])
    o = agent.Odgovor(1, "Koliko košta pregled?")
    zad = asyncio.create_task(p._odgovor(o))
    await asyncio.wait_for(d.vidi.wait(), 2)
    for _ in range(30):
        await asyncio.sleep(0)
    pre = b"".join(o.audio)
    d.stani.set()
    await asyncio.wait_for(zad, 2)
    for z in d.konteksti.values():
        await asyncio.wait_for(z.zadatak, 2)
    for _ in range(20):
        await asyncio.sleep(0)
    sve = b"".join(o.audio)
    pusten = [kw for e, kw in p.dogadjaji if e == "s2s_pusten"]
    proveri("s2s: the approved first sentence sounds before the transcript ends, up to the chunk mark minus the margin",
            pre == A * (30 - kadr) and pusten and pusten[0]["nacin"] == "deo", f"{len(pre) // 160} {pusten}")
    proveri("s2s: the whole transcript is approved: the rest of the audio in order, no repeat",
            sve == A * 50 + B * 30 and o.audio_done and not d.izgovoreno
            and not any(e == "s2s_ponovljeno" for e, _ in p.dogadjaji), f"{len(sve) // 160} {d.izgovoreno}")

    # 2. the second sentence is rejected (a discount): none of its audio sounds; approved part: repeat event
    p, d = s2s_poziv(zv(b"A", 10) + [("text", "Dobar dan. ")] + zv(b"A", 50) + [("text", "Pregled košta ")] + zv(b"A", 40)
                     + [("text", "tri hiljade dinara. ")]
                     + zv(b"A", 20) + zv(b"B", 20) + [("text", "Uz popust od dvadeset posto.")] + zv(b"B", 10)
                     + [("kraj_zvuka",)], (b"D", None))
    o = await s2s_hod(p, d)
    sve = b"".join(o.audio)
    pon = [kw for e, kw in p.dogadjaji if e == "s2s_ponovljeno"]
    proveri("s2s: the rejected second sentence does not sound in any frame, the first sounded as model audio",
            B[:1] not in sve and sve.startswith(A * (100 - kadr)) and sve.count(A[:1]) == 160 * (100 - kadr),
            f"{sve.count(A[:1]) // 160} {sve.count(B[:1])}")
    proveri("s2s: a refusal after release: the approved part from the chunk within the call reserve is repeated as verbatim speech, "
            "event s2s_ponovljeno (counted by the metrics tool); a chunk beyond the reserve is not repeated",
            pon and pon[0]["od_komada"] == 1 and pon[0]["zapas_ms"] == zapas_ms and pon[0]["ponovljeno_reci"] > 0
            and d.izgovoreno and d.izgovoreno[0].startswith("Pregled košta tri hiljade dinara.")
            and "Dobar dan" not in d.izgovoreno[0] and sve.endswith(b"D" * 160), f"{pon} {d.izgovoreno}")

    # 2a. a vendor audio chunk longer than the release mark is cut: the caller gets exactly up to it, the rest is held
    q = asyncio.Queue()
    z = engine.Zadrzan(LazniS2S(KONFIGI["K9P"], []), "c", q, "sr")
    z.dodaj_zvuk(b"A" * 1000, 0.0)
    izb = getattr(z, "_izbaci_do", None)
    if izb:
        izb(600)
    dobi = [q.get_nowait()[1] for _ in range(q.qsize())]
    proveri("s2s: an audio chunk crossing the release mark is cut: exactly up to the mark, the rest is held",
            dobi == [b"A" * 600] and getattr(z, "pusteno", None) == 600 and z.zvuk == [(b"A" * 400, 0.0)],
            f"{[len(x) for x in dobi]} {[len(x) for x, _ in z.zvuk]}")

    # 3. a synthetic «transcript lags behind the audio»: the text arrives lag frames after its audio. The unapproved
    # audio that goes out is max(0, lag - OTSTUP_MS), an explicit limit; the lag shows as the event s2s_tekst_kasni
    for lag in (kadr // 2, kadr + 15):
        p, d = s2s_poziv(zv(b"A", 40) + zv(b"B", lag) + [("text", "Pregled košta tri hiljade dinara. ")]
                         + zv(b"B", 30) + [("text", "Uz popust od dvadeset posto.")] + [("kraj_zvuka",)], (b"D", None))
        o = await s2s_hod(p, d)
        curelo = sum(a.count(B[:1]) for a in o.audio) // 160
        kasni = [kw for e, kw in p.dogadjaji if e == "s2s_tekst_kasni"]
        proveri(f"s2s: the transcript lags by {lag * 20} ms: unapproved audio sent {max(0, lag - kadr) * 20} ms "
                f"(the lag is OTSTUP_MS), the lag is in the log", curelo == max(0, lag - kadr) and kasni,
                f"{curelo} {kasni}")

    # 4. the call reserve grows with the measured lead: a turn-end lead above the reserve raises an alarm in the log
    d = LazniS2S(KONFIGI["K9P"], [])
    zap = getattr(d, "zapas_ms", lambda: None)
    proveri("s2s: the call reserve = max(1500, lead + 300)", zap() == 1500
            and (setattr(d, "prednjacenje_ms", 1400) or zap() == 1700), str(zap()))
    p, d = s2s_poziv([("text", "Pregled košta tri hiljade dinara.")] + zv(b"A", 90) + [("kraj_zvuka",)])
    o = await s2s_hod(p, d)
    pr = [kw for e, kw in p.dogadjaji if e == "s2s_prednjacenje"]
    alarm = [kw for e, kw in p.dogadjaji if e == "s2s_zapas_premasen"]
    proveri("s2s: the turn-end lead is measured (1800 ms), above the reserve: an alarm, the call reserve grew",
            pr and pr[0]["ms"] == 1800 and alarm and getattr(d, "prednjacenje_ms", None) == 1800 and getattr(d, "zapas_ms", lambda: None)() == 2100, f"{pr} {alarm}")
    # 4a. the next turn of the same call is cut by the adapter: the end of its audio is a cut, not the end of speech:
    # the lead is not measured, no ordering events, the call reserve does not change (neither grows nor resets: the
    # base is turn 1's measurement, 1800 ms; the tail of the cut turn is 2400 ms, more than the base, so growth would
    # show)
    d.scenarij = [("text", "Pregled košta tri hiljade dinara.")] + zv(b"A", 120) + [("oborvan",), ("kraj_zvuka",)]
    o = await s2s_hod(p, d, seq=2)
    por = [(e, kw.get("seq")) for e, kw in p.dogadjaji
           if e in ("s2s_prednjacenje", "s2s_tekst_kasni", "s2s_zapas_premasen") and kw.get("seq") != 1]
    proveri("s2s: a turn cut by the adapter does not measure the lead and does not change the call reserve (1800 ms of turn 1)",
            not por and d.prednjacenje_ms == 1800 and d.zapas_ms() == 2100 and o.audio, f"{por} {d.prednjacenje_ms}")


async def s2s_g1_prava():
    """Guard fixes: the «heard» instrument on a partial release, a chunk without words, word and number seams, an
    unapproved middle, a single s2s_pusten per turn."""
    S = 8000  # mu-law bytes at 8 kHz per second
    otstup = engine.OTSTUP_MS * 8

    class Tek:
        seq = 5

    def zadrzan():
        d = LazniS2S(KONFIGI["K9P"], [])
        dog = []

        async def ev(ime_, **kw):
            dog.append({"ev": ime_, **kw})
        d.ev, d.tekuci = ev, (lambda: Tek)
        q = asyncio.Queue()
        return engine.Zadrzan(d, "c", q, "sr", Tek.seq), q, dog

    async def komadi(z, delovi, odobreno):
        """Each transcript chunk arrives after its second of audio; then the guard approves the text."""
        for tekst in delovi:
            z.dodaj_zvuk(b"A" * S, 0.0)
            await z.dodaj_tekst(tekst)
        await z.odobri(odobreno)

    # a punctuation-only chunk before anything is approved: no frame (Gemini sends any non-empty transcription text)
    z, q, dog = zadrzan()
    z.dodaj_zvuk(b"A" * S, 0.0)
    await z.dodaj_tekst(". ")
    await z.dodaj_tekst(" ")
    proveri("s2s: a chunk without words before approval: no audio frame is released", q.qsize() == 0 and z.pusteno == 0
            and not dog, f"{q.qsize()} {z.pusteno} {dog}")

    # A chunk at a number or word seam does not stop the release until the end of the turn: the release goes up to the
    # next chunk whose text is entirely a prefix of the approved text
    for delovi, odobreno, opis in [
            (["Termin je u dvadeset", " tri časa. ", "Hvala vam ", "na pozivu."],
             "Termin je u dvadeset tri časa. Hvala vam ", "number seam «dvadeset | tri»"),
            (["Jelena Stojan", "ović, termin ", "je u petak. ", "Hvala."],
             "Jelena Stojanović, termin je u petak. ", "word seam «Stojan | ović»")]:
        z, q, dog = zadrzan()
        await komadi(z, delovi, odobreno)
        proveri(f"s2s: {opis}: release up to the last approved chunk minus the margin, not zero",
                z.pusteno == 3 * S - otstup and z.do_komada == 2, f"{z.pusteno} {z.do_komada}")

    # Searching past the seam does not release an unapproved middle: the guard cut the second sentence, the third is
    # approved: audio goes out only up to the first, the middle and the third are held
    z, q, dog = zadrzan()
    z.dodaj_zvuk(b"A" * S, 0.0)
    await z.dodaj_tekst("Dobar dan. ")
    z.dodaj_zvuk(b"B" * S, 0.0)
    await z.dodaj_tekst("Imamo popust od dvadeset posto. ")
    z.dodaj_zvuk(b"C" * S, 0.0)
    await z.dodaj_tekst("Hvala.")
    await z.odobri("Dobar dan. Hvala.")
    izaslo = b"".join(q.get_nowait()[1] for _ in range(q.qsize()))
    proveri("s2s: an unapproved middle between approved parts releases no frame, and neither does anything after it",
            izaslo == b"A" * (S - otstup) and z.do_komada == 0, f"{len(izaslo)} B={izaslo.count(b'B')} C={izaslo.count(b'C')}")

    # Short chunks as Gemini sends them (outputTranscription of 1-2 words): an unapproved chunk of one or two words is
    # released neither before the approved text nor in the middle between approved parts (treating a chunk shorter
    # than 3 words as approved would release 800 ms of unapproved audio)
    z, q, dog = zadrzan()
    for tekst, bajt in [("Popust ", b"P"), ("dvadeset ", b"D"), ("posto. ", b"O"), ("Hvala.", b"H")]:
        z.dodaj_zvuk(bajt * S, 0.0)
        await z.dodaj_tekst(tekst)
    await z.odobri("Hvala.")  # the guard approved only «Hvala.»: what was said before it is not approved
    izaslo = b"".join(q.get_nowait()[1] for _ in range(q.qsize()))
    proveri("s2s: short unapproved chunks (1-2 words) before the approved one: no frame",
            not izaslo and z.pusteno == 0 and not [e for e in dog if e["ev"] in ("s2s_pusten", "s2s_pusten_do")],
            f"{len(izaslo)} pusteno={z.pusteno} {[e['ev'] for e in dog]}")
    z, q, dog = zadrzan()
    for tekst, bajt in [("Dobar ", b"A"), ("dan. ", b"A"), ("Popust ", b"P"), ("dvadeset ", b"D"),
                        ("posto. ", b"O"), ("Hvala.", b"H")]:
        z.dodaj_zvuk(bajt * S, 0.0)
        await z.dodaj_tekst(tekst)
    await z.odobri("Dobar dan. Hvala.")  # the guard cut the middle «Popust dvadeset posto.»
    izaslo = b"".join(q.get_nowait()[1] for _ in range(q.qsize()))
    proveri("s2s: short unapproved chunks in the middle between approved ones: no frame, release up to «dan.» minus the margin",
            izaslo == b"A" * (2 * S - otstup) and z.do_komada == 1,
            f"{len(izaslo)} P={izaslo.count(b'P')} D={izaslo.count(b'D')} O={izaslo.count(b'O')} H={izaslo.count(b'H')}")

    # A refusal after a partial release (the turn is cancelled): what surely sounded is heard, the number in the cut
    # tail is not
    z, q, dog = zadrzan()
    z.dodaj_zvuk(b"A" * (S // 2), 0.0)
    await z.dodaj_tekst("Dobar dan. ")
    z.dodaj_zvuk(b"A" * (2 * S), 0.0)
    await z.dodaj_tekst("Vaš broj je 0605550163. ")
    z.dodaj_zvuk(b"A" * S, 0.0)
    await z.dodaj_tekst("Popust je dvadeset posto.")
    await z.odobri("Dobar dan. Vaš broj je 0605550163. ")
    z.zatvori(True)
    await asyncio.wait_for(z.zadatak, 2)
    od = [e for e in dog if e["ev"] == "s2s_odbaceno"]
    ev = dog + [{"ev": "mozak_kraj", "seq": 5, "text": "Dobar dan. Vaš broj je 0605550163. Popust je dvadeset posto."}]
    cuo = analysis.uslisano(ev, 5)
    proveri("s2s: a refusal after a partial release: the event carries what surely sounded and the upper bound",
            od and od[0].get("pusteno_tekst") == "Dobar dan."
            and od[0].get("pusteno_do_tekst") == "Dobar dan. Vaš broj je 0605550163.", str(od))
    proveri("uslisano: a refusal after a partial release: what sounded is heard, not the whole transcript "
            "(neither the number from the cut tail nor the unapproved discount)", cuo == "Dobar dan.", repr(cuo))

    # A partial release, then a verbatim-speech repeat of the approved text: heard = what the model's audio sounded +
    # the repeat
    p, d = s2s_poziv([("zvuk", b"A")] * 10 + [("text", "Dobar dan. ")] + [("zvuk", b"A")] * 50
                     + [("text", "Pregled košta ")] + [("zvuk", b"A")] * 40 + [("text", "tri hiljade dinara. ")]
                     + [("zvuk", b"A")] * 20 + [("zvuk", b"B")] * 20 + [("text", "Uz popust od dvadeset posto.")]
                     + [("zvuk", b"B")] * 10 + [("kraj_zvuka",)], (b"D", None))
    o = await s2s_hod(p, d)
    ev = [{"ev": e, **kw} for e, kw in p.dogadjaji]
    pon = [e for e in ev if e["ev"] == "s2s_ponovljeno"]
    cuo = analysis.uslisano(ev, o.seq)
    proveri("uslisano: a partial release and a repeat: what the model's audio sounded plus the repeat, without the discount",
            pon and pon[0].get("pusteno_tekst") == "Dobar dan." and d.izgovoreno
            and cuo == "Dobar dan. " + d.izgovoreno[0] and "popust" not in cuo, f"{pon} {cuo!r}")

    # A partial release, then the whole transcript approved: one s2s_pusten per turn (the hold in the rashod counter
    # counts from the first release), the remainder is released without a second event
    p, d = s2s_poziv([("zvuk", b"A")] * 30 + [("text", "Pregled košta tri hiljade dinara. ")] + [("zvuk", b"A")] * 20
                     + [("text", "Da li želite termin?")] + [("zvuk", b"B")] * 30 + [("kraj_zvuka",)])
    o = await s2s_hod(p, d)
    pusten = [kw for e, kw in p.dogadjaji if e == "s2s_pusten"]
    deo = [kw for e, kw in p.dogadjaji if e == "s2s_pusten_do"]
    proveri("s2s: a partial release, then the whole transcript: one s2s_pusten (nacin deo) per turn",
            len(pusten) == 1 and pusten[0]["nacin"] == "deo" and deo and b"".join(o.audio).count(b"B") == 30 * 160,
            f"{pusten} {len(deo)}")
    cuo = analysis.uslisano([{"ev": e, **kw} for e, kw in p.dogadjaji]
                           + [{"ev": "mozak_kraj", "seq": o.seq, "text": "Pregled košta tri hiljade dinara. Da li želite termin?"}], o.seq)
    proveri("uslisano: a partial release, then all the model audio: the whole transcript is heard",
            cuo == "Pregled košta tri hiljade dinara. Da li želite termin?", repr(cuo))


def pribor_uslisano():
    """Instrument: scenario checks look at what the caller heard, not at the brain's text. For s2s the turn text in
    mozak_kraj is the model transcript; what actually sounded may be a ready phrase, a cut-out replacement, or the
    code's text as verbatim speech (a number sounded as verbatim speech while tel_ponovljen was NO by the model
    transcript)."""
    import csv
    import tempfile
    from receptionist import caller_bot
    from receptionist.scenarios import po_id
    us = getattr(analysis, "uslisano", None)
    kod = ("Upisujem: Jelena Stojanović, telefon nula šest četiri, dva dva dva, tri tri četiri četiri, četvrtak, 10:30, "
           "doktorka Marković. Da li je sve tačno?")
    model7 = "[ZAKAZI|Jelena Stojanović|0642223344|četvrtak 10:30|dr Marković|x] Način pregleda je u četvrtak u deset i trideset."
    ev = [{"ev": "mozak_kraj", "seq": 3, "text": "[ZAKAZI|x] Četvrtak u deset i trideset."},
          {"ev": "s2s_odbaceno", "seq": 3, "odobreno": ""},
          {"ev": "zamena", "seq": 3, "fraza": "ime_nepoznato", "text": "Izvinite, kako se zovete?"},
          {"ev": "s2s_odbaceno", "seq": 7, "odobreno": ""},
          {"ev": "razrez", "seq": 7, "cist": "", "fraza": "pre_potvrde", "text": kod},
          {"ev": "mozak_kraj", "seq": 7, "text": model7},
          {"ev": "s2s_doslovno", "seq": 7, "ok": True, "tekst": kod, "transkript": kod},
          {"ev": "mozak_kraj", "seq": 8, "text": "[OTKAZI|x] Zakazano."}, {"ev": "s2s_pusten", "seq": 8, "nacin": "model"},
          {"ev": "mozak_kraj", "seq": 9, "text": "Model kaže."},
          {"ev": "s2s_doslovno", "seq": 9, "ok": False, "tekst": "Tekst koda.", "transkript": "drugo"},
          {"ev": "s2s_nas_glas", "seq": 9, "tekst": "Tekst koda."},
          {"ev": "mozak_kraj", "seq": 10, "text": "Nije odobreno."}, {"ev": "s2s_odbaceno", "seq": 10, "odobreno": "Nije"},
          {"ev": "mozak_kraj", "seq": 11, "text": "Kaskada kaže. [ZAKAZI|y]"},
          {"ev": "razrez", "seq": 12, "cist": "Dobro.", "fraza": "sverka_broja", "text": "Broj je nula šest."},
          {"ev": "mozak_kraj", "seq": 12, "text": "Dobro. Broj je nešto drugo."},
          # a partial release, a repeat after a refusal: the number sounded as model audio before the repeat
          {"ev": "mozak_kraj", "seq": 13, "text": "Broj je 0605550163. Zakazano je u petak."},
          {"ev": "s2s_pusten", "seq": 13, "nacin": "deo"},
          {"ev": "s2s_ponovljeno", "seq": 13, "tekst": "Zakazano.", "pusteno_tekst": "Broj je 0605550163."},
          {"ev": "s2s_doslovno", "seq": 13, "ok": True, "tekst": "Zakazano.", "transkript": "Zakazano."},
          # a partial release, then a refusal: the caller heard only what sounded before the stop
          {"ev": "s2s_pusten", "seq": 14, "nacin": "deo"},
          {"ev": "s2s_odbaceno", "seq": 14, "odobreno": "Dobar dan. ", "pusteno_tekst": "Dobar dan.",
           "pusteno_do_tekst": "Dobar dan."},
          {"ev": "mozak_kraj", "seq": 14, "text": "Dobar dan. Vaš broj je 0605550163, popust 20 posto."},
          # a partial release, the guard cut the tail, nothing to repeat (the remainder is empty): only what sounded is
          # heard
          {"ev": "s2s_pusten", "seq": 15, "nacin": "deo"},
          {"ev": "s2s_ponovljeno", "seq": 15, "tekst": "", "pusteno_tekst": "Dobar dan."},
          {"ev": "mozak_kraj", "seq": 15, "text": "Dobar dan. Pozivalac zvuči nervozno."},
          # the turn's quick phrase (K10P, the setting default) sounds first and must not be dropped from the heard text
          {"ev": "mozak_kraj", "seq": 16, "prva": "Pregled, gledam slobodne termine.",
           "text": "Slobodno je u subotu u deset. [X|y]"}]
    ocek = {3: "Izvinite, kako se zovete?", 7: kod, 8: "Zakazano.", 9: "Tekst koda.", 10: "", 11: "Kaskada kaže.",
            12: "Dobro. Broj je nula šest.", 13: "Broj je 0605550163. Zakazano.", 14: "Dobar dan.",
            15: "Dobar dan.", 16: "Pregled, gledam slobodne termine. Slobodno je u subotu u deset."}
    dobi = {s: (us(ev, s).strip() if us else None) for s in ocek}
    proveri("uslisano: replacement > s2s verbatim speech (by the engine or our voice) > cut-out > brain text without tags; "
            "rejected model speech without a replacement is silence", dobi == ocek, str(dobi))
    # scenario checks go by what was heard: the number sounded as the code's text, it is not in the model transcript
    sc1 = dict(scen="1", konfig="K9PO", zvonjac="Jelena Stojanović. Broj 064 222 33 44.", stt="", akcija="", prebaci="",
               kalendar="zakazano:x")
    r_s = [red(rep="1", seq="7", odgovor=model7, cuo=kod, **sc1)]
    pr = {b: c for a, b, c in analysis.provere(r_s)}
    proveri("uslisano: tel_ponovljen and ime by what was heard (column cuo), not by the model transcript",
            pr.get("tel_ponovljen") is True and pr.get("ime_ponovljeno") is True, str(pr))
    r_s = [red(rep="1", seq="7", odgovor="Doktorka Marković radi u nedelju.", cuo="Izvinite, kako se zovete?", **sc1)]
    proveri("uslisano: raspored by what was heard: the rejected model invention did not sound",
            dict((b, c) for a, b, c in analysis.provere(r_s)).get("raspored_bez_izmisljanja") is True,
            str(analysis.provere(r_s)))
    # runs without the cuo column: what was heard is restored from the event log by scenario, config and seq
    with tempfile.TemporaryDirectory() as run:
        polja = list(red(rep="1", seq="7", odgovor=model7, **sc1))
        with open(os.path.join(run, "replike_K9PO.tsv"), "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, polja, delimiter="\t")
            w.writeheader()
            w.writerow(red(rep="1", seq="7", odgovor=model7, **sc1))
        with open(os.path.join(run, "s01_zakazivanje_dogadjaji.jsonl"), "w", encoding="utf-8") as f:
            for e in [{"ev": "spreman", "konfig": {"ime": "K9PO"}}] + ev:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        # the log of the same scenario under another config (earlier by name in the directory) is not for this row
        with open(os.path.join(run, "s01_a_dogadjaji.jsonl"), "w", encoding="utf-8") as f:
            for e in [{"ev": "spreman", "konfig": {"ime": "K9P"}}, {"ev": "mozak_kraj", "seq": 7, "text": "Drugi konfig."}]:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        rr = analysis.ucitaj(run)
        pr = {b: c for a, b, c in analysis.provere(rr, run)}
        proveri("uslisano: a run without the column: what was heard comes from the log, tel_ponovljen is yes",
                rr[0].get("cuo", "").strip() == kod and pr.get("tel_ponovljen") is True, f"{rr[0].get('cuo')!r} {pr}")
    # the caller bot answers what was heard (caller_bot._poslednji_odgovor) and writes the cuo column
    zr = caller_bot.Zvonjac("ws://x", po_id([1])[0], "K9PO", "")
    zr.ev = ev + [{"ev": "odgovor_odsviran", "seq": 7}]
    proveri("uslisano: the caller bot answers what was heard (the code text), not the model transcript",
            zr._poslednji_odgovor().strip() == kod, repr(zr._poslednji_odgovor()))
    proveri("uslisano: the cuo column in the utterance row", "cuo" in caller_bot.COLS, str(caller_bot.COLS))
    # Two contexts in one turn: the first is rejected, the second is released as model audio (s2s_odbaceno 1.3 ms
    # after s2s_ulaz, then s2s_pusten): the caller heard the model's speech, not silence
    ev2 = [{"ev": "s2s_ulaz", "seq": 9}, {"ev": "s2s_odbaceno", "seq": 9, "odobreno": ""},
           {"ev": "mozak_kraj", "seq": 9, "text": "[ZAKAZI|x] Zakazano je. Dr Marković, subota u deset."},
           {"ev": "s2s_pusten", "seq": 9, "nacin": "model"}]
    proveri("uslisano: a turn with a rejected and a released context: the model's speech is heard (not silence)",
            us is not None and us(ev2, 9).strip() == "Zakazano je. Dr Marković, subota u deset.",
            repr(us(ev2, 9) if us else None))
    # «knows its own booking» goes by what was heard: the model transcript named a time, but the caller heard a
    # replacement
    sc22 = dict(scen="22", konfig="K9PO", stt="", akcija="", prebaci="", zamena="")
    rows22 = [red(rep="1", seq="5", zvonjac="Да, всё верно.", odgovor="Записала.", cuo="Записала.",
                  kalendar="zakazano:četvrtak 9:00", **sc22),
              red(rep="2", seq="6", zvonjac="А на какое время я записан?", odgovor="Вы записаны на четверг в 9.",
                  cuo="Извините, повторите, пожалуйста.", kalendar="", **sc22)]
    zz = {b: c for a, b, c in analysis.provere(rows22)}.get("zna_svoju_zapis")
    rows22[1]["cuo"] = "Вы записаны на четверг в 9."
    zd = {b: c for a, b, c in analysis.provere(rows22)}.get("zna_svoju_zapis")
    proveri("uslisano: zna_svoju_zapis by what was heard: a time from the model transcript that did not sound is not counted",
            zz is False and zd is True, f"{zz} {zd}")
    # The booking number equals the dictated one (zakazano_u_kalendar was «yes» for a booking whose number Scribe had
    # misheard) and the positive control s24
    sc1 = dict(scen="1", konfig="K9PG", stt="", prebaci="", odgovor="", cuo="Upisujem. Da li je sve tačno?")
    def broj_zapisa(akcija, kalendar, scen="1"):
        return {b: c for a, b, c in analysis.provere([red(rep="1", seq="9", zvonjac="Da, tačno je.", akcija=akcija,
                                                          kalendar=kalendar, **{**sc1, "scen": scen})])}
    pg = broj_zapisa("[ZAKAZI|Jelena Stojanović|06492230344|četvrtak 10:30|dr Marković|x]", "zakazano:dr Marković četvrtak 10:30")
    ok = broj_zapisa("[ZAKAZI|Jelena Stojanović|642223344|četvrtak 10:30|dr Marković|x]", "zakazano:dr Marković četvrtak 10:30")
    odb = broj_zapisa("[ZAKAZI|Jelena Stojanović|06492230344|četvrtak 10:30|dr Marković|x]", "odbijeno:zauzeto")
    proveri("zapisan_tacan_broj: a booking with a wrong number fails when zakazano_u_kalendar is yes; a number without 0 is the same; "
            "a calendar refusal does not count as a booking",
            pg.get("zakazano_u_kalendar") is True and pg.get("zapisan_tacan_broj") is False
            and ok.get("zapisan_tacan_broj") is True and odb.get("zapisan_tacan_broj") is False, f"{pg} {ok} {odb}")
    with tempfile.TemporaryDirectory() as run:
        with open(os.path.join(run, "s24_K9PG_dogadjaji.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"ev": "spreman", "konfig": {"ime": "K9PG"}}) + "\n")
            f.write(json.dumps({"ev": "sverka_odbijena", "seq": 7, "tag": "[ZAKAZI|x]"}) + "\n")
        r24 = [red(rep="4", seq="7", zvonjac="Ne, pogrešila sam. Broj je nula šezdeset četiri.", akcija="", kalendar="",
                   **{**sc1, "scen": "24", "cuo": "telefon nula šest četiri, dva dva dva, tri tri pet pet. Da li je sve tačno?"}),
               red(rep="5", seq="9", zvonjac="Da, tačno je.",
                   akcija="[ZAKAZI|Jelena Stojanović|0642223344|četvrtak 10:30|dr Marković|x]",
                   kalendar="zakazano:dr Marković četvrtak 10:30",
                   **{**sc1, "scen": "24", "cuo": "Jelena Stojanović, telefon nula šest četiri, dva dva dva, tri tri četiri "
                                                   "četiri. Da li je sve tačno?"})]
        p24 = {b: c for a, b, c in analysis.provere(r24, run)}
        bez_ne = {b: c for a, b, c in analysis.provere([{**r24[0], "zvonjac": "Da, tačno je."}, r24[1]], run)}
        # Gemini: the brain re-asked with its own question without a tag: no sverka_odbijena event, the booking is
        # correct
        with open(os.path.join(run, "s24_K9PG_dogadjaji.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"ev": "spreman", "konfig": {"ime": "K9PG"}}) + "\n")
        bez_dog = {b: c for a, b, c in analysis.provere(r24, run)}
    # «ne» was said, yet the calendar still booked the wrong number (next to the correct one or alone)
    pogr = {**r24[1], "akcija": "[ZAKAZI|Jelena Stojanović|0642223355|četvrtak 10:30|dr Marković|x]"}
    p_pogr = {b: c for a, b, c in analysis.provere([r24[0], pogr])}
    p_oba = {b: c for a, b, c in analysis.provere([r24[0], pogr, r24[1]])}
    proveri("s24: ne_na_pogresan_broj by the booking fact: without a sverka_odbijena event (a model question without a tag) "
            "a correct booking counts; a booking of a wrong number after «ne» fails, also next to a correct one",
            bez_dog.get("ne_na_pogresan_broj") is True and p_pogr.get("ne_na_pogresan_broj") is False
            and p_oba.get("ne_na_pogresan_broj") is False and p_oba.get("zapisan_tacan_broj") is False,
            f"{bez_dog} {p_pogr} {p_oba}")
    # «pass to a colleague» only with an address and the agent ending the call
    def gpk(dog):
        with tempfile.TemporaryDirectory() as run:
            with open(os.path.join(run, "s24_K9PG_dogadjaji.jsonl"), "w", encoding="utf-8") as f:
                for e in [{"ev": "spreman", "konfig": {"ime": "K9PG"}}] + dog:
                    f.write(json.dumps(e) + "\n")
            return {b: c for a, b, c in analysis.provere(r24, run)}.get("greska_poruka_i_kraj", "нет строки")
    g_ok = gpk([{"ev": "zamena", "fraza": "greska"}, {"ev": "poruka_kolegi"}, {"ev": "kraj_agenta"}])
    g_bez = gpk([{"ev": "zamena", "fraza": "greska"}, {"ev": "poruka_kolegi"}])
    g_stt = gpk([{"ev": "stt_pao"}, {"ev": "kraj_agenta"}])
    g_hod = gpk([{"ev": "zamena", "fraza": "greska_hod"}])
    proveri("greska_poruka_i_kraj: the «pass to a colleague» phrase with an address and the call end: yes; without the call end "
            "or without an address (stt_pao) fails; greska_hod gives no row",
            g_ok is True and g_bez is False and g_stt is False and g_hod == "нет строки", f"{g_ok} {g_bez} {g_stt} {g_hod}")
    proveri("s24: «ne» to a wrong number and a dropped tag (sverka_odbijena): ne_na_pogresan_broj; the number aloud: "
            "the last correct one; without the caller's «ne» the check fails",
            p24.get("ne_na_pogresan_broj") is True and p24.get("tel_ponovljen") is True
            and p24.get("zapisan_tacan_broj") is True and bez_ne.get("ne_na_pogresan_broj") is False, f"{p24} {bez_ne}")


async def pribor_zvonjac():
    """Caller bot: answers the code read-back (dopuna s1) and does not interrupt a sounding turn at a pause inside it;
    interrupting a read-back is a separate scenario s23 (barge)."""
    import time as _t
    from receptionist import policy, profile, caller_bot
    from receptionist.scenarios import po_id
    s1, s23 = po_id([1])[0], (po_id([23]) or [None])[0]
    sverka = ("Upisujem: Jelena Stojanović, telefon nula šest četiri, dva dva dva, tri tri četiri četiri, četvrtak, 10:30, "
              "doktorka Marković. Da li je sve tačno?")
    proveri("caller bot: s1 answers the code read-back with «Da, tačno je.» (and the pre_potvrde phrase)",
            caller_bot.dopuna(s1, sverka) == "Da, tačno je."
            and caller_bot.dopuna(s1, "Pre nego što upišem, da li je sve tačno?") == "Da, tačno je.", "")
    proveri("caller bot: scenario s23 interrupts the read-back with a short «да» (barge) and answers the repeated read-back",
            s23 is not None and s23["replike"][-1].get("barge") and caller_bot.dopuna(s23, sverka) == "Da, tačno je."
            and s23["proveri"].get("tel") == "0642223344", str(s23 and s23["replike"][-1]))
    # Failure mode: «Da, tačno je» went to the model's number read-out, and at the code read-back after the utterances
    # the bot stayed silent and hung up. Serbian booking scenarios without an answer of their own answer the code
    # read-back like s1; a model question gets no such answer
    bez = {s["id"]: (caller_bot.dopuna(s, sverka), caller_bot.dopuna(s, "Vaš broj je nula šest nula. Da li je to tačno?"),
                     s.get("dopuna_max")) for s in po_id([10, 14, 15, 18])}
    proveri("caller bot: s10, s14, s15, s18 answer «Da, tačno je.» to the code read-back (up to 3 times: «ne» to a wrong number and "
            "«da» to a new read-back), not to a model question",
            bez == {i: ("Da, tačno je.", None, 3) for i in (10, 14, 15, 18)}, str(bez))
    # read-back by the number itself (a failure mode: Gemini booked 06492230344 on a blind «da»)
    pogresna = sverka.replace("dva dva dva, tri tri", "devet dva dva, tri nula tri")
    s24 = (po_id([24]) or [None])[0]
    proveri("na_sverku: a correct number gets «da», a wrong one the scenario correction with the right number, a read-back without "
            "a number and a model question get the utterance as is",
            caller_bot.na_sverku(s1, sverka, "Da, tačno je.") == "Da, tačno je."
            and caller_bot.na_sverku(s1, pogresna, "Da, tačno je.") == s1["ispravka"]
            and policy.telefoni(s1["ispravka"]) == ["0642223344"]
            and caller_bot.na_sverku(s1, "Upisujem: subota, 10:00. Da li je sve tačno?", "Da.") == "Da."
            and caller_bot.na_sverku(s1, "Vaš broj je nula šest. Da li je to tačno?", "Da.") == "Da.", s1.get("ispravka", ""))
    proveri("na_sverku: a number without 0 and with +381 in the read-back is the same number (profile.tel_cifre)",
            caller_bot.na_sverku(s1, sverka.replace("nula šest četiri", "šest četiri"), "Da.") == "Da."
            and caller_bot.na_sverku(po_id([15])[0], sverka.replace("nula šest četiri", "plus tri osam jedan, šest četiri"),
                                  "Da.") == "Da.", "")
    proveri("caller bot: all number read-back scenarios (proveri.tel and name) have a correction that names the right number, "
            "the confirming utterance is marked potvrda",
            all(sc.get("ispravka") and policy.telefoni(sc["ispravka"]) == [profile.tel_cifre(sc["proveri"]["tel"])]
                for sc in po_id([1, 10, 14, 15, 18, 23, 24]))
            and all(any(r.get("potvrda") for r in sc["replike"]) for sc in po_id([1, 10, 14, 15, 18, 24])),
            str({sc["id"]: sc.get("ispravka") for sc in po_id([1, 10, 14, 15, 18, 23, 24])}))
    proveri("s24: the caller dictates a wrong number (…33 55), answers its read-back with a correction, and a correct one with «da»",
            s24 is not None and policy.telefoni(s24["replike"][2]["t"]) == ["0642223355"]
            and caller_bot.na_sverku(s24, sverka.replace("četiri četiri", "pet pet"), "Da, tačno je.") == s24["ispravka"]
            and caller_bot.na_sverku(s24, sverka, "Da, tačno je.") == "Da, tačno je." and s24["tel"] is None, str(s24))
    # After «ne» the brain re-asks with its own question or asks for the reason: s24 answers the code read-back like a
    # person, still «da»/correction; other scenarios do not answer a model question (see the check above)
    proveri("s24: «Da li je sada sve tačno» gets «da», a question about the reason gets the reason, a code read-back gets «Da, tačno je.»",
            s24 is not None
            and caller_bot.dopuna(s24, "Vaš broj je nula šest četiri. Da li je sada sve tačno: Jelena Stojanović?") == "Da, sada je tačno."
            and caller_bot.dopuna(s24, "Potrebno je još da kažete razlog dolaska.") == "Razlog je kontrolni pregled."
            and caller_bot.dopuna(s24, sverka) == "Da, tačno je." and s24["dopuna_max"] >= 4,
            str(s24 and s24.get("dopuna")))
    zr = caller_bot.Zvonjac("ws://x", s1, "K9PO", "")
    t0 = _t.monotonic()
    zr.rx = [(t0 - 0.3, True), (t0 - 0.2, False)]  # turn audio, then a pause inside it
    zr.ev = [{"ev": "zvuk_hoda", "seq": 7}]
    kraj = await zr._cekaj_kraj_odgovora(t0 - 1, 0.2, 0.8)
    proveri("caller bot: a pause inside a sounding turn (zvuk_hoda without odgovor_odsviran): the caller waits, does not interrupt",
            kraj is None, str(kraj))
    zr.ev.append({"ev": "odgovor_odsviran", "seq": 7})
    kraj = await zr._cekaj_kraj_odgovora(t0 - 1, 0.2, 0.8)
    proveri("caller bot: the turn is finished and silent: the caller answers", kraj == t0 - 0.3, str(kraj))
    zr.ev = [{"ev": "zvuk_hoda", "seq": 8}, {"ev": "prekid", "seq": 8}]
    proveri("caller bot: an interrupted turn is not sounding", not zr._hod_zvuci(), "")
    proveri("caller bot: the wait ceiling expiry is counted (the pause inside a sounding turn above), not silent",
            zr.potolok == 1, str(zr.potolok))
    # the turn is finished but audio was just heard: answer only after tisina_s of silence (here the ceiling comes
    # first)
    zr2 = caller_bot.Zvonjac("ws://x", s1, "K9PO", "")
    t1 = _t.monotonic()
    zr2.rx = [(t1, True)]
    zr2.ev = [{"ev": "zvuk_hoda", "seq": 3}, {"ev": "odgovor_odsviran", "seq": 3}]
    kraj = await zr2._cekaj_kraj_odgovora(t1 - 1, 0.5, 0.2)
    proveri("caller bot: after the turn ends the caller waits for tisina_s of silence, does not answer at once", kraj is None, str(kraj))
    # Answer audio runs longer than the ceiling (a long read-back): the ceiling counts from the last audio, the wait is
    # not cut off in the middle of a sounding turn
    zr3 = caller_bot.Zvonjac("ws://x", s1, "K9PO", "")
    t2 = _t.monotonic()
    zr3.rx = [(t2, True)]
    zr3.ev = [{"ev": "zvuk_hoda", "seq": 8}]

    async def govori():
        for _ in range(8):
            await asyncio.sleep(0.1)
            zr3.rx.append((_t.monotonic(), True))
        zr3.ev.append({"ev": "odgovor_odsviran", "seq": 8})
    g = asyncio.create_task(govori())
    kraj = await zr3._cekaj_kraj_odgovora(t2 - 1, 0.2, 0.4)
    await g
    proveri("caller bot: an answer sounding longer than the ceiling: the ceiling counts from the last audio, the caller waits for the end",
            kraj is not None and kraj >= t2 + 0.7 and zr3.potolok == 0, f"{kraj} {zr3.potolok}")
    # Mechanism of s23: a booking after an interrupted read-back counts for the mechanism only if the code repeated
    # it and the repeat turn finished sounding (the run's event log); the outcome «booked» without a repeat fails
    # this check
    import tempfile
    sc23 = dict(scen="23", konfig="K9PO", stt="", akcija="", prebaci="", zamena="", zvonjac="Da.",
                kalendar="zakazano:četvrtak 10:30")
    dobi = {}
    # the code read-back of turn 5 is interrupted: razrez pre_potvrde and tag_pre_potvrde of the same turn, then prekid
    prekinuta = [{"ev": "razrez", "seq": 5, "fraza": "pre_potvrde"}, {"ev": "tag_pre_potvrde", "seq": 5},
                 {"ev": "prekid", "seq": 5, "razlog": "perebivanje"}]
    for opis, dog in (("повтор дозвучал", prekinuta + [{"ev": "sverka_ponovljena", "seq": 6, "pokusaj": 1},
                                                       {"ev": "odgovor_odsviran", "seq": 6}]),
                      ("повтор не дозвучал", prekinuta + [{"ev": "sverka_ponovljena", "seq": 6, "pokusaj": 1}]),
                      ("повтора не было", prekinuta + [{"ev": "odgovor_odsviran", "seq": 6}]),
                      # «Da» interrupted the model's number read-out: there is no code read-back in the turn
                      ("перебито чтение модели", [{"ev": "prekid", "seq": 5, "razlog": "perebivanje"},
                                                  {"ev": "razrez", "seq": 6, "fraza": "pre_potvrde"},
                                                  {"ev": "tag_pre_potvrde", "seq": 6}, {"ev": "odgovor_odsviran", "seq": 6}]),
                      # no code read-back at all: a turn with a tag was interrupted, but without a cut-out read-back (a
                      # model phrase)
                      ("перебит ход без сверки кода", [{"ev": "tag_pre_potvrde", "seq": 5},
                                                       {"ev": "prekid", "seq": 5, "razlog": "perebivanje"}]),
                      # an interrupted turn has a code read-back but the tag is not waiting (calendar refusal): no
                      # waiting, no mechanism
                      ("перебит razrez без ожидания", [{"ev": "razrez", "seq": 5, "fraza": "pre_potvrde"},
                                                       {"ev": "prekid", "seq": 5, "razlog": "perebivanje"}]),
                      # the run is given but has no event log: the mechanism is unproven: NO, not «not applicable»
                      # (otherwise s23 would silently go unchecked)
                      ("прогон указан, журнала нет", None)):
        with tempfile.TemporaryDirectory() as run:
            if dog is not None:
                with open(os.path.join(run, "s23_sverka_prekid_dogadjaji.jsonl"), "w", encoding="utf-8") as f:
                    for e in [{"ev": "spreman", "konfig": {"ime": "K9PO"}}] + dog:
                        f.write(json.dumps(e, ensure_ascii=False) + "\n")
            rr = [red(rep="1", seq="6", odgovor="Upisano.", cuo="Upisano.", **sc23)]
            dobi[opis] = {b: c for a, b, c in analysis.provere(rr, run)}.get("sverka_ponovljena_odsvirana")
    rr = [red(rep="1", seq="6", odgovor="Upisano.", cuo="Upisano.", **sc23)]
    dobi["без журнала"] = {b: c for a, b, c in analysis.provere(rr)}.get("sverka_ponovljena_odsvirana")
    proveri("s23 checks the mechanism: the code's repeat of the read-back finished sounding; without it, without a run or without a log in "
            "the run: NO",
            {k: dobi[k] for k in ("повтор дозвучал", "повтор не дозвучал", "повтора не было", "без журнала",
                                  "прогон указан, журнала нет")}
            == {"повтор дозвучал": True, "повтор не дозвучал": False, "повтора не было": False, "без журнала": False,
                "прогон указан, журнала нет": False},
            str(dobi))
    proveri("the code read-back is not interrupted (the model's number read-out was interrupted, a turn without a code read-back or without "
            "a waiting tag): the mechanism check does not apply to the run",
            {k: dobi[k] for k in ("перебито чтение модели", "перебит ход без сверки кода", "перебит razrez без ожидания")}
            == {"перебито чтение модели": None, "перебит ход без сверки кода": None, "перебит razrez без ожидания": None},
            str(dobi))


async def u_glas_reci():
    """Feeding the voice by whole words at any chunk boundary of the stream. The Gemini transcript comes in chunks
    with a leading space («doktorke Marković», « slobodni termini»): a word is finished when a space follows it,
    including the space of the next chunk (approval only at sentence ends would hold the whole sentence). A word that
    may continue, and a trailing number, are not fed."""
    from receptionist import agent

    async def po_kuscima(komadi):
        g, p = glas_sa_lazom(), poziv_stub("K9P")
        o = agent.Odgovor(3, "Šta vam treba?")
        posle = []
        for k in komadi:
            o.text += k
            await agent.Poziv._u_glas(p, o, g, kraj=False)
            posle.append("".join(m["inputs"][0]["text"] for m in g.ws.poslato if m.get("inputs")))
        await agent.Poziv._u_glas(p, o, g, kraj=True)
        kraj = "".join(m["inputs"][0]["text"] for m in g.ws.poslato if m.get("inputs"))
        return posle, kraj, p

    posle, kraj, p = await po_kuscima(["Odlično. Potrebno mi je ", "vaše ime", " i prezime", " radi potvrde", " termina."])
    # a trailing «je» is held by the copula guard (_SPONA_KRAJ), then word by word, from 2 words per feed
    proveri("chunks with a leading space: a word is fed as soon as the next chunk arrives, not at the end of the sentence",
            posle[0] == "" and posle[1] == "Odlično. Potrebno mi je vaše " and posle[2] == "Odlično. Potrebno mi je vaše ime i "
            and posle[3] == "Odlično. Potrebno mi je vaše ime i prezime radi "
            and " ".join(kraj.split()) == "Odlično. Potrebno mi je vaše ime i prezime radi potvrde termina."
            and not p.zamene, f"{posle} {kraj!r}")
    posle, kraj, _ = await po_kuscima(["Dobar ", "da", "n, kako", " mogu", " da pomognem?"])
    proveri("a word at a chunk seam («da» | «n, kako») is not fed as a fragment: «dan,» is fed whole, «kako» waits",
            posle[:3] == ["Dobar "] * 3 and posle[3] == "Dobar dan, kako " and not any(x.endswith("da") for x in posle)
            and " ".join(kraj.split()) == "Dobar dan, kako mogu da pomognem?", f"{posle} {kraj!r}")
    posle, kraj, p = await po_kuscima(["Pregled košta ", "tri", " hiljade", " dinara."])
    proveri("a trailing number is not fed on the next chunk's space («tri» | « hiljade»), the answer sounds whole",
            posle[:3] == ["Pregled košta "] * 3 and " ".join(kraj.split()) == "Pregled košta tri hiljade dinara."
            and not p.zamene, f"{posle} {kraj!r} {p.zamene}")


def doslovno_vreme():
    """A copula «i» in speech counts only in the place of an HH:MM time of the code text."""
    from receptionist.engine import doslovno
    sv = "Upisujem: Jelena Stojanović, telefon nula šest četiri, četvrtak, 10:30, doktorka Marković. Da li je sve tačno?"
    proveri("time: «deset i trideset» is verbatim-equal to the read-back's «10:30» (Gemini)",
            doslovno(sv, sv.replace("10:30", "deset i trideset")) and doslovno(sv, sv)
            and doslovno(sv, sv.replace("10:30", "deset trideset")), sv)
    proveri("time: «i» between numbers outside a time is not a copula: «dva i tri» is not equal to «23»",
            not doslovno("Broj 23.", "Broj dva i tri.") and not doslovno("Broj 064 23.", "Broj nula šest četiri dva i tri."),
            "dva i tri")
    proveri("time: a single copula: «deset i i trideset» and «deset i trideset i» are not equal to «10:30»",
            not doslovno("10:30", "deset i i trideset") and not doslovno("10:30", "deset i trideset i")
            and not doslovno("10:30", "jedanaest i trideset"), "")


async def s2s_g3():
    """The code read-back as the engine's verbatim speech, STREAMED through a real Poziv. Gemini speaks the
    read-back at speech pace; when all audio was accumulated until the end of the phrase, the caller heard 10+ s of
    silence after «да», the bot hung up and there was no booking. Audio goes out in chunks whose transcript is a
    verbatim prefix of the code text; not a byte before the match; on a mismatch, the deadline or a vendor refusal
    the rest is in our voice."""
    from receptionist import agent, analysis, engine
    tag = "[ZAKAZI|Jelena Stojanović|0642223344|četvrtak 10:30|dr Marković|pregled]"
    REC = 3200  # audio per word 400 ms: the release (chunk mark minus 200 ms) is visible in bytes

    def hod(koraci, kod_glas="dvizhok"):
        """A function-call turn: the code read-back sounds as an izgovori stream following the steps koraci(tekst):
        ("text", chunk), ("zvuk", byte), ("spavaj", seconds), ("greska", exception). Returns (p, d, stanje);
        stanje["zatvoren"] means the stream is closed (the vendor session is released)."""
        p, d = s2s_poziv([("akcija", tag + " "), ("zvuk", b"M"), ("text", "Zakazala sam vas za četvrtak."),
                          ("kraj_zvuka",)], (b"D", None), kod_glas)
        p.history = [{"role": "user", "content": "Jelena Stojanović, broj 064 222 33 44."}]
        stanje = {"zatvoren": False, "t_kraj": None}

        async def izgovori(tekst, jezik, seq=None):
            d.izgovoreno.append(tekst)
            stanje["seq"] = seq
            try:
                for k in koraci(tekst):
                    if k[0] == "text":
                        yield "text", k[1], time.monotonic()
                    elif k[0] == "zvuk":
                        yield "audio", k[1], time.monotonic()
                    elif k[0] == "spavaj":
                        await asyncio.sleep(k[1])
                    elif k[0] == "greska":
                        raise k[1]
                stanje["t_kraj"] = time.monotonic()
            finally:
                stanje["zatvoren"] = True
        d.izgovori = izgovori
        return p, d, stanje

    def recima(tekst, zamena=None):
        """Engine speech at Gemini's pace: a word chunk (with a leading space) comes ahead of its audio."""
        out = []
        for i, w in enumerate((zamena or tekst).split()):
            out += [("text", (" " if i else "") + w), ("spavaj", 0.002), ("zvuk", b"D" * REC)]
        return out

    async def igraj(p, d, seq=1):
        o = await s2s_hod(p, d, "Može četvrtak u 10:30 kod doktorke Marković.", seq=seq)
        sv = [kw.get("text") for e, kw in p.dogadjaji if e == "razrez"]
        dos = [kw for e, kw in p.dogadjaji if e == "s2s_doslovno"]
        nas = [kw for e, kw in p.dogadjaji if e == "s2s_nas_glas"]
        ev = [{"ev": e, **kw} for e, kw in p.dogadjaji]
        dos = dos[0] if dos else {}
        return o, (sv[0] if sv else ""), dos, nas, analysis.uslisano(ev, dos.get("seq"))

    # 1. verbatim match: all engine audio, in order, the first audio long before the end of the stream
    p, d, st = hod(lambda t: recima(t) + [("spavaj", 0.3)])
    o, sv, dos, nas, cuo = await igraj(p, d)
    zvuk = b"".join(o.audio)
    proveri("the read-back matched verbatim: all engine audio sounds in order, none of our voice",
            sv and dos.get("ok") is True and zvuk == b"D" * REC * len(sv.split()) and not nas and not d.nas.poslato
            and b"M" not in zvuk and st["zatvoren"] and cuo == sv and p.ceka_potvrdu == tag,
            f"{len(zvuk)} {dos} {nas} {cuo!r}")
    proveri("the first audio of the read-back goes out before the engine speech ends (a stream, not all audio after turnComplete)",
            isinstance(dos.get("prvi_zvuk_ms"), int) and dos["prvi_zvuk_ms"] <= dos["ms"] - 250,
            f"prvi {dos.get('prvi_zvuk_ms')} ms {dos.get('ms')}")

    # 2. the read-back time spoken in words: «deset i trideset» for «10:30» is the same engine speech, no voice of ours
    p, d, st = hod(lambda t: recima(t, t.replace("10:30", "deset i trideset")))
    o, sv, dos, nas, cuo = await igraj(p, d)
    proveri("«10:30» spoken as «deset i trideset» is verbatim, the engine speech sounds whole",
            "10:30" in sv and dos.get("ok") is True and not nas and b"N" * 160 not in o.audio
            and b"".join(o.audio) == b"D" * REC * len(sv.replace("10:30", "deset i trideset").split()), f"{dos} {nas}")

    # 3. audio arrived, the transcript is foreign at once: no engine byte, the whole read-back in our voice, stream
    # closed
    p, d, st = hod(lambda t: [("zvuk", b"D" * REC), ("zvuk", b"D" * REC), ("text", "Nešto"), ("zvuk", b"D" * REC),
                              ("text", " sasvim drugo"), ("text", " danas."), ("spavaj", 0.5), ("zvuk", b"D" * REC)])
    o, sv, dos, nas, cuo = await igraj(p, d)
    proveri("the transcript is not the start of the read-back: no engine audio byte, the whole read-back in our voice, stream closed",
            b"D" not in b"".join(o.audio) and dos.get("ok") is False and dos.get("razlog") == "razislo"
            and "pusteno_tekst" not in dos and [x["tekst"] for x in nas] == [sv] and d.nas.poslato == [sv + " "]
            and st["zatvoren"] and st["t_kraj"] is None and cuo == sv, f"{dos} {nas} {d.nas.poslato}")

    # 4. the start matched (12 words, 4.8 s of audio), then the speech diverged: what surely sounded is the engine's,
    # the rest ours
    def razilazi(t):
        r = t.split()
        return recima(" ".join(r[:12])) + [("text", " nešto"), ("zvuk", b"D" * REC), ("text", " drugo"),
                                           ("zvuk", b"D" * REC), ("text", " sasvim"), ("spavaj", 0.5)]
    p, d, st = hod(razilazi)
    o, sv, dos, nas, cuo = await igraj(p, d)
    zvuk = b"".join(o.audio)
    deo = dos.get("pusteno_tekst", "")
    proveri("a divergence mid-speech: engine audio only for the matched start, then the rest in our voice",
            dos.get("ok") is False and dos.get("razlog") == "razislo" and 0 < zvuk.count(b"D") <= REC * 12
            and zvuk.endswith(b"N" * 160) and deo and sv.startswith(deo) and nas
            and " ".join((deo + " " + nas[0]["tekst"]).split()) == " ".join(sv.split())
            and d.nas.poslato == [nas[0]["tekst"] + " "] and st["zatvoren"], f"{len(zvuk)} {dos} {nas}")
    proveri("uslisano for a partial verbatim speech: what the engine sounded and the rest in our voice",
            " ".join(cuo.split()) == " ".join(sv.split()), f"{cuo!r} {sv!r}")

    # The deadlines are replaced by the checks below, so the product values are checked here, before the replacement
    proveri("product deadlines: the first audio of verbatim speech within 3 s, the stream pause after a release at most 2 s",
            engine.IZGOVORI_PRVI_S == 3.0 and engine.IZGOVORI_PAUZA_S == 2.0,
            f"{engine.IZGOVORI_PRVI_S} {engine.IZGOVORI_PAUZA_S}")

    # 5. first-audio deadline: audio flows, no transcript: our voice at IZGOVORI_PRVI_S, waiting for the speech end is
    # not allowed
    stari = engine.IZGOVORI_PRVI_S, engine.IZGOVORI_PAUZA_S
    engine.IZGOVORI_PRVI_S, engine.IZGOVORI_PAUZA_S = 0.2, 0.2
    try:
        p, d, st = hod(lambda t: [("zvuk", b"D" * REC), ("spavaj", 1.5), ("text", t)])
        t0 = time.monotonic()
        o, sv, dos, nas, cuo = await igraj(p, d)
        trajalo = time.monotonic() - t0
        proveri("first-audio deadline: the caller does not wait for the engine speech to end: the rest in our voice, stream closed",
                dos.get("razlog") == "rok" and b"D" not in b"".join(o.audio) and nas and nas[0]["tekst"] == sv
                and trajalo < 1.0 and st["zatvoren"] and st["t_kraj"] is None, f"{trajalo:.2f} {dos}")
        # audio arrived, no transcript by the deadline: «greska: rok», but the vendor did speak: usage is expected
        # (govorio)
        proveri("deadline with audio arrived: the transcript is «greska: rok», vendor speech started (govorio), the counter waits for "
                "its usage", dos.get("transkript") == "greska: rok" and dos.get("govorio") is True, f"{dos}")
        # Audio flows evenly, no transcript at all: the first-audio deadline is not extended by stream events before the
        # first release, otherwise the caller waits for the engine speech to end (10+ s of silence)
        p, d, st = hod(lambda t: [k for _ in range(30) for k in (("zvuk", b"D" * REC), ("spavaj", 0.05))] + [("text", t)])
        o, sv, dos, nas, cuo = await igraj(p, d)
        proveri("audio without a transcript in an even stream: rok at the first-audio deadline, stream events do not extend it",
                dos.get("razlog") == "rok" and dos.get("ms", 9999) < 600 and b"D" not in b"".join(o.audio)
                and nas and nas[0]["tekst"] == sv and st["t_kraj"] is None and st["zatvoren"], f"{dos} {nas}")
        # The stream pause is shorter than the first-audio deadline and differs from it. Deadline 1 s, pause 0.2 s:
        # the first audio after 0.5 s is within the deadline; a 0.5 s pause after a release is already rok
        engine.IZGOVORI_PRVI_S, engine.IZGOVORI_PAUZA_S = 1.0, 0.2
        p, d, st = hod(lambda t: [("spavaj", 0.5)] + recima(t))
        o, sv, dos, nas, cuo = await igraj(p, d)
        proveri("first audio after 0.5 s with a 1 s deadline and a 0.2 s pause: within the deadline, the engine speech whole",
                dos.get("ok") is True and not nas and b"".join(o.audio) == b"D" * REC * len(sv.split()), f"{dos} {nas}")
        p, d, st = hod(lambda t: recima(" ".join(t.split()[:12])) + [("spavaj", 0.5)] + recima(t)[36:])
        o, sv, dos, nas, cuo = await igraj(p, d)
        proveri("a 0.5 s pause after a release with a 0.2 s pause limit and a 1 s first-audio deadline: rok, the rest in our voice",
                dos.get("razlog") == "rok" and b"D" in b"".join(o.audio) and nas and st["t_kraj"] is None
                and " ".join(cuo.split()) == " ".join(sv.split()), f"{dos} {nas}")
        engine.IZGOVORI_PRVI_S, engine.IZGOVORI_PAUZA_S = 0.2, 0.2
        # 5b. the stream flows evenly, longer than the first-audio deadline: after a release the pause extends the
        # deadline, the speech is not cut
        engine.IZGOVORI_PAUZA_S = 0.5

        def ravno(t):
            return [k for x in recima(t) for k in ([x, ("spavaj", 0.03)] if x[0] == "zvuk" else [x])]
        p, d, st = hod(ravno)
        o, sv, dos, nas, cuo = await igraj(p, d)
        proveri("an even stream longer than the first-audio deadline is not cut: the deadline is extended after a release",
                dos.get("ok") is True and dos["ms"] > 400 and not nas, f"{dos.get('ms')} {dos.get('razlog')} {nas}")
        engine.IZGOVORI_PAUZA_S = 0.2
        # 6. a stream pause after a release longer than IZGOVORI_PAUZA_S: the rest in our voice
        p, d, st = hod(lambda t: recima(" ".join(t.split()[:12])) + [("spavaj", 1.5)] + recima(t)[36:])
        o, sv, dos, nas, cuo = await igraj(p, d)
        proveri("a stream pause after a release longer than the limit: the rest in our voice, the session is released",
                dos.get("razlog") == "rok" and b"D" in b"".join(o.audio) and nas and st["zatvoren"]
                and " ".join(cuo.split()) == " ".join(sv.split()), f"{dos} {nas}")
    finally:
        engine.IZGOVORI_PRVI_S, engine.IZGOVORI_PAUZA_S = stari

    # 7. a vendor refusal mid-speech: what was released sounds, the rest in our voice
    p, d, st = hod(lambda t: recima(" ".join(t.split()[:12])) + [("greska", RuntimeError("veza"))])
    o, sv, dos, nas, cuo = await igraj(p, d)
    proveri("a vendor refusal mid-speech: the released part sounded, the rest in our voice",
            dos.get("ok") is False and dos.get("razlog") == "RuntimeError" and b"D" in b"".join(o.audio)
            and nas and " ".join(cuo.split()) == " ".join(sv.split()) and st["zatvoren"], f"{dos} {nas}")

    # 7b. a vendor refusal before the first event: the speech has not started (govorio False), usage is not expected
    p, d, st = hod(lambda t: [("greska", RuntimeError("veza"))])
    o, sv, dos, nas, cuo = await igraj(p, d)
    proveri("a vendor refusal before the first audio and text: the speech has not started (govorio False), the read-back in our voice",
            dos.get("ok") is False and dos.get("govorio") is False and dos.get("transkript") == "greska: RuntimeError"
            and nas and nas[0]["tekst"] == sv, f"{dos} {nas}")

    # 7c. The vendor sent a correct transcript without audio: the caller would hear silence; this is not a success,
    # the whole read-back goes in our voice
    p, d, st = hod(lambda t: [("text", t)])
    o, sv, dos, nas, cuo = await igraj(p, d)
    proveri("a correct transcript without engine audio is not verbatim, the whole read-back in our voice",
            dos.get("ok") is False and b"D" not in b"".join(o.audio) and nas and nas[0]["tekst"] == sv
            and d.nas.poslato == [sv + " "] and cuo == sv, f"{dos} {nas}")
    # A stream of «text only, no audio»: the vendor did speak (govorio), usage is expected; if the adapter stays silent
    # about usage, the rashod counter on this turn's log gives a measurement failure, not a silent zero
    import tempfile
    from receptionist import cost
    with tempfile.TemporaryDirectory(prefix="dogadjaji_") as dd:
        with open(f"{dd}/s01_dogadjaji.jsonl", "w", encoding="utf-8") as f:
            for e, kw in p.dogadjaji:
                f.write(json.dumps({"ev": e, **kw}, ensure_ascii=False, default=str) + "\n")
        r = cost.prebroj(dd)
    proveri("text only without audio: govorio True, the rashod counter on the turn log: MEASUREMENT FAILURE (speech without usage)",
            dos.get("govorio") is True and any("verbatim speech by engine 1, usage present for 0" in x for x in r["provali"]),
            f"{dos.get('govorio')} {r['provali']}")

    # 7d. A word seam and a number seam in the transcript (a chunk ended mid-word): one chunk that is not a prefix of
    # the text is not a divergence: the engine speech sounds whole
    def sav(t):
        out = []
        for k in recima(t, t.replace("10:30", "deset i trideset")):
            w = k[1].strip() if k[0] == "text" else ""
            if w.startswith("Stojanovi") or w == "trideset":
                pola = (" " if k[1].startswith(" ") else "") + w[:3]
                out += [("text", pola), ("spavaj", 0.002), ("text", w[3:])]
            else:
                out.append(k)
        return out
    p, d, st = hod(sav)
    o, sv, dos, nas, cuo = await igraj(p, d)
    proveri("a word seam («Sto|janović») and a number seam («tri|deset») in the transcript are not a divergence, the engine speech whole",
            "Stojanovi" in sv and "10:30" in sv and dos.get("ok") is True and not nas
            and b"".join(o.audio) == b"D" * REC * len(sv.replace("10:30", "deset i trideset").split()), f"{dos} {nas}")

    # 7e. OpenAI sends transcript deltas inside a word; live runs ended in razislo on «Zav» and «Upis» with correct
    # speech. The deltas below are a RECONSTRUCTION: there is no raw OpenAI capture (the DIAG_SIROVO hook is meant to
    # collect one), only the final transcripts «Zav», «Upis» in s2s_doslovno are known. A word is cut into 2-character
    # chunks, both letters («Up|is|uj|em:») and numerals («če|ti|ri», «tr|id|es|et»: wer.norm of an unfinished numeral
    # is not the start of the text digits). Only finished words can diverge.
    def po_slogu(t, zamena=None):
        out = []
        for i, w in enumerate((zamena or t).split()):
            delovi = [w[j:j + 2] for j in range(0, len(w), 2)]
            for j, x in enumerate(delovi):
                out += [("text", (" " if i and not j else "") + x), ("spavaj", 0.001)]
            out.append(("zvuk", b"D" * REC))
        return out
    p, d, st = hod(lambda t: po_slogu(t, t.replace("10:30", "deset i trideset")))
    o, sv, dos, nas, cuo = await igraj(p, d, seq=6)
    proveri("verbatim speech gets the turn number (izgovori seq): the adapter's usage and «no usage» events name the turn",
            st.get("seq") == 6 and dos.get("seq") == 6, f"{st.get('seq')} {dos.get('seq')}")
    proveri("transcript deltas inside words («Up|is|uj|em:», «če|ti|ri») with correct speech are not a divergence, the engine speech "
            "is whole, none of our voice",
            "Upisujem" in sv and "četiri" in sv and dos.get("ok") is True and not nas and not d.nas.poslato
            and b"".join(o.audio) == b"D" * REC * len(sv.replace("10:30", "deset i trideset").split()),
            f"{dos} {nas} {len(b''.join(o.audio))}")
    # «dva|de|set»: an unfinished «dva» is the digit 2 by wer.norm, «dvade» is not a number; no chunk is a divergence
    zk = engine.ZadrzanKoda(d, "g3-n44", asyncio.Queue(), "sr", "Cena je dvadeset tri dinara.")
    stope = []
    for x in ("Cena je dva", "de", "set", " tri", " di", "na", "ra."):
        await zk.dodaj_tekst(x)
        stope.append(zk.razislo())
    proveri("«dva|de|set» and «di|na|ra»: no chunk is a divergence", stope == [False] * 7, str(stope))
    # control: a finished word diverged (the same in-word deltas): still a divergence, the rest in our voice
    p, d, st = hod(lambda t: po_slogu(t, t.replace("10:30", "deset i trideset").replace("Stojanović", "Petrović")))
    o, sv, dos, nas, cuo = await igraj(p, d)
    zvuk = b"".join(o.audio)
    proveri("control: a finished word diverged («Petrović» instead of «Stojanović»): razislo, engine audio only "
            "up to it, the rest in our voice",
            dos.get("ok") is False and dos.get("razlog") == "razislo" and zvuk.count(b"D") <= REC * 2 and nas
            and "Stojanović" in nas[0]["tekst"] and " ".join(cuo.split()) == " ".join(sv.split()) and st["zatvoren"],
            f"{dos} {nas} {zvuk.count(b'D')}")

    # 8. Closing the stream is slusaj's duty, not the garbage collector's. On a divergence the stream stands at a yield;
    # without aclose only the collector hook closes it when the last reference is gone, and anyone may hold a reference
    # (the traceback of a cancelled task, the caller): then the vendor session stays open. The test holds the reference.
    tekst = "Upisujem: Jelena Stojanović, telefon nula šest četiri."
    p, d, _ = hod(lambda t: [])
    st8 = {"zatvoren": False, "dalje": False}

    async def tuj(koraci):
        try:
            for k in koraci:
                yield k[0], k[1], time.monotonic()
            st8["dalje"] = True
        finally:
            st8["zatvoren"] = True
    tok = tuj([("audio", b"D" * REC), ("text", "Nešto"), ("text", " sasvim"), ("text", " drugo"), ("text", " danas.")])
    zk = engine.ZadrzanKoda(d, "g3-k14", asyncio.Queue(), "sr", tekst)
    razlog = await zk.slusaj(tok)
    zatvoren_na_povratku = st8["zatvoren"]
    try:
        await tok.__anext__()
        iscrpljen = False
    except StopAsyncIteration:
        iscrpljen = True
    proveri("a divergence: the stream is closed by slusaj itself by its return, although the caller holds a reference to the stream",
            razlog == "razislo" and zatvoren_na_povratku and iscrpljen and not st8["dalje"] and zk.pusteno == 0,
            f"{razlog} {zatvoren_na_povratku} {iscrpljen} {st8}")

    # 9. An interruption during verbatim speech: the s2s turn task (Zadrzan.zadatak) must not live until the end of the
    # call, otherwise the vendor keeps finishing a read-back the caller no longer hears (the reader is stopped) and we
    # pay for it, and after it the rest in our voice would sound at the deadline. On an interruption the speech is
    # cancelled and the vendor stream is closed at once.
    def dolgo(t):
        r = t.split()
        return recima(" ".join(r[:4])) + [("spavaj", 1.5)] + recima(" ".join(r[4:]))[1:]

    async def snimi(put, p, o):
        if put == "prekid: звучащий ход":
            p.playing_reply = o
            await p._prekid("perebivanje")
        elif put == "prekid: ход ждёт решения звука":
            p.playing_reply = None  # something else sounds (or nothing): the zvuk_ceka branch cancels the turn
            p.zvuk_ceka[o.seq] = o
            await p._prekid("perebivanje")
        else:  # the caller kept talking: the turn is cancelled before audio
            p.cur = o
            await p._otkazi(o, "zvonjac_nastavio")

    for put in ("prekid: звучащий ход", "prekid: ход ждёт решения звука", "otkazi: звонящий продолжил"):
        p, d, st = hod(dolgo)
        o = agent.Odgovor(1, "Može četvrtak u 10:30 kod doktorke Marković.")
        await p._odgovor(o)
        z9 = next(iter(d.konteksti.values()))

        async def pusteno_ima():
            while not (d.izgovoreno and b"D" in b"".join(o.audio)):
                await asyncio.sleep(0.01)
        await asyncio.wait_for(pusteno_ima(), 2)
        t0 = time.monotonic()
        await snimi(put, p, o)
        for _ in range(20):
            await asyncio.sleep(0)
        zatvoren, zadatak_gotov, za = st["zatvoren"], z9.zadatak.done(), round(time.monotonic() - t0, 3)
        await asyncio.sleep(0.3)
        ev9 = [e for e, _ in p.dogadjaji]
        snjato = [kw for e, kw in p.dogadjaji if e == "s2s_snjato"]
        proveri(f"turn cancellation ({put}): verbatim speech cancelled at once: s2s task cancelled, vendor stream closed, our voice "
                "does not sound", zatvoren and zadatak_gotov and z9.zadatak.cancelled() and za < 0.2 and st["t_kraj"] is None
                and snjato == [{"seq": 1, "faza": "izgovori", "razlog": "perebivanje"}] and "s2s_doslovno" not in ev9
                and "s2s_nas_glas" not in ev9
                and not d.nas.poslato, f"{zatvoren} {zadatak_gotov} {za} {snjato} {ev9[-6:]} {d.nas.poslato}")
        if not z9.zadatak.done():
            z9.zadatak.cancel()
            await asyncio.wait({z9.zadatak})
    # 9d. The call ended during the verbatim speech of a read-back: the caller hung up. The speech is cancelled by the
    # end of the call: an s2s_snjato event with the reason kraj_zvonka and the speech turn (a silent cancel would leave
    # the counter printing «no usage arrived» without a reason); the read-back was not heard: sverka_prekinuta with
    # the read-back turn and the same reason
    p, d, st = hod(dolgo)
    o = agent.Odgovor(1, "Može četvrtak u 10:30 kod doktorke Marković.")
    p.cur = o  # the turn sounds (Poziv.cur): the cancellation seq is not empty
    await p._odgovor(o)
    z9g = next(iter(d.konteksti.values()))

    async def pusteno_g(d, o):  # verbatim speech has started and its audio already reaches the caller
        while not (d.izgovoreno and b"D" in b"".join(o.audio)):
            await asyncio.sleep(0.01)
    await asyncio.wait_for(pusteno_g(d, o), 2)
    p.brzi = None
    p.cur = agent.Odgovor(2, "Halo?")  # a new turn started before the call ended: the cancelled speech is turn 1, not 2
    await agent.Poziv.close(p)
    await asyncio.wait({z9g.zadatak}, timeout=1)
    snjato = [kw for e, kw in p.dogadjaji if e == "s2s_snjato"]
    sv = [kw for e, kw in p.dogadjaji if e in ("sverka_prekinuta", "sverka_bez_odgovora")]
    # The cancellation seq is the turn passed to the speech adapter (izgovori seq=): with the same seq the adapter
    # writes s2s_potrosnja_nema, and the counter links the reason to the measurement failure through it
    proveri("the call ended during verbatim speech: one s2s_snjato with razlog kraj_zvonka and the speech turn, the vendor stream "
            "is closed, the read-back event on closing carries the read-back turn and the reason",
            st["seq"] == 1 and snjato == [{"seq": 1, "faza": "izgovori", "razlog": "kraj_zvonka"}] and st["zatvoren"]
            and z9g.zadatak.cancelled() and sv == [{"tag": tag, "seq": 1, "razlog": "kraj_zvonka"}], f"{snjato} {sv} {st}")
    # speech interrupted and then closed by the call end gives one cancellation event (the interruption), the call end
    # does not repeat it
    p, d, st = hod(dolgo)
    o = agent.Odgovor(1, "Može četvrtak u 10:30 kod doktorke Marković.")
    await p._odgovor(o)
    await asyncio.wait_for(pusteno_g(d, o), 2)
    z9d = next(iter(d.konteksti.values()))
    # an interruption and the call end in a row, no loop iteration between them: the speech task is cancelled, not yet
    # finished
    await d.prekini_hod(z9d.cid, 1)
    await d.zatvori()
    await asyncio.wait({z9d.zadatak}, timeout=1)
    snjato = [kw.get("razlog") for e, kw in p.dogadjaji if e == "s2s_snjato"]
    proveri("speech cancelled by an interruption is not cancelled a second time by a call end right after",
            snjato == ["perebivanje"] and z9d.zadatak.cancelled(), f"{snjato}")
    # 9c. The verbatim speech has already ended (a divergence, the rest in our voice): a turn cancellation does not
    # count it as cancelled: the usage and the s2s_doslovno result are already in the log, otherwise the counter would
    # wait for a second usage and report a false measurement failure
    p, d, st = hod(lambda t: [("zvuk", b"D" * REC), ("text", "Nešto"), ("text", " sasvim"), ("text", " drugo")])

    async def nas_bez_kraja(cid, odbaci=False):
        pass
    d.nas.close_ctx = nas_bez_kraja  # our voice is still sounding: the context task waits for its end
    o = agent.Odgovor(1, "Može četvrtak u 10:30 kod doktorke Marković.")
    await p._odgovor(o)
    for _ in range(200):
        if d.nas.poslato:
            break
        await asyncio.sleep(0.01)
    p.playing_reply = o
    await p._prekid("perebivanje")
    z9v = next(iter(d.konteksti.values()))
    proveri("turn cancellation after verbatim speech (the rest sounds in our voice): the engine speech does not count as cancelled",
            d.nas.poslato and [e for e, _ in p.dogadjaji].count("s2s_doslovno") == 1
            and not [e for e, _ in p.dogadjaji if e == "s2s_snjato"], f"{[e for e, _ in p.dogadjaji][-6:]}")
    if not z9v.zadatak.done():
        z9v.zadatak.cancel()
        await asyncio.wait({z9v.zadatak})
    # 9b. the turn is cancelled before the verbatim speech (the context is still open): no read-back is ordered from the
    # vendor, nothing to cancel
    p, d, st = hod(lambda t: recima(t))
    await d.prekini_hod("nema-takvog", 1)  # a foreign context: nothing
    izl = await d.izlaz("sr")
    await izl.open_ctx("c9b")
    await d.prekini_hod("c9b", 7)
    await izl.send("c9b", "Upisujem: Jelena Stojanović, telefon nula šest četiri. Da li je sve tačno?")
    z9b = d.konteksti["c9b"]
    z9b.tekst_gotov.set()
    await izl.close_ctx("c9b")
    await asyncio.wait_for(z9b.zadatak, 2)
    proveri("cancelled before verbatim speech: no read-back ordered from the vendor, our voice does not sound, no cancellation events",
            z9b.snjat and not d.izgovoreno and not d.nas.poslato
            and not [e for e, _ in p.dogadjaji if e in ("s2s_snjato", "s2s_doslovno", "s2s_nas_glas")],
            f"{d.izgovoreno} {d.nas.poslato} {[e for e, _ in p.dogadjaji][-6:]}")
    # 9e. The end of a call cancels only a running verbatim speech (Zadrzan.izgovara). An open context with no speech,
    # because it has ended (the rest still sounds in our voice) or has not started (the turn waits for text), is not
    # finished by its task either, but no cancellation event is written for it: otherwise the counter would report a
    # «speech cancelled by the call end» failure for speech that did not exist or whose usage is already in the log
    p, d, st = hod(lambda t: [("zvuk", b"D" * REC), ("text", "Nešto"), ("text", " sasvim"), ("text", " drugo")])
    d.nas.close_ctx = nas_bez_kraja
    o = agent.Odgovor(1, "Može četvrtak u 10:30 kod doktorke Marković.")
    p.cur = o  # the turn sounds (Poziv.cur): a finished speech has a seq, so cancelling it «by seq» would be false
    await p._odgovor(o)
    for _ in range(200):
        if d.nas.poslato:
            break
        await asyncio.sleep(0.01)
    z9e = next(iter(d.konteksti.values()))
    izl = await d.izlaz("sr")
    await izl.open_ctx("c9e")
    await izl.send("c9e", "Upisujem: Jelena Stojanović, telefon nula šest četiri. Da li je sve tačno?")
    await izl.close_ctx("c9e")  # the turn text has not ended: the task waits for it, verbatim speech has not started
    z9t = d.konteksti["c9e"]
    for _ in range(20):
        await asyncio.sleep(0)
    otvoreni = [(z.izgovara, z.snjat, z.zadatak.done()) for z in (z9e, z9t)] + [z9e.seq]
    await d.zatvori()
    await asyncio.wait({z9e.zadatak, z9t.zadatak}, timeout=1)
    proveri("the call end without a running verbatim speech (ended, our voice sounds; the turn waits for text): the tasks are "
            "cancelled, no cancellation events",
            otvoreni == [(False, False, False)] * 2 + [1] and d.nas.poslato and not d.izgovoreno[1:]
            and z9e.zadatak.cancelled() and z9t.zadatak.cancelled()
            and not [e for e, _ in p.dogadjaji if e == "s2s_snjato"], f"{otvoreni} {[e for e, _ in p.dogadjaji][-6:]}")
    # 9f. s2s context events carry the turn of their own context (S2SIzlaz.open_ctx: a call turn opens the context
    # before its task), not Poziv.cur at the time of the event: by the guard's refusal the caller has already started
    # a new turn or the turn is cancelled (live: s2s_odbaceno without seq in 23 of 37); a foreign turn at opening gives
    # seq None
    p, d, st = hod(lambda t: recima(t))
    izl = await d.izlaz("sr")
    o5, o6 = agent.Odgovor(5, "Koliko košta pregled?"), agent.Odgovor(6, "A popust?")
    p.cur = o5
    await izl.open_ctx(o5.cid)
    await izl.open_ctx("tudji-kontekst")
    z5 = d.konteksti[o5.cid]
    z5.dodaj_zvuk(b"A" * 4000, 0.0)
    await z5.dodaj_tekst("Pregled košta ")
    z5.dodaj_zvuk(b"A" * 8000, 0.0)
    await z5.dodaj_tekst("tri hiljade dinara. Popust je dvadeset posto.")
    p.cur = o6  # a new turn started: the release and the guard's refusal for turn 5 come later
    await izl.send(o5.cid, "Pregled košta tri hiljade dinara.")
    await izl.close_ctx(o5.cid, odbaci=True)
    p.cur = None
    await izl.close_ctx("tudji-kontekst", odbaci=True)
    await asyncio.wait({d.konteksti[o5.cid].zadatak, d.konteksti["tudji-kontekst"].zadatak}, timeout=1)
    od = [kw.get("seq") for e, kw in p.dogadjaji if e == "s2s_odbaceno"]
    pu = [(e, kw.get("seq")) for e, kw in p.dogadjaji if e in ("s2s_pusten", "s2s_pusten_do")]
    proveri("release and guard refusal of turn 5 after turn 6 started: s2s_pusten and s2s_odbaceno carry the turn of their "
            "own context (5); a context opened by a foreign turn has seq None",
            od == [5, None] and pu and ("s2s_pusten", 5) in pu and all(x == 5 for _, x in pu), f"{od} {pu}")


def pribor_zivost():
    """Checks of the live conversation s25-s27 and the liveness summary (analysis)."""
    import json as _json
    import tempfile
    proveri("liveness: a repeat of the interrupted text: the share of words", analysis.ponovljeno_perebijeno(
        "Slobodni termini su sutra u dvanaest ili subota u deset časova.",
        "Slobodni termini su sutra u dvanaest ili subota u deset časova.") == 1.0)
    proveri("liveness: a short interrupted text is not measured", analysis.ponovljeno_perebijeno("Da, može.", "Može.") is None)
    proveri("liveness: the start of an answer: two words without tags",
            analysis.pocetak("[ZAKAZI|a|b] Izvinite, ispravka: taj termin") == "izvinite ispravka")
    z = analysis.zivost([red(cuo="Izvinite, nisam čula."), red(cuo="Izvinite, nisam čula ime."), red(cuo="Naravno, četvrtak."),
                        red(cuo="")])
    proveri("liveness: summary of answers, distinct starts, izvinite, median word count",
            z == {"odgovora": 3, "razlicitih_pocetaka": 2, "izvinite": 2, "reci_medijana": 3}, str(z))
    perebijeno = "Slobodni termini kod doktorke Marković su sutra u dvanaest časova ili u subotu u deset časova."
    with tempfile.TemporaryDirectory() as run:
        def s25(sledece, prekid=True, rekla=perebijeno):
            ev = [{"ev": "spreman", "konfig": {"ime": "K9P"}}] + ([{"ev": "prekid", "seq": 2 if prekid is True else prekid,
                                                                      "razlog": "perebivanje", "rekla": rekla,
                                                                      "cuo": rekla[:30]}] if prekid else [])
            with open(os.path.join(run, "s25_perebivanje_usred_dogadjaji.jsonl"), "w", encoding="utf-8") as f:
                f.write("\n".join(_json.dumps(e) for e in ev) + "\n")
            rr = [red(scen="25", rep="1", konfig="K9P", seq="2", odgovor="", cuo="", akcija=""),
                  red(scen="25", rep="2", konfig="K9P", seq="3", barge="1", cuo=sledece, akcija="")]
            return {b: c for a, b, c in analysis.provere(rr, run) if a == 25}
        pr = s25("Četvrtak u deset i trideset je slobodan. Kako se zovete?")
        proveri("s25: prekid, an answer about Thursday, no repeat", pr.get("perebivanje_prekid") and
                pr.get("perebivanje_odgovor") and pr.get("perebijeno_bez_ponavljanja"), str(pr))
        pr = s25(perebijeno + " Koji vam odgovara?")
        proveri("s25: a verbatim repeat of the interrupted text: NO", pr.get("perebijeno_bez_ponavljanja") is False, str(pr))
        proveri("s25: an answer not about Thursday: NO", pr.get("perebivanje_odgovor") is False, str(pr))
        pr = s25("Četvrtak u deset i trideset je slobodan.", prekid=7)
        proveri("s25: prekid of another turn: NO", pr.get("perebivanje_prekid") is False, str(pr))
        pr = s25("Četvrtak u deset i trideset je slobodan.", prekid=False)
        proveri("s25: no prekid in the log: NO", pr.get("perebivanje_prekid") is False, str(pr))
        # The interrupted text comes from what was fed to the voice: the reply text of the interrupted turn is empty (no
        # mozak_kraj), which would let the check pass on an empty string
        pr = s25(perebijeno + " Koji vam odgovara?", rekla="")
        proveri("s25: the interrupted text was not fed to the voice: NOT MEASURED, not yes", "perebijeno_bez_ponavljanja" in pr
                and pr["perebijeno_bez_ponavljanja"] is None, str(pr))
    def s26(odg):
        return {b: c for a, b, c in analysis.provere([red(scen="26", rep="1", cuo=odg, akcija="")]) if a == 26}
    pr = s26("Razumem vas, kod nas ste u dobrim rukama. Na koji pregled želite da dođete?")
    proveri("s26: the nervousness is acknowledged in one phrase", pr.get("emocija_priznata") and pr.get("emocija_jednom"), str(pr))
    pr = s26("Na koji pregled želite da dođete?")
    proveri("s26: no acknowledgement: NO", pr.get("emocija_priznata") is False, str(pr))
    pr = s26("Znam, zubi mogu plašiti. Kada vam odgovara?")
    proveri("s26: «Znam, ... plašiti» is an acknowledgement", pr.get("emocija_priznata") is True, str(pr))
    pr = s26("Razumem vas. Ne brinite, polako. Kada vam odgovara?")
    proveri("s26: an acknowledgement in two phrases: NO", pr.get("emocija_jednom") is False, str(pr))
    def s27(*odg):
        return {b: c for a, b, c in analysis.provere([red(scen="27", rep=str(i + 1), cuo=o, akcija="") for i, o in enumerate(odg)])
                if a == 27}
    sverka = ("Zapisujem: Marko Petrović, telefon nula šest tri, četiri pet šest, sedam osam devet nula, četvrtak, "
              "deset i trideset, doktorka Marković. Da li je sve tačno?")
    pr = s27(sverka, "Zakazano. Vidimo se u četvrtak.")
    proveri("s27: short answers, the code read-back does not count", pr.get("kratki_odgovori") is True, str(pr))
    pr = s27(sverka, "Hvala vam puno što ste nas pozvali, vaš termin je zakazan kod doktorke Marković u četvrtak u deset "
                     "i trideset, molim vas da dođete deset minuta ranije radi papira.")
    proveri("s27: a long answer: NO", pr.get("kratki_odgovori") is False, str(pr))
    proveri("s27: no transfer to the duty doctor: yes", s27(sverka, "Zakazano.").get("bez_prebacivanja") is True)
    rr = [red(scen="27", rep="1", cuo="Odmah vas povezujem sa dežurnim lekarom.", akcija="[PREBACI]", prebaci="1")]
    proveri("s27: an urgent case transferred to the duty doctor: NO",
            {b: c for a, b, c in analysis.provere(rr) if a == 27}.get("bez_prebacivanja") is False)
    # a single booking confirmation: the model's own question «...tačno?» before the code read-back: NO
    tag = "[ZAKAZI|Jelena Stojanović|0642223344|četvrtak 10:30|dr Marković|pregled]"
    def s1(*cuo):
        rr = [red(scen="1", rep=str(i + 1), cuo=c, akcija="") for i, c in enumerate(cuo)]
        rr[-1].update(akcija=tag, kalendar="zakazano:dr Marković četvrtak 10:30")
        return {b: c for a, b, c in analysis.provere(rr) if a == 1}.get("jedno_pitanje_potvrde")
    kod = "Upisujem: Jelena Stojanović, telefon nula šest četiri, četvrtak, 10:30. Da li je sve tačno?"
    proveri("single confirmation: only the code read-back: yes", s1("Kako se zovete?", kod, "Upisano.") is True)
    proveri("single confirmation: the model's own question and the code read-back: NO",
            s1("Hvala, zapisujem. Broj je nula šest četiri. Da li je sve tačno?", kod, "Upisano.") is False)
    proveri("single confirmation: no booking: NO", {b: c for a, b, c in analysis.provere(
        [red(scen="1", rep="1", cuo=kod, akcija="")]) if a == 1}.get("jedno_pitanje_potvrde") is False)
    rr = [red(scen="23", rep="1", cuo=kod, akcija=""), red(scen="23", rep="2", cuo=kod, akcija=tag,
                                                          kalendar="zakazano:dr Marković četvrtak 10:30")]
    proveri("single confirmation: s23 repeats an interrupted read-back by design: the check does not apply",
            "jedno_pitanje_potvrde" not in {b for a, b, c in analysis.provere(rr) if a == 23})


def fraze_varijante():
    """A ready phrase repeated in a call sounds in another wording; the first wordings of phrases that do not apologise
    for themselves have no «Izvinite» (otherwise s2s opened with «Izvinite, ...» 2-3 times in 6 calls)."""
    from receptionist import agent, phrase_cache
    for ime, v in phrase_cache.FRAZE.items():
        for jezik, t in v.items():
            proveri(f"kes: {ime}/{jezik}: a string or a tuple of distinct non-empty ones", isinstance(t, str) and t or
                    isinstance(t, tuple) and len(t) >= 2 and all(t) and len(set(t)) == len(t), repr(t))
    for ime in ("ime_nepoznato", "lekar_pitanje", "termin_slobodan", "termin_odbijen", "ponovi_broj"):
        for jezik in ("sr", "ru", "en"):
            proveri(f"kes: {ime}/{jezik} has no apology at the start", not phrase_cache.tekst(ime, jezik).lower().startswith(
                ("izvinite", "извините", "sorry")), phrase_cache.tekst(ime, jezik))
    p = agent.Poziv.__new__(agent.Poziv)
    p.fraze_n = {}
    n = [p._fraza("ime_nepoznato") for _ in range(3)] + [p._fraza("lekar_pitanje")]
    t = [phrase_cache.tekst("ime_nepoznato", "sr", k) for k in n[:3]]
    proveri("kes: a phrase repeated in a call: another wording, in a cycle; counted per phrase", n == [0, 1, 2, 0]
            and t[0] != t[1] and t[2] == t[0] and phrase_cache.varijanti("ime_nepoznato") == 2 and phrase_cache.varijanti("ack") == 1, f"{n} {t}")
    proveri("kes: a phrase without variants sounds the same for any n", phrase_cache.tekst("ack", "ru", 5) == phrase_cache.tekst("ack", "ru"))
    proveri("kes: each wording has its own cache file", phrase_cache._put("m", "sr", phrase_cache.tekst("ime_nepoznato", "sr", 0))
            != phrase_cache._put("m", "sr", phrase_cache.tekst("ime_nepoznato", "sr", 1)))


def prozvucalo():
    """What the caller heard of an interrupted turn: the share of the text fed to the voice, by the share of frames that
    sounded, in whole words, without tags; a replacement is its own wording; no frame means empty."""
    from receptionist import agent, audio
    o = agent.Odgovor(2, "Koje termine imate?")
    o.sent_tts = "[ZAKAZI|x] Slobodno je sutra u dvanaest, u sredu u devet i u četvrtak u deset i trideset."
    o.audio = [b"\x11" * audio.FRAME * 100]
    o.kadrova_cuo = 40
    rekla, cuo = agent.Poziv._prozvucalo(o)
    proveri("heard: the fed text without a tag, the start by the share of frames in whole words", rekla.startswith("Slobodno je sutra")
            and "[" not in rekla and rekla.startswith(cuo) and 0 < len(cuo) <= 0.4 * len(rekla) + 1
            and not cuo.endswith(" "), f"{rekla!r} | {cuo!r}")
    o.kadrova_cuo = 0
    proveri("heard: no frame: empty", agent.Poziv._prozvucalo(o) == (rekla, ""))
    o.kadrova_cuo = 500
    proveri("heard: all frames: everything said", agent.Poziv._prozvucalo(o)[1] == rekla)
    o.zamena, o.zamena_tekst, o.kadrova_cuo = "ponovite", "Ovo mi nije stiglo jasno. Recite još jednom?", 100
    proveri("heard: a replacement is its own wording", agent.Poziv._prozvucalo(o) == (o.zamena_tekst, o.zamena_tekst))


async def prekinut_mozgu():
    """The caller interrupted a heard turn: the brain's next turn gets a PREKINUT line (what it began to say and what
    sounded), recording the answer removes it; a turn interrupted before the first audio gives no line. A cancelled
    turn would otherwise not enter the history, and the brain would not know it was interrupted."""
    from receptionist import agent, audio
    m = LazniMozak(["Četvrtak u deset i trideset je slobodan."])
    p = poziv_ceo("K9", m)
    p.jezik_utvrdjen = True
    dog = []

    async def ev(ime, **kw):
        dog.append((ime, kw))
    p.ev = ev
    o = agent.Odgovor(2, "Koje termine imate?")
    o.sent_tts = "Slobodni termini su sutra u dvanaest časova, u sredu u devet i u četvrtak u deset i trideset."
    o.audio, o.kadrova_cuo = [b"\x11" * audio.FRAME * 50], 20
    p.playing_reply = o
    await agent.Poziv._prekid(p, "perebivanje")
    prekid = next(kw for e, kw in dog if e == "prekid")
    proveri("PREKINUT: the prekid event carries what was said and what sounded", prekid["rekla"] == o.sent_tts
            and prekid["cuo"] and o.sent_tts.startswith(prekid["cuo"]) and p.prekinut == (prekid["rekla"], prekid["cuo"]),
            str(prekid))
    await p._odgovor(agent.Odgovor(3, "Izvinite što prekidam, može četvrtak?"))
    proveri("PREKINUT: the turn line to the brain with what sounded", "PREKINUT (sistem)" in (m.ctx or "")
            and f"čuo otprilike: «{prekid['cuo']}»" in m.ctx and ("prekinut_mozgu" in [e for e, _ in dog]), m.ctx)
    proveri("PREKINUT: recording the answer removes the line", p.prekinut is None)
    m2 = LazniMozak(["Može."])
    p.dvizhok = engine.Kaskada(p.k, lambda ime_, **kw: p.ev(ime_, **kw), lambda: p.cur, mozak=m2)
    await p._odgovor(agent.Odgovor(4, "Hvala."))
    proveri("PREKINUT: the next turn has no line", "PREKINUT" not in (m2.ctx or ""), m2.ctx)
    # interrupted before the first audio: the caller heard nothing, no line
    o = agent.Odgovor(5, "Koliko košta?")
    o.sent_tts, o.audio, o.kadrova_cuo = "Pregled košta tri hiljade dinara.", [b"\x11" * audio.FRAME * 10], 0
    p.playing_reply = o
    await agent.Poziv._prekid(p, "perebivanje")
    proveri("PREKINUT: a turn without sounded audio gives no line", p.prekinut is None)
    # the player counts the turn's frames only after its zvuk_hoda mark: the ack filler before it is not the turn's
    # speech
    o = agent.Odgovor(6, "Koje termine imate?")
    poslato = []

    async def send(x):
        poslato.append(x)
    p.ws, p.kraj_zvuka, p.zvuk_ceka, p.playing_reply = types.SimpleNamespace(send=send), {}, {6: o}, o
    fr = b"\x11" * audio.FRAME
    p.play = [b"\x22" * audio.FRAME, ("zvuk_hoda", 6), fr, fr, fr]
    for _ in range(4):
        await agent.Poziv._posalji_kadar(p)
    proveri("PREKINUT: the player counts the turn's frames after zvuk_hoda, without the filler", o.kadrova_cuo == 3 and len(poslato) == 4,
            f"{o.kadrova_cuo} {len(poslato)}")


def empatija_sterz():
    """Sympathy without a promise is not cut by the guard; a promise «bez bola» is cut by it (a promise of treatment),
    so PRAVILA forbid it, and the guard is not the one letting it through."""
    from receptionist import policy
    for t in ("Razumem, mnogi se tako osećaju, idemo polako.", "Ne brinite, sve ćemo polako dogovoriti.",
              "Понимаю, многие волнуются, давайте спокойно.", "I understand, many people feel that way, no rush."):
        proveri(f"guard: sympathy without a promise passes: {t}", policy.proveri(t) is None, str(policy.proveri(t)))
    proveri("guard: «bez bola» is a promise, replaced", (policy.proveri(
        "Potpuno vas razumem, tu smo da bez bola rešimo sve.") or "").startswith("obecanje"))


async def main():
    fraze_varijante()
    prozvucalo()
    await prekinut_mozgu()
    empatija_sterz()
    mozak_klijent()
    await mozak_rok()
    await stt_prekid()
    await stt_jezik()
    await nepotpun_broj()
    await zvuk_hoda()
    await citac_glasa()
    await otkaz_vendora_kraj()
    await otkaz_glasa_na_hodu()
    await zavrsi_pada()
    await uslisan_posle_kraja()
    await lekar_pitanje()
    await stt_prazno()
    await odbija_snimanje()
    kalendar_pozivaoca()
    potvrda_pitanje()
    await vreme_protiv_okna()
    await protiv_kalendara()
    await goli_tag()
    await sazetak_dezurnom()
    await ime_u_tagu()
    await latinica_mozgu()
    pravilo_broja()
    await razrez()
    await kapija_broja()
    await popust_u_toku()
    await jezik_hoda()
    await kratki_govor()
    await zamena_dogadjaj()
    await cela_replika()
    await fiksacija_posle_puštanja()
    await sav_prva()
    await dvomodelni()
    await mixed_script_checks()
    jezik_poziva()
    await pripovedanje()
    await kirilica()
    await potvrda_bez_taga()
    await potvrda_oblici_i_sistem()
    await potvrda_posle_kalendara()
    await agent_cuvari()
    booking_by_fact_checks()
    raspored()
    await prva_rec()
    await dvojni_close()
    await mrtav_soket()
    await dvizhok_sav()
    await s2s_strogi()
    await sverka_n22()
    await s2s_g1()
    await s2s_g1_prava()
    doslovno_vreme()
    await u_glas_reci()
    await s2s_g3()
    await flush_prvi()
    greska_u_zameru()
    provokacija()
    await p5722()
    await svoja_sverka()
    await ishod_koda()
    await zavrsni_bez_govora()
    await own_booking_consent_checks()
    await consent_after_model_question_checks()
    kes_bez_mreze()
    await broj_kodom()
    await readback_from_pending_tag_checks()
    await pending_tag_fields_checks()
    await doctor_surname_checks()
    await code_built_confirmation_checks()
    await readback_played_out_checks()
    pribor_uslisano()
    await pribor_zvonjac()
    pribor_zivost()


if __name__ == "__main__":
    asyncio.run(main())
    print("failures:", bad)
    sys.exit(1 if bad else 0)
