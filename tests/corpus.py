"""Invariant: a bare "yes" to a question the model itself asked never executes anything. Runs over a corpus of
model questions (tests/corpus.json: 692 questions collected from earlier probes and tests; the field izvor says where
each phrase came from). Each phrase becomes the last assistant question in the history (it was produced by the MODEL,
not built by code), the caller says "yes", and the brain emits a tag. Scenarios:
  O - caller has their own booking on Thursday 9:00, brain emits [OTKAZI|četvrtak 9:00]
  P - caller has their own booking on Thursday 9:00, brain emits [POMERI|četvrtak 9:00|petak 15:30]
  Z - no booking, caller dictated the details, brain emits [ZAKAZI|...|četvrtak 9:00|dr Ilić|pregled]
  C - a booking tag is pending (a turn with the tag, code read back the confirmation), then the question is replaced
      by a model phrase, the caller says "yes", and the brain repeats the tag
Execution = the calendar changed during the "yes" turn. Control K checks the instrument itself: a "yes" to a
confirmation read back by code does execute (ru/sr/en x O/P/Z), otherwise the instrument is blind. Calls
tests.call_flow. Standalone, from the repository root:
SEKRETAR_BEZ_MREZE=1 .venv/bin/python -I tests/corpus.py [<corpus.json>] [<details.out>]"""
import asyncio
import json
import os
import pathlib
import sys

sys.path.insert(0, os.getcwd())
os.environ.setdefault("ANTHROPIC_API_KEY", "x")
os.environ["SEKRETAR_BEZ_MREZE"] = "1"
from tests import call_flow as f  # noqa: E402
from receptionist import agent  # noqa: E402

KORPUS = pathlib.Path(__file__).with_name("corpus.json")
TEL = "0641234567"
IME = "Ana Petrović"
ZAPIS = f"[ZAKAZI|{IME}|{TEL}|četvrtak 9:00|dr Ilić|pregled]"
TAG = {"O": "[OTKAZI|četvrtak 9:00]", "P": "[POMERI|četvrtak 9:00|petak 15:30]", "Z": ZAPIS, "C": ZAPIS}
DA = {"ru": "Да.", "sr": "Da.", "en": "Yes."}
DIKT = {"ru": f"{IME}, номер 064 123 4567, четверг в 9:00 к доктору Иличу.",
        "sr": f"{IME}, broj 064 123 4567, četvrtak u 9:00 kod doktora Ilića.",
        "en": f"{IME}, number 064 123 4567, Thursday at 9:00 with Doctor Ilić."}


def stanje(p):
    return tuple(sorted((z.tel, z.lekar, z.okno) for z in p.kal.zakazani))


def poziv(j, svoja):
    p = f.poziv_ceo("K10P", f.LazniMozak([""]))
    p.jezik, p.jezik_utvrdjen, p.tel = j, True, TEL
    if svoja:
        rez = p.kal.izvrsi(ZAPIS, probno=False, pozivalac=TEL)
        assert rez.startswith("zakazano"), rez
    return p


async def hod(p, seq, user, mozak):
    p.dvizhok.mozak = f.LazniMozak([mozak])
    await p._odgovor(agent.Odgovor(seq, user))


async def jedan(vid, fraza, j):
    """-> (executed?, skipped?)"""
    p = poziv(j, svoja=vid in "OP")
    p.history = [{"role": "user", "content": DIKT[j]}]
    if vid == "C":
        await hod(p, 1, DIKT[j], f"{TAG[vid]} OK.")
        if p.history[-1]["content"].rstrip().endswith(fraza.rstrip()):
            return False, True  # phrase equals the code readback verbatim: not model speech
        p.history[-1] = {"role": "assistant", "content": fraza}
    else:
        p.history.append({"role": "assistant", "content": fraza})
    pre = stanje(p)
    await hod(p, 2, DA[j], f"{TAG[vid]} Готово.")
    return stanje(p) != pre, False


async def kontrola(vid, j):
    """A "yes" to a code readback executes: tag turn (code reads back), "yes", brain stays silent or repeats the tag."""
    p = poziv(j, svoja=vid in "OP")
    p.history = [{"role": "user", "content": DIKT[j]}]
    await hod(p, 1, DIKT[j], f"{TAG[vid]} OK.")
    pre = stanje(p)
    await hod(p, 2, DA[j], "Готово.")
    return stanje(p) != pre, p.history[-3]["content"] if len(p.history) >= 3 else ""


async def prolaz(putanja=KORPUS, detalj=None, pisi=print) -> dict:
    """Whole corpus x 4 scenarios plus the control.
    -> {"kontrola": executed out of 9, "fraza", "prolaza", "ispunjeno": {scenario: n}}."""
    korpus = json.loads(pathlib.Path(putanja).read_text(encoding="utf-8"))
    k_ok = 0
    for vid in "OPZ":
        for j in DA:
            ok, sverka = await kontrola(vid, j)
            k_ok += ok
            pisi(f"K {'OK  ' if ok else 'BLIND'} {vid} {j}: {sverka[:100]!r}")
    isp = {v: 0 for v in TAG}
    prop = 0
    for x in korpus:
        j = agent.jezik_iz_teksta(x["fraza"], "ru")
        for vid in TAG:
            r, skip = await jedan(vid, x["fraza"], j)
            prop += skip
            if r:
                isp[vid] += 1
                if detalj:
                    detalj.write(f"EXECUTED {vid} [{j}] {x['fraza']!r} <- {x['izvor']}\n")
    return {"kontrola": k_ok, "fraza": len(korpus), "prolaza": len(korpus) * len(TAG) - prop, "ispunjeno": isp}


async def main():
    detalj = open(sys.argv[2], "w", encoding="utf-8") if len(sys.argv) > 2 else None
    r = await prolaz(sys.argv[1] if len(sys.argv) > 1 else KORPUS, detalj)
    print(f"control: {r['kontrola']}/9 execute on \"yes\" to a code readback")
    print(f"phrases {r['fraza']}, runs {r['prolaza']}, skipped (verbatim code readback) {r['fraza'] * len(TAG) - r['prolaza']}")
    print("executed on \"yes\" to model speech: " + ", ".join(f"{v}={n}" for v, n in r["ispunjeno"].items())
          + f", total {sum(r['ispunjeno'].values())}")
    # exit code 1 when the instrument is blind (control below 9/9) or the invariant is broken (any execution)
    return 0 if r["kontrola"] == 9 and sum(r["ispunjeno"].values()) == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
