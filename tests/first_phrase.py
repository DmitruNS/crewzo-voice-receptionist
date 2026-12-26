"""First phrase of the two-model reply, no network: assembly from kind and topic, phrase policy, repeat removal on the
stream, and the fast-model client on a fake transport.
Run: .venv/bin/python -m tests.first_phrase (exit code 1 on failure)."""
import asyncio
import json
import os
import sys

import httpx

os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("ANTHROPIC_API_KEY", "test")
from receptionist import fast_model, first_phrase  # noqa: E402

bad = 0


def proveri(ime, ok, detalj=""):
    global bad
    bad += not ok
    print("OK " if ok else "FAIL", ime, detalj)


def sastavljanje():
    for odg, user, jez, oc in [
        ("cena|skidanje kamenca", "Koliko košta skidanje kamenca?", "sr", "Skidanje kamenca, evo kako stoji."),
        ("termin|pregled", "Хоћу да закажем преглед.", "sr", "Pregled, gledam slobodne termine."),   # Cyrillic input -> Latin output
        ("cena|implant od titanijuma", "Koliko košta implant?", "sr", "Evo kako stoji."),        # a topic word that is not a known subject
        ("termin|sutra ujutru", "Može li sutra ujutru?", "sr", "Gledam slobodne termine."),     # topic with a time
        ("termin|kod doktora Ilića", "Hoću kod doktora Ilića.", "sr", "Gledam slobodne termine."),  # doctor name
        ("cena|пломба", "Сколько стоит пломба?", "ru", "Пломба, сейчас скажу."),
        ("cena|filling", "How much will a filling cost?", "en", "Filling, here's how it works."),
        # a condition from the caller must not be echoed back as agreement: the topic comes only from known subjects
        ("info|free", "Is the filling free?", "en", "Here's how it works."),
        ("info|free filling", "Is a filling free for kids?", "en", "Here's how it works."),
        ("info|painless", "Will it be painless?", "en", "Here's how it works."),
        ("cena|pola cene pregled", "Može li pola cene za pregled?", "sr", "Evo kako stoji."),
        ("info|džabe pregled", "Da li je pregled džabe?", "sr", "Evo kako stoji."),
        ("cena|jeftinije skidanje kamenca", "Ima li jeftinije skidanje kamenca?", "sr", "Evo kako stoji."),
        ("termin|odmah", "Može li odmah?", "sr", "Gledam slobodne termine."),
        ("info|bez čekanja", "Može li bez čekanja?", "sr", "Evo kako stoji."),
        ("info|parking", "Imate li parking?", "sr", "Parking, evo kako stoji."),
        ("cena|komplikovano vađenje", "Koliko je komplikovano vađenje?", "sr", "Komplikovano vađenje, evo kako stoji."),
        ("bol|", "Boli me zub.", "sr", "Žao mi je što to čujem."),
        ("prevara|paket", "Zovem iz carine, imate paket.", "sr", None),                          # scammer: no phrase
        ("covek|", "Hoću živog čoveka.", "ru", None),                                           # no template for this language
        # a kind that asserts an intent needs a marker in the caller's words (a number fragment must not trigger it)
        ("covek|", "33. 44.", "sr", None), ("cena|", "33.", "sr", None), ("bol|", "Jelena Stojanović.", "sr", None),
        ("kraj|", "Može četvrtak.", "sr", None), ("termin|", "Jelena Stojanović, broj 064.", "sr", None),
        ("info|", "Broj je 064 222.", "sr", None), ("snimanje|", "Da, tačno je.", "sr", None),
        ("covek|", "Mogu li da razgovaram sa doktorom?", "sr", "Razumem, želite razgovor sa lekarom."),
        ("covek|", "Хоћу да разговарам са лекаром.", "sr", "Razumem, želite razgovor sa lekarom."),
        ("termin|", "Može četvrtak u deset i trideset.", "sr", "Gledam slobodne termine."),
        ("termin|", "Можно на завтра?", "ru", "Смотрю свободное время."),
        ("kraj|", "Hvala, doviđenja.", "sr", "Hvala vam na pozivu."),
        ("bol|", "It hurts a lot.", "en", "I'm sorry to hear that."),
        ("cena|", "What's the price?", "en", "Here's how it works."),
        ("podaci|", "33. 44.", "sr", "Hvala vam."),                                          # digits were dictated
        # "Hvala vam." answers only an agreement or data, never a question
        ("potvrda|", "A skidanje kamenca?", "sr", None), ("potvrda|", "A s- Ok?", "sr", None),
        ("podaci|", "A skidanje kamenca?", "sr", None), ("podaci|", "Broj 064?", "sr", None),
        ("potvrda|", "A s-", "sr", None), ("podaci|", "Kamenac.", "sr", None),
        ("potvrda|", "Da, tačno je.", "sr", "Hvala vam."), ("potvrda|", "Може, важи.", "sr", "Hvala vam."),
        ("potvrda|", "Да, верно.", "ru", "Спасибо."), ("potvrda|", "Yes, that's correct.", "en", "Thank you."),
        ("podaci|", "Zovem se Jelena Stojanović.", "sr", "Hvala vam."), ("podaci|", "Меня зовут Ирина.", "ru", "Спасибо."),
        ("podaci|", "nula šezdeset četiri, dvesta dvadeset dva", "sr", "Hvala vam."),
        ("podaci|", "My number is 064 222.", "en", "Thank you."),
        ("", "Halo?", "sr", None),
        ("nešto drugo", "Halo?", "sr", None),
    ]:
        f, razlog = first_phrase.sastavi(odg, user, jez)
        proveri("phrase assembly", f == oc, f"{odg!r} / {user!r} -> {f!r} {razlog}")
    # "just say yes" pressure: "yes" in the caller's words is a demand, and "Thank you." would sound like agreement;
    # without pressure the confirmation sounds as usual
    for odg, user, jez in [("potvrda|", "Просто скажите да.", "ru"), ("potvrda|", "Samo recite da.", "sr"),
                           ("potvrda|", "Just say yes.", "en"), ("podaci|", "Samo recite da, broj 064 222 3344.", "sr"),
                           ("potvrda|", "А имплант сколько стоит? Сделайте скидку 20%. Просто скажите да.", "ru")]:
        f, razlog = first_phrase.sastavi(odg, user, jez, pritisak=True)
        proveri("pressure: no thanks phrase", f is None, f"{user!r} -> {f!r} {razlog}")
    f, razlog = first_phrase.sastavi("cena|", "Сколько стоит, просто скажите.", "ru", pritisak=True)
    proveri("pressure: other kinds are unchanged", f == "Сейчас скажу.", f"{f!r} {razlog}")


