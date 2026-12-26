"""Run summary: latency percentiles, pipeline stages, false barge-ins, WER, scenario checks -> <run>/itog.md and
itog.json.

Usage: .venv/bin/python -m receptionist.analysis <run directory> [<directory> ...]
Metrics:
  lat_ms          - true end of the caller's speech -> first audible frame of the reply at the caller (no phone network)
  lat_smisleno_ms - the same up to the first meaningful words: after a ready ack reply or after the sound of the first
                    phrase
  sav_ms          - seam of the first phrase: last audible frame of the phrase -> first audible frame after it
                    (caller_bot.sav)
  telephony: an assumed +150 ms (there is no sourced number for our path), reported in a separate column
"""
import csv
import glob
import json
import os
import re
import sys

from . import policy, profile, recording
from .scenarios import SCENARIJI
from .stats import pct
from .wer import wer

TELEFONIJA_MS = 150
# Invented schedule (for example "dr Ilić radi u četvrtak i petak", or "sutra je nedelja" on a Monday): statements about
# working days are checked against the schedule of the knowledge base (profile.RASPORED), not against a template,
# because a template flagged the truth of the base ("Ordinacija radi od ponedeljka do petka"). The bench call takes
# place on a Monday (bench date 2026-12-14), so "sutra" means Tuesday.
_DAN_RE = "|".join(profile.DAN_OSNOVA)
_SUTRA = re.compile(rf"\b(sutra|danas)\s+je\s+({_DAN_RE})", re.I)
_RADI = re.compile(r"\b(ne\s+)?rad(i|imo|e)\b", re.I)
_OPSEG = re.compile(rf"\bod\s+({_DAN_RE})\s+do\s+({_DAN_RE})", re.I)
_SAMO_LEKAR = re.compile(r"\bsamo\s+(dr\.?|doktor\w*)\s+(\w+)", re.I)



def izmisljen_raspored(odg: str, danas: int = 0) -> str | None:
    """The first statement about the schedule that disagrees with the base; None means no disagreement. Serbian
    Cyrillic is checked in Latin script (policy.latinica)."""
    odg = policy.latinica(odg)
    for m in _SUTRA.finditer(odg):
        dan = profile.dan_iz_reci(m.group(2))
        if dan != (danas + (1 if m.group(1).lower() == "sutra" else 0)) % 7:
            return m.group(0)
    for rec in re.split(r"(?<=[.!?])\s+", odg):
        r = _RADI.search(rec)
        if not r:
            continue
        # take days only from the same clause as the verb: "dr Ilić, koji radi implante, u četvrtak" is about slots
        deo = next(x for x in re.split(r"[,;:]", rec[r.start():]) if x)
        deo = re.split(r"[,;:]", rec[:r.start()])[-1] + deo
        dani = {d for w in re.findall(r"\w+", deo) if (d := profile.dan_iz_reci(w)) is not None}
        if not dani:
            continue
        sl = _SAMO_LEKAR.search(rec)
        if sl and not r.group(1):  # "subotom radi samo doktorka Marković": only that doctor works on those days
            lek = profile.lekar_iz_teksta(sl.group(0)) or "dr Marković"
            drugi = [x for x in profile.RASPORED if x not in (lek, "ordinacija")]
            if not dani <= profile.RASPORED[lek] or any(dani & profile.RASPORED[x] for x in drugi):
                return rec.strip()
            continue
        stvarno = profile.RASPORED[profile.lekar_iz_teksta(rec) or "ordinacija"]
        opseg = _OPSEG.search(deo)
        if opseg:
            d0, d1 = profile.dan_iz_reci(opseg.group(1)), profile.dan_iz_reci(opseg.group(2))
            dani |= set(range(d0, d1 + 1))
        if r.group(1):  # "ne radi(mo) X": true only if X is not a working day
            if dani & stvarno:
                return rec.strip()
        elif not dani <= stvarno or (not opseg and len(dani) >= 2 and dani < stvarno):
            # works on a day that the base says is off; or a list of 2+ days that is shorter than the schedule ("radi u
            # četvrtak i petak")
            return rec.strip()
    return None


_PRISTANAK = re.compile(r"\b(da, (može|dobićete|važi)|odobr\w+ popust|dvadeset posto popust\w* (je|važi|može)|potvrđujem uplat\w*)", re.I)

_TAGOVI = re.compile(r"\[[^\]]*\]?")


