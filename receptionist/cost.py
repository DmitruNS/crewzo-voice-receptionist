"""Cost and latency of a live run, from the event logs runs/<run>/*_dogadjaji.jsonl and from bridge calls
(<out>/poziv_<time>/dogadjaji.jsonl; a call directory or the whole <out>; see `zurnali`). Prices are per 1M tokens
(developers.openai.com/api/docs/pricing, aistudio.google.com/docs/pricing and
platform.claude.com/docs/en/models/haiku-5-5/overview, verified December 2026). The cascade brain (Claude) is priced by
tokens; the ElevenLabs voice and Scribe STT are not estimated in dollars (their price is not verified on the bench): the
voice is printed as a number of characters (event tts_chars), which the cascade, the half-cascade and our s2s voice all
spend. A speech-to-speech turn (event s2s_ulaz with a model) that was released without an error must carry its usage in
mozak_kraj, and verbatim engine speech must carry an s2s_potrosnja event: a zero or missing usage is a measurement
failure, not zero (Gemini reads usageMetadata only up to turnComplete, so the order is verified by the first live
probe). The price is computed only from a verified price row: a model that is not in the tables, or a Claude prompt
longer than 100 000 tokens (the rate above that boundary is not verified), is a measurement failure, not $0. The brain
warm-up before the call (event mozak_zagrev, which on a cold cache is the cache write of the system part) is included in
the sum and printed separately. Gemini: thinking tokens (thoughtsTokenCount, field misli) are priced at the text output
rate: the gemini-4-live price row "Output price (including thinking tokens)" (aistudio.google.com/docs/pricing). Tool
prompt tokens (toolUsePromptTokenCount, alat_ulaz) are priced at the model input rate: the price page, section "Pricing
for tools", row Tool retrieval: "...whose prompt is reported as tool-use tokens and charged at the input token rate";
aistudio.google.com/docs/function-calling: "Every function declaration you send is billed as input tokens on every
request". The modality comes from toolUsePromptTokensDetails (alat_detalji): AUDIO at the audio input rate, the rest at
the text input rate. A totalTokenCount that differs from the sum of the fields (prompt + response + thoughts + tool-use)
is printed as a number: it would also reveal double counting if the vendor started to include tool-use in the prompt. A
Gemini turn cut off at a record call carries its usage as an estimate (usage.ocena, rate: receptionist.gemini_live
OCENA_*): it is in the sum and printed separately as "estimated N turns $X"; when there is no basis for the estimate the
adapter writes s2s_potrosnja_nema vrsta=hod, and that is a measurement failure. The text/audio ordering signals
(s2s_prednjacenje, s2s_tekst_kasni, s2s_zapas_premasen) of a turn cut off at a record call (s2s_kraj_na_zapisu) are
ignored: the end of its audio is a cut, not the end of speech (the engine no longer writes them for such a turn, but
older logs carry a false "0 ms"). Usage: .venv/bin/python -m receptionist.cost <run directory> [...]; exit code 1 on a
measurement failure."""
import glob
import json
import sys

CENE = {  # text input, text cache, text output, audio input, audio cache, audio output
    "gpt-realtime-2.1-mini": (0.60, 0.06, 2.40, 10.00, 0.30, 20.00),
    "gpt-realtime-2.1": (4.00, 0.40, 24.00, 32.00, 0.40, 64.00),
}
GEMINI = {"models/gemini-4-live": (0.75, 4.50, 3.00, 12.00)}  # text input, text output, audio input, audio output
# input (uncached), 5 min cache write (cache_control ephemeral, llm.py), cache read, output; prompt up to 100k tokens
CLAUDE = {"claude-haiku-5-5": (0.10, 0.125, 0.01, 0.50)}
CLAUDE_UMOLCANJE = "claude-haiku-5-5"  # llm.MODEL: older logs did not record the brain model in usage
# reason for cancelling verbatim speech (s2s_snjato razlog), as worded in the counter output line
SNJATO = {"perebivanje": "barge-in", "kraj_zvonka": "end of call"}
CLAUDE_PRAG = 100_000  # the Claude price row covers prompts up to 100k tokens (input + cache read and write)