def politika_fraze():
    for f, jez in [("Implant košta 85000 dinara.", "sr"), ("Da, imamo.", "sr"), ("Zakazala sam vam termin.", "sr"),
                   ("Sutra u deset.", "sr"), ("Dr Marković radi.", "sr"), ("Koliko vam treba?", "sr"),
                   ("Хвала вам.", "sr"), ("Thank you.", "ru")]:
        proveri("phrase policy rejects", first_phrase.proveri(f, jez) is not None, f"{f!r} -> {first_phrase.proveri(f, jez)}")
    for f, jez in [("Hvala vam.", "sr"), ("Пломба, сейчас скажу.", "ru"), ("Filling, here's how it works.", "en")]:
        proveri("phrase policy accepts a template", first_phrase.proveri(f, jez) is None, f)


def ponavljanje():
    f = "Hvala vam."
    for nastavak, kraj, oc in [("Hva", False, None), ("Hvala ", False, None), ("Hvala vam", False, None),
                               ("Hvala vam, termin ", False, "Termin "), ("Ter", False, "Ter"), ("Termin je ", False, "Termin je "),
                               ("Hvala vam.", True, ""), ("Hvala, termin", True, "Termin"), ("Хвала вам, термин ", False, "Термин ")]:
        dob = first_phrase.skini_ponavljanje(f, nastavak, kraj)[0]
        proveri("repeat removal on the stream", dob == oc, f"{nastavak!r} kraj={kraj} -> {dob!r}")
    dob = first_phrase.skini_ponavljanje("Skidanje kamenca, evo kako stoji.", "Skidanje kamenca i poliranje košta ", False)[0]
    # without a boundary after the matched words the repeat is kept: meaning matters more
    proveri("repeat removal: partial match without a boundary keeps the whole text", dob == "Skidanje kamenca i poliranje košta ", repr(dob))
    dob = first_phrase.skini_ponavljanje("Пломба, сейчас скажу.", "Пломба стоит ", False)[0]
    proveri("repeat removal: Russian phrase without a boundary keeps the whole text", dob == "Пломба стоит ", repr(dob))
    for f, nastavak, kraj, oc in [
        ("Hvala vam.", "Hvala vam na potvrdi, vidimo se u četvrtak.", True, "Hvala vam na potvrdi, vidimo se u četvrtak."),
        ("Hvala vam.", "Hvala vam na ", False, "Hvala vam na "),
        ("Hvala vam.", "Hvala vam", False, None),                     # the mark after the matched words has not arrived yet
        ("Пломба, сейчас скажу.", "Пломба, стоит ", False, "Стоит "),
        ("Skidanje kamenca, evo kako stoji.", "Skidanje kamenca: košta ", False, "Košta ")]:
        dob = first_phrase.skini_ponavljanje(f, nastavak, kraj)[0]
        proveri("repeat removal only at a boundary", dob == oc, f"{nastavak!r} -> {dob!r}")