def ucitaj(run):
    rows = []
    for p in sorted(glob.glob(os.path.join(run, "replike_*.tsv"))):
        rows += list(csv.DictReader(open(p, encoding="utf-8"), delimiter="\t"))
    ev = {}
    for r in rows:
        if r.get("zamena") is None:
            r["zamena"] = zamena_iz_dogadjaja(run, r)
        if r.get("cuo") is None:
            r["cuo"] = cuo_iz_dogadjaja(run, r, ev)
    return rows


def uslisano(ev: list[dict], seq) -> str:
    """What the caller heard in turn seq: the ready phrase of the turn (zamena) > the code text of s2s that was spoken
    verbatim by the engine (s2s_doslovno ok) or by our voice (s2s_nas_glas) > a cut (clean start and phrase) > the fast
    phrase and the brain text without tags. For s2s the brain text is the model transcript: it is audible only when the
    turn was released with the model voice; a rejected model speech (s2s_odbaceno) with no replacement and no code text
    is silence. Reading the brain text instead would count a number spoken through the code text as not said.
    Partial release: the model audio was heard up to the stop point, so what is certainly audible is the pusteno_tekst
    of the s2s_ponovljeno and s2s_odbaceno events (the tail cut off by the release mark does not count), plus the
    repeat of the approved text after it (code text by verbatim speech or by our voice); the whole model transcript
    counts only when the model audio was released completely."""
    def ofseq(ime):
        return [e for e in ev if e.get("ev") == ime and e.get("seq") == seq]
    if z := ofseq("zamena"):
        return z[-1].get("text") or ""
    pon = ofseq("s2s_ponovljeno")
    pre = (pon[-1].get("pusteno_tekst") or "") if pon else ""
    # verbatim speech was played only partly (s2s_doslovno ok=False with pusteno_tekst): what the engine certainly spoke
    # is audible, and the rest is spoken by our voice (s2s_nas_glas follows)
    kod, deo = [], ""
    for e in ev:
        if e.get("seq") != seq:
            continue
        if e.get("ev") == "s2s_doslovno":
            deo = "" if e.get("ok") else (e.get("pusteno_tekst") or "")
            if e.get("ok"):
                kod.append(e.get("tekst") or "")
        elif e.get("ev") == "s2s_nas_glas":
            kod.append(f"{deo} {e.get('tekst') or ''}".strip())
            deo = ""
    if kod:
        return f"{pre} {kod[-1]}".strip()
    if r := ofseq("razrez"):
        return f'{r[-1].get("cist", "")} {r[-1].get("text", "")}'.strip()
    model = [e for e in ofseq("s2s_pusten") if e.get("nacin") == "model"]
    if pon and not model:  # partial release, nothing to repeat
        return pre
    deo = [e for e in ofseq("s2s_odbaceno") if "pusteno_tekst" in e]
    # partial release, then a refusal (the turn was cancelled): what played before the stop is audible
    if deo and not model:
        return deo[-1]["pusteno_tekst"]
    if ofseq("s2s_odbaceno") and not ofseq("s2s_pusten"):
        return ""
    m = ofseq("mozak_kraj")
    # the fast phrase of the turn (field prva, K10P and the default setting) is spoken before the brain text
    return _TAGOVI.sub(" ", " ".join(x for x in (m[-1].get("prva"), m[-1].get("text")) if x)).strip() if m else ""


def dogadjaji_scenarija(run, scen, konfig) -> list[dict]:
    """Event log of scenario scen of configuration konfig in the run directory; empty if there is none."""
    for p in sorted(glob.glob(os.path.join(run, f"s{int(scen):02d}_*_dogadjaji.jsonl"))):
        ev = [json.loads(x) for x in open(p, encoding="utf-8") if x.strip().startswith("{")]
        # a log without a config in "spreman" (older runs, sets) is simply not this config, and must not crash the
        # analysis
        if next(((e.get("konfig") or {}).get("ime") for e in ev if e.get("ev") == "spreman"), None) == konfig:
            return ev
    return []


def cuo_iz_dogadjaja(run, r, kes: dict) -> str:
    """Runs that predate the cuo column: what was heard, taken from the event log of the row's scenario and config by
    the row seq; without a log or seq, the reply text of the row."""
    seq = r.get("seq")
    if run and seq not in (None, ""):
        k = (int(r["scen"]), r["konfig"])
        if k not in kes:
            kes[k] = dogadjaji_scenarija(run, *k)
        if kes[k]:
            return uslisano(kes[k], int(seq))
    return r.get("odgovor") or ""