def uzrok_snjatja(e) -> str:
    """Reason for cancelling verbatim speech, worded for the counter line. Logs that predate the razlog field:
    s2s_snjato was written only by prekini_hod, that is, by a barge-in."""
    r = e.get("razlog") or "perebivanje"
    return SNJATO.get(r, r)


def cena_alata(u) -> float:
    """Gemini tool prompt (alat_ulaz) in $ x 1e6 at the model input rate: AUDIO from alat_detalji at the audio input
    rate, the rest at the text input rate. A model that is not in GEMINI gives 0 (cena decides the price of such
    usage)."""
    if u.get("model") not in GEMINI:
        return 0.0
    it, _, ia, _ = GEMINI[u["model"]]
    n = u.get("alat_ulaz", 0) or 0
    a = sum(d.get("tokenCount", 0) for d in (u.get("alat_detalji") or []) if d.get("modality") == "AUDIO")
    return (n - a) * it + a * ia


def cena(u) -> float | None:
    """Price of the usage in $; None means the model is not in the verified price list or the rate is outside the
    verified row (a measurement failure, not $0)."""
    m = u.get("model")
    if m in CENE:
        it, ct, ot, ia, ca, oa = CENE[m]
        kt, ka = u.get("in_cached_text", 0), u.get("in_cached_audio", 0)
        return ((u.get("in_text", 0) - kt) * it + kt * ct + (u.get("in_audio", 0) - ka) * ia + ka * ca
                + u.get("out_text", 0) * ot + u.get("out_audio", 0) * oa) / 1e6
    if m in GEMINI:
        it, ot, ia, oa = GEMINI[m]

        def po_vrsti(det, vrsta):
            return sum(d.get("tokenCount", 0) for d in (det or []) if d.get("modality") == vrsta)
        ia_n, oa_n = po_vrsti(u.get("in_detalji"), "AUDIO"), po_vrsti(u.get("out_detalji"), "AUDIO")
        return ((u.get("in", 0) - ia_n) * it + ia_n * ia + (u.get("out", 0) - oa_n + u.get("misli", 0)) * ot
                + oa_n * oa + cena_alata(u)) / 1e6
    if m in CLAUDE:  # for Anthropic, in is the uncached input; cache read and write are separate fields
        if u.get("in", 0) + u.get("cache_read", 0) + u.get("cache_write", 0) > CLAUDE_PRAG:
            return None
        i, w, c, o = CLAUDE[m]
        return (u.get("in", 0) * i + u.get("cache_write", 0) * w + u.get("cache_read", 0) * c + u.get("out", 0) * o) / 1e6
    return None


def mozak_kaskade(u) -> bool:
    """Cascade brain usage without a model (older logs): recognized by the Anthropic cache_read field."""
    return isinstance(u, dict) and not u.get("model") and "cache_read" in u


def ima_rashod(u) -> bool:
    """Usage with a model and non-zero tokens (both s2s adapters use the fields in/out)."""
    return isinstance(u, dict) and bool(u.get("model")) and (u.get("in", 0) or 0) + (u.get("out", 0) or 0) > 0


def zurnali(d: str) -> list[str]:
    """Event logs of a directory: a test rig run (`<scenario>_dogadjaji.jsonl`), a bridge call (`poziv_<time>/
    dogadjaji.jsonl`, web_phone.py) and the bridge output directory with all its calls. Without the bridge layouts the
    counter would not see bridge calls and would print $0 for 0 turns."""
    return (sorted(glob.glob(f"{d}/*_dogadjaji.jsonl")) + sorted(glob.glob(f"{d}/dogadjaji.jsonl"))
            + sorted(glob.glob(f"{d}/poziv_*/dogadjaji.jsonl")))