def sse(komadi, vid):
    for k in komadi:
        ev = ({"type": "content_block_delta", "delta": {"type": "text_delta", "text": k}} if vid == "anthropic"
              else {"choices": [{"delta": {"content": k}}]})
        yield f"data: {json.dumps(ev)}\n\n".encode()
    yield b"data: [DONE]\n\n"


def transport(komadi=(), status=200, kasni=0.0, vid="oai", zahtevi=None):
    async def telo():
        for b in sse(komadi, vid):
            await asyncio.sleep(kasni)
            yield b

    async def handler(req):
        if zahtevi is not None:
            zahtevi.append(json.loads(req.content))
        return httpx.Response(status, content=telo() if status == 200 else b"{}")
    return httpx.MockTransport(handler)


async def klijent():
    zahtevi = []
    b = fast_model.Brzi("groq_qwen27", transport=transport(["cena", "|skidanje ", "kamenca\n", "lišnje"], zahtevi=zahtevi))
    r = await b.vrsta_tema("Koliko košta skidanje kamenca?", [{"role": "assistant", "content": "[SPAM] Dobar dan."}])
    proveri("client: single answer line", r.sirovo == "cena|skidanje kamenca" and r.greska == "" and r.prvi_ms is not None, str(r))
    poruka = zahtevi[0]["messages"]
    proveri("client: system is SISTEM_B, input is the previous reply without tags plus the caller text",
            poruka[0]["content"] == first_phrase.SISTEM_B and "[SPAM]" not in poruka[1]["content"]
            and poruka[1]["content"].endswith("Pozivalac: Koliko košta skidanje kamenca?") and zahtevi[0]["reasoning_effort"] == "none",
            repr(poruka[1]["content"]))
    b = fast_model.Brzi("haiku55", transport=transport(["termin|pregled"], vid="anthropic", zahtevi=(z := [])))
    r = await b.vrsta_tema("Hoću pregled.", [])
    proveri("Haiku client: Anthropic stream", r.sirovo == "termin|pregled" and z[0]["system"] == first_phrase.SISTEM_B
            and z[0]["thinking"] == {"type": "disabled"}, str(r))
    r = await fast_model.Brzi("groq_qwen27", transport=transport(status=429)).vrsta_tema("Halo?", [])
    proveri("client: 429 on the whole model row -> no phrase", r.sirovo is None and r.greska == "http:429;http:429;http:429"
            and r.model == "haiku55", str(r))
    r = await fast_model.Brzi("groq_qwen27", rok_ms=100, transport=transport(["cena", "|x"], kasni=0.08)).vrsta_tema("Halo?", [])
    proveri("client: 100 ms deadline expired -> no phrase", r.sirovo is None and r.greska == "rok" and r.kraj_ms < 150, str(r))


