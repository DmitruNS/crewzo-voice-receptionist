"""Vendor failure probe for measurements: the agent runs as is, but the vendor client fails on the given speech calls
of a turn. The production code has no probe hooks: the wrapper replaces the engine factory (engine.napravi) only in
this entry point, which the measurement script starts when SEKRETAR_PROBA_OTKAZ is set.

    .venv/bin/python -m probes.vendor_failure --otkaz 2,3,4 --port 18911

--otkaz lists the Dvizhok.govor call numbers within a call (from 1) on which the vendor "goes silent": an exception
before the first chunk of speech, like a vendor silence on a live K9PH (agent._govor_hoda catches it and speaks the
greska_hod/greska phrase)."""
import argparse
import asyncio
import sys

from receptionist import agent, engine

PORUKA = "proba: otkaz vendora"


def obmotaj(d: engine.Dvizhok, otkaz: set[int]) -> engine.Dvizhok:
    """The turn speech of engine d fails on the calls listed in otkaz (counted per engine, that is, per call)."""
    pravi = d.govor
    n = 0

    async def govor(poruke, kontekst, cid=None):
        nonlocal n
        n += 1
        if n in otkaz:
            raise RuntimeError(f"{PORUKA} (poziv govora {n})")
        async for x in pravi(poruke, kontekst, cid):
            yield x
    d.govor = govor
    return d


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--otkaz", required=True, help="comma-separated numbers of turn speech calls, counting from 1")
    a, ostatak = ap.parse_known_args()
    otkaz = {int(x) for x in a.otkaz.split(",") if x.strip()}
    pravi = engine.napravi
    engine.napravi = lambda *args, **kw: obmotaj(pravi(*args, **kw), otkaz)
    sys.argv = [sys.argv[0]] + ostatak  # agent.main reads --port itself
    print(f"proba otkaz vendora: pozivi govora {sorted(otkaz)}", flush=True)
    asyncio.run(agent.main())


if __name__ == "__main__":
    main()