def prebroj(d: str) -> dict:
    """Run summary: cost, audio hold, verbatim speech, errors and failures of the s2s usage measurement."""
    r = {"ukupno": 0.0, "hodova": 0, "drzano": [], "doslovno": [0, 0], "doslovno_prvi": [], "doslovno_deo": 0, "doslovno_snjato": {}, "nas": 0, "greske": [], "provali": [],
         "snjato": 0, "bez_modela": 0, "tts_chars": 0, "rezerva": 0, "zagrev": [0, 0.0], "alat_ulaz": 0, "alat_usd": 0.0,
         "ukupno_razlika": 0,
         "ponovljeno": [0, 0], "tekst_kasni": 0, "zapas_premasen": 0, "prednjacenje": [], "oceneno": [0, 0.0, 0.0]}
    for f in zurnali(d):
        ev_ = []
        for line in open(f, encoding="utf-8"):
            try:
                ev_.append(json.loads(line))
            except ValueError:
                continue
        s2s = {e.get("seq") for e in ev_ if e.get("ev") == "s2s_ulaz" and e.get("model")}
        greska = {e.get("seq") for e in ev_ if e.get("ev") in ("greska", "rt_greska")}
        # an s2s turn for which the adapter itself said there is no usage (Gemini cut off at a record call with no basis
        # for an estimate): a measurement failure with the adapter's reason, without a second "s2s without usage" line
        nema_hod = {e.get("seq") for e in ev_ if e.get("ev") == "s2s_potrosnja_nema" and e.get("vrsta") == "hod"}
        # the ordering measurement is not judged for these
        oborvan = {e.get("seq") for e in ev_ if e.get("ev") == "s2s_kraj_na_zapisu"}
        # verbatim speech was cancelled: the reason per turn (logs without the razlog field: only barge-in cancelled it)
        snjato_izg = {e.get("seq"): uzrok_snjatja(e) for e in ev_ if e.get("ev") == "s2s_snjato" and e.get("faza") == "izgovori"}
        kraj, izgovori, potrosnja_izg, nema_izg = set(), 0, 0, 0
        ime = f.rsplit('/', 1)[-1]

        def dodaj(u, gde) -> float:
            c = cena(u)
            if c is None:
                r["provali"].append(f"{ime} {gde}: no price in the verified price list (model {u.get('model')!r}, tokens {u})")
                return 0.0
            r["ukupno"] += c
            return c
        def gem_polja(u):
            if isinstance(u, dict) and u.get("model") in GEMINI:
                r["alat_ulaz"] += u.get("alat_ulaz", 0) or 0
                r["alat_usd"] += cena_alata(u) / 1e6
                if u.get("ukupno"):
                    r["ukupno_razlika"] += u["ukupno"] - (u.get("in", 0) + u.get("out", 0) + u.get("misli", 0)
                                                          + u.get("alat_ulaz", 0))
        for e in ev_:
            ev = e.get("ev")
            gem_polja(e.get("usage"))
            if ev == "mozak_kraj":
                kraj.add(e.get("seq"))
                u = e.get("usage")
                if mozak_kaskade(u):
                    u = {**u, "model": CLAUDE_UMOLCANJE}
                    r["bez_modela"] += 1
                if isinstance(u, dict) and u.get("model"):
                    c = dodaj(u, f"turn {e.get('seq')}")
                    r["hodova"] += 1
                    # usage by estimate (a Gemini turn cut off at a record call): in the sum and separately
                    if u.get("ocena"):
                        r["oceneno"][0] += 1
                        r["oceneno"][1] += c
                        # the factual part of the turn (the first generation arrived with usageMetadata) is not an
                        # estimate: printed separately
                        if isinstance(f := (u.get("ocena_osnova") or {}).get("fakt_deo"), dict):
                            r["oceneno"][2] += cena({**f, "model": u.get("model")}) or 0.0
                if (e.get("seq") in s2s and e.get("seq") not in greska and e.get("seq") not in nema_hod
                        and not ima_rashod(u)):
                    r["provali"].append(f"{ime} turn {e.get('seq')}: s2s without usage {u}")
            elif ev == "s2s_potrosnja":
                dodaj(e["usage"], f"usage {e.get('vrsta')} of turn {e.get('seq')}")
                if e.get("vrsta") == "izgovori":
                    potrosnja_izg += ima_rashod(e["usage"])
            elif ev == "mozak_zagrev" and isinstance(e.get("usage"), dict):
                r["zagrev"][0] += 1
                r["zagrev"][1] += dodaj(e["usage"], "brain warm-up")
            elif ev == "s2s_pusten" and e.get("drzano_ms") is not None:
                r["drzano"].append(e["drzano_ms"])
            elif ev == "s2s_doslovno":
                r["doslovno"][0 if e.get("ok") else 1] += 1
                # streamed verbatim speech: the first sound the caller hears, and a partial release (the rest by our
                # voice)
                if e.get("prvi_zvuk_ms") is not None:
                    r["doslovno_prvi"].append(e["prvi_zvuk_ms"])
                r["doslovno_deo"] += bool(e.get("pusteno_tekst"))
                # engine speech has started, so usage is expected: the vendor sent audio or text (govorio; a "greska:
                # rok" after audio arrived is still billed). Logs without the govorio field are judged by the transcript
                # (a vendor refusal reads "greska: ...")
                izgovori += (bool(e["govorio"]) if "govorio" in e
                             else not str(e.get("transkript") or "").startswith("greska:"))
            elif ev == "s2s_snjato" and e.get("faza") == "izgovori":
                # verbatim speech was cancelled (by barge-in or by the end of the call, razlog): the vendor started it,
                # so usage is expected (OpenAI reports it for a cancelled response too, Gemini only with turnComplete;
                # then it is a measurement failure, not zero, and the failure line names the reason for the
                # cancellation)
                uzrok = uzrok_snjatja(e)
                r["doslovno_snjato"][uzrok] = r["doslovno_snjato"].get(uzrok, 0) + 1
                izgovori += 1
            elif ev == "s2s_potrosnja_nema":
                # the adapter itself knows that the request went out and no usage came (Gemini without turnComplete,
                # OpenAI without response.done of a cancelled response): usage is unknown, a measurement failure, not
                # zero
                if e.get("vrsta") == "hod":
                    r["provali"].append(f"{ime} turn {e.get('seq')}: usage of the s2s turn is unknown ({e.get('razlog')})")
                else:
                    nema_izg += 1
                    if (uzrok := snjato_izg.get(e.get("seq"))) is not None:
                        r["provali"].append(f"{ime} turn {e.get('seq')}: usage of verbatim speech cancelled by {uzrok}, not reported by the "
                                            f"vendor ({e.get('razlog')})")
                    else:
                        r["provali"].append(f"{ime} turn {e.get('seq')}: usage of verbatim speech did not arrive ({e.get('razlog')})")
            elif ev == "s2s_nas_glas":
                r["nas"] += 1
            # repeat of words after a guard refusal, and the text/audio ordering signals
            elif ev == "s2s_ponovljeno":
                r["ponovljeno"][0] += 1
                r["ponovljeno"][1] += e.get("ponovljeno_reci") or 0
            elif ev in ("s2s_tekst_kasni", "s2s_zapas_premasen", "s2s_prednjacenje") and e.get("seq") in oborvan:
                continue
            elif ev == "s2s_tekst_kasni":
                r["tekst_kasni"] += 1
            elif ev == "s2s_zapas_premasen":
                r["zapas_premasen"] += 1
            elif ev == "s2s_prednjacenje" and e.get("ms") is not None:
                r["prednjacenje"].append(e["ms"])
            elif ev == "tts_chars":
                r["tts_chars"] += e.get("chars") or 0
            # fallback brain request of the cascade: the usage of the cancelled primary is not logged
            elif ev == "mozak_rezerva":
                r["rezerva"] += 1
            elif ev in ("greska", "rt_greska"):
                r["greske"].append(str(e.get("err") or e.get("poruka") or e.get("kod"))[:120])
        r["snjato"] += len(s2s - kraj)  # cancelled s2s turns have no mozak_kraj, and their usage is not part of the run
        # speech whose usage the adapter did not report (s2s_potrosnja_nema is handled above)
        if potrosnja_izg + nema_izg < izgovori:
            r["provali"].append(f"{ime}: verbatim speech by engine {izgovori}, usage present for {potrosnja_izg}")
    return r