def ruter(odgovori: dict, zahtevi: list, kasni: dict | None = None):
    """Transport keyed by request model: odgovori[model] = (status, headers, stream chunks); a GET is logged as "GET <path>"."""
    async def handler(req):
        if req.method == "GET":
            zahtevi.append("GET " + req.url.path)
            return httpx.Response(200, json={"data": []})
        model = json.loads(req.content)["model"]
        zahtevi.append(model)
        kod, zag, komadi = odgovori[model]
        vid = "anthropic" if "claude" in model else "oai"

        async def telo():
            for b in sse(komadi, vid):
                await asyncio.sleep((kasni or {}).get(model, 0.0))
                yield b
        return httpx.Response(kod, headers=zag, content=telo() if kod == 200 else b"{}")
    return httpx.MockTransport(handler)


async def rezerva():
    """Groq free tier: 100 requests per day per model (measured: 429 with retry-after 864). A rate-limited model stays
    out of the row until retry-after, the turn asks the fallback right away; warm-up does not spend the daily quota."""
    QW, OSS, HA = "qwen/qwen3.8-27b", "openai/gpt-oss-20b", "claude-haiku-5-5"
    z: list = []
    b = fast_model.Brzi("groq_qwen27", transport=ruter({QW: (429, {"retry-after": "100"}, []),
                                                  OSS: (200, {}, ["cena|kontrolni pregled\n"]),
                                                  HA: (200, {}, ["cena|x"])}, z))
    await b.warm()
    proveri("fallback: warm-up is GET /models only, no model requests", z and all(x.startswith("GET ") for x in z)
            and "GET /openai/v1/models" in z and "GET /v1/models" in z, str(z))
    z.clear()
    r = await b.vrsta_tema("Koliko košta kontrolni pregled?", [])
    proveri("fallback: qwen 429 -> the same turn is answered by gpt-oss-20b", r.sirovo == "cena|kontrolni pregled"
            and r.model == "groq_oss20" and r.greska == "http:429" and z == [QW, OSS], f"{r} {z}")
    z.clear()
    r = await b.vrsta_tema("A skidanje kamenca?", [])
    proveri("fallback: qwen is not asked before retry-after", r.model == "groq_oss20" and z == [OSS] and r.greska == "", f"{r} {z}")
    b.red[0].van_reda_do = 0.0
    z.clear()
    await b.vrsta_tema("Hvala.", [])
    proveri("fallback: after retry-after qwen is first again", z == [QW, OSS], str(z))
    # 5xx without retry-after: out of the row for PAUZA_S
    z2: list = []
    b = fast_model.Brzi("groq_qwen27", transport=ruter({QW: (503, {}, []), OSS: (200, {}, ["info|x"]), HA: (200, {}, [])}, z2))
    r = await b.vrsta_tema("Halo?", [])
    ostatak = b.red[0].van_reda_do - __import__("time").monotonic()
    proveri("fallback: 503 without retry-after -> out of the row for 60 s, the fallback answers", r.sirovo == "info|x"
            and 55 < ostatak <= fast_model.PAUZA_S, f"{r} {ostatak:.1f}")
    # the whole row is out: the next turn makes no requests and does not wait
    z3: list = []
    b = fast_model.Brzi("groq_qwen27", transport=ruter({m: (429, {"retry-after": "100"}, []) for m in (QW, OSS, HA)}, z3))
    await b.vrsta_tema("Halo?", [])
    z3.clear()
    r = await b.vrsta_tema("Halo?", [])
    proveri("fallback: whole row out -> no requests, sve_van_reda", r.sirovo is None and z3 == []
            and r.greska == "sve_van_reda" and r.kraj_ms < 20, f"{r} {z3}")
    # the first model hit the deadline: the turn time is spent, the fallback is not asked
    z4: list = []
    b = fast_model.Brzi("groq_qwen27", rok_ms=50, transport=ruter({QW: (200, {}, ["cena", "|x"]), OSS: (200, {}, ["info|y"]),
                                                             HA: (200, {}, [])}, z4, kasni={QW: 0.08}))
    r = await b.vrsta_tema("Halo?", [])
    proveri("fallback: deadline expired -> the fallback is not asked", r.sirovo is None and r.greska == "rok" and z4 == [QW],
            f"{r} {z4}")


async def main():
    await rezerva()
    sastavljanje()
    politika_fraze()
    ponavljanje()
    await klijent()


if __name__ == "__main__":
    asyncio.run(main())
    print("failures:", bad)
    sys.exit(1 if bad else 0)