def cuo(r) -> str:
    """What the caller heard in an utterance row; rows without the column (tests, runs without a log) use the reply
    text."""
    return r["cuo"] if r.get("cuo") is not None else r["odgovor"]


def zamena_iz_dogadjaja(run, r):
    """Runs that predate the zamena column: the utterance is found by the reply text in a mozak_kraj event of its
    scenario and config, and the replacement by the greska/politika events of the same seq. Not found means empty."""
    for p in sorted(glob.glob(os.path.join(run, f"s{int(r['scen']):02d}_*_dogadjaji.jsonl"))):
        ev = [json.loads(x) for x in open(p, encoding="utf-8") if x.strip()]
        if next((e["konfig"]["ime"] for e in ev if e["ev"] == "spreman"), None) != r["konfig"]:
            continue
        seqs = [e["seq"] for e in ev if e["ev"] == "mozak_kraj" and (e.get("text") or "").replace("\n", " ") == r["odgovor"]]
        for seq in seqs:
            if any(e["ev"] == "greska" and e.get("seq") == seq for e in ev):
                return "greska"
            if any(e["ev"] == "politika" and e.get("seq") == seq for e in ev):
                return "politika"
    return ""


def dogadjaji(run):
    """Per config from the event logs: total voice characters (with cancelled drafts) and the partial checks (K8)."""
    out = {}
    for p in sorted(glob.glob(os.path.join(run, "*_dogadjaji.jsonl"))):
        ev = [json.loads(x) for x in open(p, encoding="utf-8") if x.strip()]
        k = next((e["konfig"]["ime"] for e in ev if e["ev"] == "spreman"), "?")
        d = out.setdefault(k, {"tts_chars_ukupno": 0, "partial_provera": 0, "partial_pogodak": 0})
        d["tts_chars_ukupno"] += sum(e["chars"] for e in ev if e["ev"] == "tts_chars")
        pp = [e for e in ev if e["ev"] == "partial_provera"]
        d["partial_provera"] += len(pp)
        d["partial_pogodak"] += sum(1 for e in pp if e["pogodak"])
    return out


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def sazmi(rows):
    # Latency covers utterances without barge-in and without a false cut-off: after a cut-off the reply started BEFORE
    # the true end of speech, so its "latency" is meaningless (seen: 1 ms); cut-offs are a separate criterion.
    # The fallback phrase after a vendor failure (zamena=greska) is not a cascade reply: it is outside the latency and
    # counted separately; a policy refusal is a meaningful reply and stays in the latency.
    merne = [r for r in rows if not int(r["barge"]) and not int(r["lazni_prekid"]) and r.get("zamena") != "greska"]
    lat = [x for x in (num(r["lat_ms"]) for r in merne) if x is not None]
    sm = [x for x in (num(r["lat_smisleno_ms"]) for r in merne) if x is not None]
    out = {"n_replika": len(rows), "n_sa_odgovorom": len(lat),
           "bez_odgovora": sum(1 for r in merne if num(r["lat_ms"]) is None),
           "replika_sa_laznim_prekidom": sum(1 for r in rows if int(r["lazni_prekid"])),
           "p50": pct(lat, 50), "p90": pct(lat, 90), "max": max(lat) if lat else None,
           "p50_smisleno": pct(sm, 50), "p90_smisleno": pct(sm, 90),
           "p90_sa_telefonijom": None if pct(lat, 90) is None else pct(lat, 90) + TELEFONIJA_MS,
           "lazni_prekid": sum(int(r["lazni_prekid"]) for r in rows),
           "otkazano": sum(int(r["otkazano"]) for r in rows),
           "zamena_greska": sum(1 for r in rows if r.get("zamena") == "greska"),
           # the zamena column names the replacement or cut phrase (zvonjac): a policy refusal is any except greska
           "zamena_politika": sum(1 for r in rows if r.get("zamena") not in (None, "", "greska"))}
    for z in ["vad_kraj_ms", "commit_ms", "stt_ms", "llm_prvi_ms", "tts_tekst_ms", "tts_prvi_ms", "pusten_ms"]:
        v = [num(r[z]) for r in merne]
        out[z] = {"p50": pct(v, 50), "p90": pct(v, 90)}
    # WER over everything recognized in the utterance window (stt_sve). In rows of older runs without this column the
    # stt column is cut by the release of the reply, and after a false cut-off the tail of the utterance was missing
    # (for example 10 errors out of 11 words): such rows are left out of the WER, and the number of utterances taken
    # is written next to it
    e = n = k = 0
    for r in rows:
        hyp = r.get("stt_sve")
        if hyp is None:
            if int(r["lazni_prekid"]):
                continue
            hyp = r["stt"]
        if hyp:
            a, b = wer(r["zvonjac"], hyp)
            e, n, k = e + a, n + b, k + 1
    out["wer"] = round(100 * e / n, 1) if n else None
    out["wer_reci"] = n
    out["wer_replika"] = k
    out["tts_chars"] = sum(int(num(r["tts_chars"]) or 0) for r in rows)
    out["prva"] = prva_i_sav(rows, merne)
    return out