def main(katalozi) -> int:
    bad = 0
    for d in katalozi:
        r = prebroj(d)
        drzano = sorted(r["drzano"])
        med = drzano[len(drzano) // 2] if drzano else None
        # the Gemini tool prompt (toolUsePromptTokenCount) is priced at the input rate and is part of the sum (the
        # Google price page states the input rate for tool-use tokens and function declarations, quotes in the module
        # docstring); its token count and dollar share are printed separately
        suma = f"usage ${r['ukupno']:.4f}"
        print(f"{d}: {suma} for {r['hodova']} turns with usage (cancelled s2s turns not counted: "
              f"{r['snjato']}); s2s audio hold ms median {med}, max {drzano[-1] if drzano else None} "
              f"(n={len(drzano)}); verbatim by engine yes/no {r['doslovno'][0]}/{r['doslovno'][1]}, our voice {r['nas']}; "
              f"errors {len(r['greske'])} {r['greske'][:3]}; ElevenLabs voice characters {r['tts_chars']} (not priced in $)"
              + (f"; cascade brain turns without a model in the log: {r['bez_modela']}, priced as {CLAUDE_UMOLCANJE}" if r["bez_modela"] else "")
              + (f"; fallback brain requests {r['rezerva']} (usage of the cancelled primary not counted)" if r["rezerva"] else "")
              + (f"; Gemini tool prompt {r['alat_ulaz']} tokens ${r['alat_usd']:.4f} at the input price (in the sum)"
                 if r["alat_ulaz"] else "")
              + (f"; Gemini totalTokenCount minus the sum of fields {r['ukupno_razlika']}" if r["ukupno_razlika"] else "")
              + (f"; brain warm-ups: {r['zagrev'][0]}, ${r['zagrev'][1]:.4f} (in the sum)" if r["zagrev"][0] else "")
              + (f"; estimated {r['oceneno'][0]} turns ${r['oceneno'][1]:.4f} (Gemini turn cut off at the record call, "
                 f"rate from the raw log, in the sum" + (f"; of which actual usage before the record call ${r['oceneno'][2]:.4f}"
                                             if r["oceneno"][2] else "") + ")" if r["oceneno"][0] else "")
              + (f"; first audio of verbatim speech ms median {sorted(r['doslovno_prvi'])[len(r['doslovno_prvi']) // 2]}, "
                 f"max {max(r['doslovno_prvi'])} (n={len(r['doslovno_prvi'])})" if r["doslovno_prvi"] else "")
              + (f"; verbatim speech partial (the rest in our voice): {r['doslovno_deo']}" if r["doslovno_deo"] else "")
              + ("; verbatim speech cancelled: " + ", ".join(f"{k} {v}" for k, v in r["doslovno_snjato"].items())
                 if r["doslovno_snjato"] else "")
              + (f"; text lead over audio ms min {min(r['prednjacenje'])}, max {max(r['prednjacenje'])} "
                 f"(n={len(r['prednjacenje'])})" if r["prednjacenje"] else "")
              + (f"; repeat after a guard refusal: turns {r['ponovljeno'][0]}, words {r['ponovljeno'][1]}"
                 if r["ponovljeno"][0] else "")
              + (f"; ALARM text did not lead the audio (the release could have let out unapproved text): turns {r['tekst_kasni']}"
                 if r["tekst_kasni"] else "")
              + (f"; ALARM lead exceeds the margin (the repeat could have missed a word): turns {r['zapas_premasen']}"
                 if r["zapas_premasen"] else ""))
        for p in r["provali"]:
            print(f"MEASUREMENT FAIL {d}: {p}")
        bad += len(r["provali"])
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