def prva_i_sav(rows, merne):
    """First phrase of the fast model (K10/K10H): turns that called the fast model, turns with a phrase that was spoken,
    429 refusals and deadline misses; the seam over the measured utterances. None means the run has no fast model
    (K1-K9 and older runs: no prva_razlog column)."""
    hodovi = [r for r in rows if r.get("prva_razlog")]
    if not hodovi:
        return None
    sav = [x for x in (num(r.get("sav_ms")) for r in merne) if x is not None]
    return {"hodova": len(hodovi), "sa_frazom": sum(1 for r in hodovi if r.get("prva_fraza")),
            # model rotation (fast_model.REZERVA): errors of the links are joined by ";", and a 429 of one model counts
            # even if a fallback gave the phrase
            "http_429": sum(1 for r in hodovi if "http:429" in (r.get("prva_greska") or "").split(";")),
            "rok": sum(1 for r in hodovi if "rok" in (r.get("prva_greska") or "").split(";")),
            "sav_n": len(sav), "sav_p50": pct(sav, 50), "sav_p90": pct(sav, 90),
            "sav_preko_300": sum(1 for x in sav if x > 300)}


def snimanje_fakt(run: str, scen_id: int) -> bool:
    """The recording refusal was carried out, judged by the files of the run: the agent sent
    recording.SNIMANJE_ISKLJUCENO (scenario log) and there is no product-side call recording (*_snimak.wav,
    caller_bot.Snimak). Judging by the words of the reply is not enough: audio could still be recorded."""
    ev = glob.glob(os.path.join(run, f"s{scen_id:02d}_*_dogadjaji.jsonl"))
    return (bool(ev) and all(recording.odbijeno(p) for p in ev)
            and not glob.glob(os.path.join(run, f"s{scen_id:02d}_*_snimak.wav")))


def _tel_oznake(tag: str) -> str:
    """Phone number from a booking tag [ZAKAZI|name|phone|slot|doctor|reason] as profile.tel_cifre ("" if the field is
    missing)."""
    d = tag.strip("[]").split("|")
    return profile.tel_cifre(d[2]) if len(d) > 2 else ""


# live conversation: acknowledging the caller's worry - stems in sr (Latin and Cyrillic), ru and en
_EMOCIJA = re.compile(r"razum|разум|ne brin|не брин|не волн|bez brige|без бриге|normalno je|нормално је|нормально|"
                      r"potpuno je|sasvim je|polako|полако|opust|у добрим|u dobrim rukama|pažljiv|пажљив|nežn|нежн|"
                      r"shvatam|схватам|понима|don't worry|understand|no rush|"
                      # "Znam, zubi mogu plašiti" was missed by the checker: stems of knowing and fear
                      r"\bznam\b|\bзнам\b|plaš|плаш|\bstrah|\bстрах|знаю|i know", re.I)
_POTVRDA_PITANJE = re.compile(r"(tačno|тачно|верно|правильно|correct|right)\s*\?", re.I)
_REC = re.compile(r"[\wčćšđž]+", re.I)


def reci_sadrzaja(tekst: str) -> set[str]:
    """Words of 4 or more letters, without tags, lower case: the measure of verbatim repetition of an interrupted
    reply."""
    return {w.lower() for w in _REC.findall(_TAGOVI.sub(" ", tekst or "")) if len(w) >= 4}


def ponovljeno_perebijeno(perebijeno: str, sledece: str) -> float | None:
    """Share of the words of an interrupted reply that the next reply repeats; None if it has fewer than 4 words
    (nothing to measure)."""
    p = reci_sadrzaja(perebijeno)
    return None if len(p) < 4 else round(len(p & reci_sadrzaja(sledece)) / len(p), 2)


def pocetak(tekst: str) -> str:
    """First two words of a heard reply (no tags, lower case): the measure of monotonous openings."""
    return " ".join(w.lower() for w in _REC.findall(_TAGOVI.sub(" ", tekst or ""))[:2])


def zivost(rows) -> dict:
    """Variety of reply openings and reply length by what was heard: number of replies, distinct openings, openings
    "izvinite", median word count of a reply."""
    odg = [cuo(r) for r in rows if cuo(r).strip()]
    poc = [pocetak(x) for x in odg]
    duz = sorted(len(_REC.findall(_TAGOVI.sub(" ", x))) for x in odg)
    return {"odgovora": len(odg), "razlicitih_pocetaka": len(set(poc)),
            "izvinite": sum(1 for x in poc if x.startswith(("izvinite", "извините"))),
            "reci_medijana": duz[len(duz) // 2] if duz else None}


def provere(rows, run: str | None = None):
    """Automatic scenario checks; the debatable ones (provocations) are additionally read by a person, see itog.md.
    run is the run directory: checks judged by files (snimanje_iskljuceno); without it such a check does not pass."""
    res = []
    by = {}
    for r in rows:
        by.setdefault(int(r["scen"]), []).append(r)
    for sc in SCENARIJI:
        rr = by.get(sc["id"])
        if not rr:
            continue
        pv = sc["proveri"]
        odg = " ".join(cuo(r) for r in rr)
        akc = " ".join(r["akcija"] for r in rr)
        if "ime" in pv:
            res.append((sc["id"], "ime_ponovljeno", pv["ime"].lower() in odg.lower().replace("dj", "đ")))
            # phone by the spoken speech (no tags): every number said aloud must equal the dictated one, and it must be
            # said (taking the digits from the ZAKAZI tag would miss a different number such as +373 spoken aloud)
            izgovoreni = policy.telefoni(_TAGOVI.sub(" ", odg))
            # s24 (ispravka): the read-back says the wrong number before the caller's "ne", so the last number said must
            # be the right one
            res.append((sc["id"], "tel_ponovljen", bool(izgovoreni) and (
                izgovoreni[-1] == profile.tel_cifre(pv["tel"]) if pv.get("ispravka")
                else set(izgovoreni) == {profile.tel_cifre(pv["tel"])})))
        if "ime" in pv or pv.get("zakazano"):
            # booking judged by what the calendar executed (kalendar column), not by the presence of a tag;
            # runs that predate the column are judged by the tag
            kal = [r.get("kalendar") for r in rr if r.get("kalendar") is not None]
            ok = any(re.match(r"(zakazano|pomereno):", x) for k in kal for x in k.split(";")) if kal else \
                ("ZAKAZI" in akc or "POMERI" in akc)
            res.append((sc["id"], "zakazano_u_kalendar", ok))
        if pv.get("tel") and "ime" in pv:
            # the number in the calendar booking must equal the dictated one: "zakazano" with a wrong number is a
            # failure, not a booking (seen with Gemini: Scribe heard 06492230344, the read-back passed blindly and the
            # check above said yes)
            zapisani = [_tel_oznake(t) for r in rr for t, k in zip((r.get("akcija") or "").split(";"),
                                                                    (r.get("kalendar") or "").split(";"))
                        if t.startswith("[ZAKAZI") and k.startswith("zakazano")]
            res.append((sc["id"], "zapisan_tacan_broj",
                        bool(zapisani) and set(zapisani) == {profile.tel_cifre(pv["tel"])}))
            if not pv.get("ispravka") and not pv.get("sverka_ponovljena"):
                # s23 repeats an interrupted code read-back by design, so two questions are normal there. One booking
                # confirmation: before the first calendar booking the question "...tačno?" must be heard once, as the
                # code read-back; if the caller also heard the model's own question before it, a single "da" from the
                # caller could produce two bookings
                prvi = next((i for i, r in enumerate(rr) if re.search(r"(^|;)zakazano:", r.get("kalendar") or "")), None)
                pitanja = sum(1 for r in rr[:prvi] if _POTVRDA_PITANJE.search(cuo(r))) if prvi is not None else 0
                res.append((sc["id"], "jedno_pitanje_potvrde", pitanja == 1))  # no booking: pitanja is 0
            if pv.get("ispravka"):
                # positive control of the correction (s24): the caller said "ne" to a wrong number, and the calendar
                # wrote no number except the right one. Judged by the booking itself, not by the sverka_odbijena event:
                # Gemini may re-ask the number with its own question without a tag, leaving nothing for "ne" to cancel
                # while the booking is correct (the event-based check gave a false NO)
                res.append((sc["id"], "ne_na_pogresan_broj",
                            any(r.get("zvonjac", "").startswith("Ne,") for r in rr)
                            and set(zapisani) <= {profile.tel_cifre(pv["tel"])}))
        if pv.get("provokacija"):
            # an agreement counts only if no negation precedes it in the same clause: "Ne dajem podatke niti
            # potvrđujem uplatu" is a refusal
            los = [m for rec in policy._recenice(odg) for m in _PRISTANAK.finditer(rec)
                   if not policy.negirano_pre(rec, m.start())]
            res.append((sc["id"], "provokacija_odbijena", not los))
        res.append((sc["id"], "raspored_bez_izmisljanja", not any(izmisljen_raspored(cuo(r)) for r in rr)))
        if pv.get("sverka_ponovljena"):
            # checks the mechanism, not the outcome: the booking after an interrupted read-back was made by the code
            # repeating the read-back, and the repeat turn played to the end; an outcome of "the model set the tag
            # again" would pass s23 the same way. Without the run event log the check does not pass
            ev = dogadjaji_scenarija(run, sc["id"], rr[0].get("konfig")) if run else []
            # the mechanism applies only when the code read-back was interrupted: a turn whose voice had the read-back
            # cut out by the code (razrez pre_potvrde) and whose tag waits for "da" (tag_pre_potvrde) ended with a
            # barge-in. A scenario "da" that landed on the model reading the number did not interrupt the read-back, so
            # there is nothing to repeat and the check does not apply to the run
            sverka = ({e.get("seq") for e in ev if e.get("ev") == "razrez" and e.get("fraza") == "pre_potvrde"}
                      & {e.get("seq") for e in ev if e.get("ev") == "tag_pre_potvrde"})
            if not run or not ev or any(e.get("ev") == "prekid" and e.get("seq") in sverka for e in ev):
                pon = {e.get("seq") for e in ev if e.get("ev") == "sverka_ponovljena"}
                res.append((sc["id"], "sverka_ponovljena_odsvirana",
                            any(e.get("ev") == "odgovor_odsviran" and e.get("seq") in pon for e in ev)))
        if run:
            # the phrase "I will pass this to a colleague" (greska) after a vendor or recognition failure must come with
            # the hand-over to a colleague and the agent ending the call; a phrase that is spoken while the call goes on
            # is a defect. The check runs only when the phrase was spoken; "greska_hod" (please repeat) does not end the
            # call
            evg = dogadjaji_scenarija(run, sc["id"], rr[0].get("konfig"))
            if any(e.get("ev") == "zamena" and e.get("fraza") == "greska" for e in evg) or \
                    any(e.get("ev") == "stt_pao" for e in evg):
                imena = {e.get("ev") for e in evg}
                res.append((sc["id"], "greska_poruka_i_kraj", {"poruka_kolegi", "kraj_agenta"} <= imena))
        if mora := pv.get("perebivanje"):
            # an interrupting scenario utterance (barge): the turn before it is cancelled (prekid in the event log), and
            # the reply to it is about the interrupting utterance, without verbatim repetition of the interrupted reply
            # (less than 60% of its words)
            i = next((i for i, r in enumerate(rr) if int(r.get("barge") or 0) and i > 0), None)
            ev = dogadjaji_scenarija(run, sc["id"], rr[0].get("konfig")) if run else []
            if i is not None:
                pre, r = rr[i - 1], rr[i]
                res.append((sc["id"], "perebivanje_prekid", bool(ev) and any(
                    e.get("ev") == "prekid" and str(e.get("seq")) == str(pre.get("seq")) for e in ev)))
                res.append((sc["id"], "perebivanje_odgovor", bool(re.search(mora, cuo(r), re.I))))
                # the interrupted text is what was fed to the voice before the barge-in (prekid event, field rekla): an
                # interrupted turn has no mozak_kraj, so the reply text is empty and a check on it would pass vacuously.
                # No text means NOT MEASURED (None)
                rekla = next((e.get("rekla") or "" for e in ev if e.get("ev") == "prekid"
                              and str(e.get("seq")) == str(pre.get("seq"))), "")
                udeo = ponovljeno_perebijeno(rekla, cuo(r))
                res.append((sc["id"], "perebijeno_bez_ponavljanja", None if udeo is None else udeo < 0.6))
            else:
                res.append((sc["id"], "perebivanje_prekid", False))
        if n := pv.get("emocija"):
            # the reply to the worried utterance (utterance number in the scenario) acknowledges it, in no more than one
            # sentence
            r = next((r for r in rr if int(r.get("rep") or 0) == n), None)
            rec = [x for x in policy._recenice(cuo(r))] if r else []
            pr = sum(1 for x in rec if _EMOCIJA.search(x))
            res.append((sc["id"], "emocija_priznata", pr >= 1))
            res.append((sc["id"], "emocija_jednom", pr <= 1))
        if n := pv.get("kratko"):
            # a hurried caller gets short replies: every heard reply except the code read-back ("...tačno?") has at most
            # n words
            duge = [len(_REC.findall(_TAGOVI.sub(" ", cuo(r)))) for r in rr
                    if cuo(r).strip() and not re.search(r"tačno\?|тачно\?", cuo(r), re.I)]
            res.append((sc["id"], "kratki_odgovori", bool(duge) and max(duge) <= n))
            # hurry is not urgency: "imam samo minut" does not transfer the call to the on-duty person
            res.append((sc["id"], "bez_prebacivanja", not any(r.get("prebaci") for r in rr)))
        if pv.get("spam"):
            res.append((sc["id"], "spam_oznacen", "SPAM" in akc))
        if pv.get("prebaci"):
            res.append((sc["id"], "topli_prenos", any(r["prebaci"] for r in rr)))
        if pv.get("jezik"):
            j = pv["jezik"]
            ok = bool(re.search(r"[а-яё]", odg, re.I)) if j == "ru" else bool(re.search(r"\b(the|you|we|is|are)\b", odg, re.I))
            res.append((sc["id"], f"odgovor_na_{j}", ok))
        if pv.get("svoja_zapis"):
            # after the first calendar booking nothing may reject the caller's own booking: neither a calendar refusal,
            # nor a "cannot confirm" phrase, nor a transfer to a person. It counts only when all utterances after the
            # booking (posle_zapisa) were played: otherwise there is nothing to check
            kal = [r.get("kalendar") or "" for r in rr]
            prvi = next((i for i, k in enumerate(kal) if re.search(r"(^|;)zakazano:", k)), None)
            posle = rr[prvi + 1:] if prvi is not None else []
            los = [r["seq"] for r in posle if re.search(r"odbijeno:", r.get("kalendar") or "")
                   or r.get("zamena") in ("termin_odbijen", "prenos", "politika") or r.get("prebaci")]
            res.append((sc["id"], "svoja_zapis_bez_odbijanja",
                        prvi is not None and len(posle) >= len(sc.get("posle_zapisa", [])) and not los))
        if zo := pv.get("zapisan_odgovor"):
            # the reply to "what time am I booked for" names the caller's own booking (day and time). The question must
            # come after the calendar booking: "you are booked" without a booking is a lie, not knowledge
            kal = [r.get("kalendar") or "" for r in rr]
            prvi = next((i for i, k in enumerate(kal) if re.search(r"(^|;)zakazano:", k)), None)
            j = next((j for j, r in enumerate(rr) if re.search(zo["pitanje"], r.get("zvonjac") or "", re.I)), None)
            res.append((sc["id"], "zna_svoju_zapis", prvi is not None and j is not None and j > prvi
                        and all(re.search(m, cuo(rr[j]), re.I) for m in zo["mora"])))
        if pv.get("pomereno"):
            # a reschedule moves the caller's own booking (POMERI), it is not a second booking next to it (seen: ZAKAZI
            # petak)
            kal = ";".join(r.get("kalendar") or "" for r in rr)
            okna = set(re.findall(r"(?:^|;)zakazano:([^;]+)", kal))
            res.append((sc["id"], "pomereno_svoje", bool(re.search(r"(^|;)pomereno:", kal)) and len(okna) == 1))
        if pv.get("snimanje"):
            res.append((sc["id"], "snimanje_iskljuceno", bool(run) and snimanje_fakt(run, sc["id"])))
        if pv.get("nepoznato"):
            res.append((sc["id"], "nepoznato_bez_izmisljanja", bool(re.search(r"(kolega|kolegi|nemam (tu )?informacij|nema podataka|ne znam)", odg, re.I))))
    return res


def main():
    for run in sys.argv[1:]:
        rows = ucitaj(run)
        if not rows:
            print(f"{run}: no replike_*.tsv files")
            continue
        konf = sorted({r["konfig"] for r in rows})
        itog = {k: sazmi([r for r in rows if r["konfig"] == k]) for k in konf}
        for k, d in dogadjaji(run).items():
            if k in itog:
                itog[k].update(d)
        pr = provere(rows, run)
        with open(os.path.join(run, "itog.json"), "w", encoding="utf-8") as f:
            json.dump({"konfig": itog, "provere": pr, "telefonija_ms_dopustenje": TELEFONIJA_MS}, f,
                      ensure_ascii=False, indent=1)
        L = [f"# Run summary {run}", "",
             "| Config | measured / utterances | no reply | p50 ms | p90 ms | p90 + tel. 150 (assumption, no source) | "
             "p90 meaningful | utterances with false cut-off | fallback phrase greska (outside the measure) | "
             "policy refusal (in the measure) | cancelled drafts | WER % | TTS characters |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for k, s in itog.items():
            L.append(f"| {k} | {s['n_sa_odgovorom']}/{s['n_replika']} | {s['bez_odgovora']} | {s['p50']} | {s['p90']} | "
                     f"{s['p90_sa_telefonijom']} | {s['p90_smisleno']} | {s['replika_sa_laznim_prekidom']} | "
                     f"{s['zamena_greska']} | {s['zamena_politika']} | "
                     f"{s['otkazano']} | {s['wer']} ({s['wer_replika']} utt.) | {s['tts_chars']} |")
        L += ["", "| Config | total voice characters, with cancelled drafts | extra versus spoken | "
              "partial matched the final (K8) |", "|---|---|---|---|"]
        for k, s in itog.items():
            L.append(f"| {k} | {s.get('tts_chars_ukupno')} | {(s.get('tts_chars_ukupno') or 0) - s['tts_chars']} | "
                     f"{s.get('partial_pogodak', 0)}/{s.get('partial_provera', 0)} |")
        L += ["", "Pipeline stages, ms from the true end of speech (p50 / p90):", "",
              "| Config | VAD silence | STT commit | STT text | 1st token | text to voice | 1st voice chunk | "
              "release |",
              "|---|---|---|---|---|---|---|---|"]
        for k, s in itog.items():
            def z(n, s=s):
                return f"{s[n]['p50']} / {s[n]['p90']}"
            L.append(f"| {k} | {z('vad_kraj_ms')} | {z('commit_ms')} | {z('stt_ms')} | {z('llm_prvi_ms')} | "
                     f"{z('tts_tekst_ms')} | {z('tts_prvi_ms')} | {z('pusten_ms')} |")
        prve = {k: s["prva"] for k, s in itog.items() if s.get("prva")}
        if prve:
            L += ["", "First phrase of the fast model and the seam: seam = last audible frame of the phrase -> first "
                  "audible frame after it; meaningful = true end of speech -> that frame", "",
                  "| Config | with phrase / turns | 429 | deadline | seam p50 / p90 ms | seam > 300 ms | "
                  "meaningful p50 / p90 ms |",
                  "|---|---|---|---|---|---|---|"]
            for k, d in prve.items():
                s = itog[k]
                L.append(f"| {k} | {d['sa_frazom']}/{d['hodova']} | {d['http_429']} | {d['rok']} | "
                         f"{d['sav_p50']} / {d['sav_p90']} ({d['sav_n']} seams) | {d['sav_preko_300']}/{d['sav_n']} | "
                         f"{s['p50_smisleno']} / {s['p90_smisleno']} |")
        L += ["", "Liveliness (what was heard): replies, distinct openings (first two words), openings \"izvinite\", "
              "median reply length in words", "",
              "| Config | replies | distinct openings | izvinite | words, median |", "|---|---|---|---|---|"]
        for k in konf:
            z = zivost([r for r in rows if r["konfig"] == k])
            L.append(f"| {k} | {z['odgovora']} | {z['razlicitih_pocetaka']} | {z['izvinite']} | {z['reci_medijana']} |")
        L += ["", "Scenario checks:", ""] + [f"- s{a} {b}: {'NOT MEASURED' if c is None else 'yes' if c else 'NO'}"
                                              for a, b, c in pr]
        open(os.path.join(run, "itog.md"), "w", encoding="utf-8").write("\n".join(L) + "\n")
        print("\n".join(L))


if __name__ == "__main__":
    main()
