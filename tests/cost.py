"""Cost counter of a live run (receptionist/cost.py) over the event logs. A speech-to-speech turn with no usage or
with zero usage is a measurement failure, not a zero cost. No network.
Run: .venv/bin/python -m tests.cost (exit code 1 on failure)."""
import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
import types

os.environ["ANTHROPIC_API_KEY"] = "test-kljuc"  # keys.get prefers the environment over the file: the real key is never read

from receptionist import llm, cost  # noqa: E402

bad, KOREN = 0, None  # KOREN is the temporary directory of the test run (TemporaryDirectory cleans it up)
GEM, OAI = "models/gemini-4-live", "gpt-realtime-2.1-mini"


def proveri(ime, ok, detalj=""):
    global bad
    bad += not ok
    print("OK " if ok else "FAIL", ime, detalj)


def gem_usage(n_in=700, n_out=120):
    return {"in": n_in, "out": n_out, "in_cached": 0, "ukupno": n_in + n_out, "model": GEM,
            "in_detalji": [{"modality": "AUDIO", "tokenCount": n_in // 2}, {"modality": "TEXT", "tokenCount": n_in - n_in // 2}],
            "out_detalji": [{"modality": "AUDIO", "tokenCount": n_out}]}


def oai_usage(n_in=900, n_out=80):
    return {"in": n_in, "out": n_out, "in_audio": n_in // 3 * 2, "in_text": n_in - n_in // 3 * 2, "in_cached": 0,
            "out_audio": n_out // 2, "out_text": n_out - n_out // 2, "model": OAI}


def prolaz(*dogadjaji, ime="s01_x"):
    d = tempfile.mkdtemp(prefix="prolaz_", dir=KOREN)
    with open(f"{d}/{ime}_dogadjaji.jsonl", "w", encoding="utf-8") as f:
        f.write("ne json\n")  # a broken log line is skipped
        for e in dogadjaji:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    return d


def ulaz(seq, model=GEM):
    return {"ev": "s2s_ulaz", "seq": seq, "zvuk_ms": 900, "model": model}


def kraj(seq, usage):
    return {"ev": "mozak_kraj", "seq": seq, "text": "Izvolite.", "usage": usage}


def pokreni(d):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        kod = cost.main([d])
    return kod, out.getvalue()


def main():
    global KOREN
    with tempfile.TemporaryDirectory() as KOREN:
        provere()
        g1_brojac()
        g3_brojac()
    print(f"\nRESULT: {'ALL CORRECT' if not bad else f'{bad} FAILURES'}")
    sys.exit(1 if bad else 0)


class LazniTok:
    """Anthropic SDK messages.stream stream: a text delta and a final message with usage."""

    def __init__(self):
        self.usage = types.SimpleNamespace(input_tokens=392, output_tokens=85, cache_read_input_tokens=3100,
                                           cache_creation_input_tokens=40, inference_geo="global")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        async def gen():
            yield types.SimpleNamespace(type="content_block_delta", delta=types.SimpleNamespace(type="text_delta",
                                                                                                  text="Izvolite."))
        return gen()

    async def get_final_message(self):
        return types.SimpleNamespace(usage=self.usage)


async def mozak_usage():
    m = llm.Mozak("PRAVILA", model="claude-haiku-5-5")
    m.client = types.SimpleNamespace(messages=types.SimpleNamespace(stream=lambda **kw: LazniTok()))
    return [x for k, x, _ in [y async for y in m.stream([{"role": "user", "content": "Halo?"}], "kontekst")] if k == "usage"]


def provere():
    u = asyncio.run(mozak_usage())
    proveri("rashod: the cascade brain usage carries the model (llm.Mozak), otherwise the cascade cost would be $0",
            u and u[0].get("model") == "claude-haiku-5-5" and u[0].get("cache_write") == 40 and cost.cena(u[0]) > 0, str(u))
    # 1. Gemini turns with usage and verbatim speech with usage: priced per token kind, no failures
    d = prolaz(ulaz(1), kraj(1, gem_usage()), ulaz(2), kraj(2, gem_usage()),
               {"ev": "s2s_doslovno", "seq": 2, "ok": True, "tekst": "Subota u deset.", "transkript": "Subota u deset."},
               {"ev": "s2s_potrosnja", "vrsta": "izgovori", "usage": gem_usage(300, 60)})
    r = cost.prebroj(d)
    jedan = (350 * 0.75 + 350 * 3.00 + 120 * 12.00) / 1e6  # input: 350 text and 350 audio tokens; output: 120 audio tokens
    izg = (150 * 0.75 + 150 * 3.00 + 60 * 12.00) / 1e6
    # bridge calls (web_phone.py): poziv_<time>/dogadjaji.jsonl, given either as the bridge output directory or as a single call directory
    most = tempfile.mkdtemp(prefix="most_", dir=KOREN)
    for ime in ("poziv_20261217_144624", "poziv_20261217_145150"):
        os.makedirs(f"{most}/{ime}")
        with open(f"{most}/{ime}/dogadjaji.jsonl", "w", encoding="utf-8") as f:
            for e in (ulaz(1), kraj(1, gem_usage())):
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
    rm, rz = cost.prebroj(most), cost.prebroj(f"{most}/poziv_20261217_144624")
    proveri("rashod: bridge calls are read: the bridge output directory (2 calls) and a single call directory",
            rm["hodova"] == 2 and abs(rm["ukupno"] - 2 * jedan) < 1e-12 and rz["hodova"] == 1
            and abs(rz["ukupno"] - jedan) < 1e-12, f"{rm['hodova']} {rm['ukupno']} {rz['hodova']}")
    kod, out = pokreni(d)
    proveri("rashod: Gemini turns and verbatim speech with usage: sum per token kind, no failures, exit code 0",
            abs(r["ukupno"] - (2 * jedan + izg)) < 1e-12 and r["hodova"] == 2 and not r["provali"] and kod == 0
            and "FAIL" not in out, f"{r['ukupno']} {r['provali']} {kod}")
    # 2. a Gemini turn without usage (usageMetadata after turnComplete not read): measurement failure, exit code 1
    kod, out = pokreni(prolaz(ulaz(1), kraj(1, gem_usage()), ulaz(2), kraj(2, None)))
    proveri("rashod: an s2s turn without usage is a MEASUREMENT FAILURE naming the turn, exit code 1",
            kod == 1 and "MEASUREMENT FAIL" in out and "turn 2" in out and "turn 1" not in out, out[-200:])
    # 3. zero usage with a model is also a failure, not a zero
    kod, out = pokreni(prolaz(ulaz(1), kraj(1, {**gem_usage(0, 0), "in_detalji": None, "out_detalji": None})))
    proveri("rashod: zero usage of an s2s turn is a measurement failure, not $0", kod == 1 and "turn 1" in out, out[-200:])
    # 4. OpenAI s2s follows the same rule; a turn with a vendor error and a cancelled turn (no mozak_kraj) are not failures
    oai = {"in": 900, "out": 80, "in_audio": 600, "in_text": 300, "in_cached": 0, "in_cached_text": 0,
           "in_cached_audio": 0, "out_audio": 70, "out_text": 10, "model": OAI}
    d = prolaz(ulaz(1, OAI), kraj(1, oai), ulaz(2, OAI), {"ev": "greska", "seq": 2, "err": "failed"}, kraj(2, None),
               ulaz(3, OAI))
    r = cost.prebroj(d)
    kod, _ = pokreni(d)
    proveri("rashod: OpenAI: an errored turn and a cancelled turn are not failures; cancelled turns are counted separately",
            kod == 0 and r["hodova"] == 1 and r["snjato"] == 1 and len(r["greske"]) == 1, f"{r}")
    # 5. cascade (turns without s2s_ulaz, Claude usage): the s2s rule does not apply; the brain is priced as Haiku 5.5,
    # a log without a model is priced with the default model and flagged; the voice is priced per character
    mozak = {"in": 392, "out": 85, "cache_read": 3100, "cache_write": 40}
    d = prolaz(kraj(1, mozak), kraj(2, {**mozak, "model": "claude-haiku-5-5"}), kraj(3, None),
               {"ev": "mozak_rezerva", "seq": 3, "razlog": "rok"}, {"ev": "tts_chars", "chars": 176})
    r = cost.prebroj(d)
    kod, out = pokreni(d)
    jedan = (392 * 0.10 + 40 * 0.125 + 3100 * 0.01 + 85 * 0.50) / 1e6
    proveri("rashod: cascade: Claude brain per token (input, cache write and read, output), no model means the default "
            "with a flag, voice per character, fallback request counted, not a failure",
            kod == 0 and r["hodova"] == 2 and abs(r["ukupno"] - 2 * jedan) < 1e-12 and r["bez_modela"] == 1
            and r["tts_chars"] == 176 and r["rezerva"] == 1 and "turns without a model in the log: 1" in out
            and "characters 176" in out and "fallback brain requests 1" in out, out[-300:])
    # 6. verbatim engine speech without a usage event is a failure; a vendor failure (transkript greska:) is not
    kod, out = pokreni(prolaz(ulaz(1), kraj(1, gem_usage()),
                              {"ev": "s2s_doslovno", "seq": 1, "ok": True, "tekst": "A", "transkript": "A"},
                              {"ev": "s2s_doslovno", "seq": 1, "ok": False, "tekst": "B", "transkript": "greska: TimeoutError"}))
    proveri("rashod: verbatim engine speech without usage is a failure (1 of 1, the vendor failure is not counted)",
            kod == 1 and "verbatim speech by engine 1, usage present for 0" in out, out[-200:])
    # 7. cascade brain warm-up: llm.Mozak.warm returns its usage and the counter adds it to the sum
    uz = asyncio.run(mozak_warm()) or {}  # if warm returns nothing the check fails by name instead of raising a Traceback
    proveri("rashod: brain warm-up (llm.Mozak.warm) returns usage with the model and the cache write",
            uz.get("model") == "claude-haiku-5-5" and uz.get("cache_write") == 3100 and uz.get("out") == 1, str(uz))
    zag = (8 * 0.10 + 3100 * 0.125 + 1 * 0.50) / 1e6
    d = prolaz({"ev": "mozak_zagrev", "usage": uz}, kraj(1, {**mozak, "model": "claude-haiku-5-5"}))
    r = cost.prebroj(d)
    kod, out = pokreni(d)
    proveri("rashod: brain warm-up is part of the sum and printed separately (on a cold call it is the cache write)",
            kod == 0 and abs(r["ukupno"] - (zag + jedan)) < 1e-12 and r["hodova"] == 1 and r["zagrev"][0] == 1
            and f"brain warm-ups: 1, ${zag:.4f}" in out, out[-300:])
    # 8. price only from a verified price-list row: an unknown model and a Claude prompt over 100k tokens are
    # measurement failures, not $0; the same holds for s2s and for warm-up
    for ime_, dog in (("Claude model not in the price list", kraj(1, {**mozak, "model": "claude-opus-5-5"})),
                      ("Claude prompt over 100k tokens", kraj(1, {**mozak, "cache_read": 99_600, "model": "claude-haiku-5-5"})),
                      ("warm-up with an unknown model", {"ev": "mozak_zagrev", "usage": {**uz, "model": "claude-x"}}),
                      ("s2s usage with an unknown model", {"ev": "s2s_potrosnja", "vrsta": "izgovori", "seq": 1,
                                                         "usage": {**gem_usage(), "model": "models/gemini-x"}})):
        kod, out = pokreni(prolaz(dog))
        proveri(f"rashod: {ime_}: MEASUREMENT FAILURE, exit code 1, not $0",
                kod == 1 and "MEASUREMENT FAIL" in out and "no price in the verified price list" in out, out[-250:])
    # 9. Gemini: thinking is priced at the text output rate (price list gemini-4-live "Output price (including thinking
    # tokens)"), the tool prompt at the input rate, totalTokenCount beyond the sum of the fields is reported as a number
    from receptionist import gemini_live
    gu = {**gemini_live.potrosnja({"promptTokenCount": 700, "responseTokenCount": 120, "totalTokenCount": 907,
                                    "thoughtsTokenCount": 50, "toolUsePromptTokenCount": 30,
                                    "promptTokensDetails": gem_usage()["in_detalji"],
                                    "responseTokensDetails": gem_usage()["out_detalji"]}), "model": GEM}
    proveri("rashod: Gemini potrosnja carries thoughtsTokenCount and toolUsePromptTokenCount",
            gu.get("misli") == 50 and gu.get("alat_ulaz") == 30, str(gu))
    d = prolaz(ulaz(1), kraj(1, gu))
    r = cost.prebroj(d)
    kod, out = pokreni(d)
    jedan_g = (350 * 0.75 + 350 * 3.00 + 120 * 12.00 + 50 * 4.50 + 30 * 0.75) / 1e6
    proveri("rashod: Gemini: thinking at the text output rate, tool prompt at the text input rate, "
            "the total difference as a number",
            kod == 0 and abs(r["ukupno"] - jedan_g) < 1e-12 and f"usage ${jedan_g:.4f}" in out
            and "Gemini tool prompt 30 tokens $0.0000 at the input price (in the sum)" in out
            and "minus the sum of fields 7" in out and "LOWER BOUND" not in out, f"{r['ukupno']} {jedan_g} {out[-300:]}")
    # The Google price list gives an input rate for tool-use tokens (Pricing for tools) and function declarations
    # (function-calling), so the sum is complete, without a "lower bound" flag; the modality comes from
    # toolUsePromptTokensDetails: audio is priced at the audio input rate. The token count is large so that the dollar
    # share is visible when printed with 4 decimals
    gz = {**gemini_live.potrosnja({"promptTokenCount": 700, "responseTokenCount": 120, "totalTokenCount": 41_820,
                                    "toolUsePromptTokenCount": 41_000,
                                    "toolUsePromptTokensDetails": [{"modality": "TEXT", "tokenCount": 40_000},
                                                                   {"modality": "AUDIO", "tokenCount": 1_000}],
                                    "promptTokensDetails": gem_usage()["in_detalji"],
                                    "responseTokensDetails": gem_usage()["out_detalji"]}), "model": GEM}
    d = prolaz(ulaz(1), kraj(1, gz))
    r = cost.prebroj(d)
    kod, out = pokreni(d)
    alat = (40_000 * 0.75 + 1_000 * 3.00) / 1e6  # $0.033
    bez_alata = (350 * 0.75 + 350 * 3.00 + 120 * 12.00) / 1e6
    proveri("rashod: Gemini tool prompt is in the sum at the input rate: text $0.75, audio $3.00 per 1M "
            "(toolUsePromptTokensDetails)",
            kod == 0 and abs(r["ukupno"] - (bez_alata + alat)) < 1e-12 and abs(r.get("alat_usd", 0) - alat) < 1e-12
            and f"usage ${bez_alata + alat:.4f}" in out
            and "Gemini tool prompt 41000 tokens $0.0330 at the input price (in the sum)" in out
            and "LOWER BOUND" not in out and "minus the sum of fields" not in out,
            f"{r['ukupno']} {bez_alata + alat} {r.get('alat_usd')} {out[-300:]}")
    _, bez = pokreni(prolaz(ulaz(1), kraj(1, {**gu, "alat_ulaz": 0})))
    proveri("rashod: without a tool prompt there is no line about it",
            "Gemini tool prompt" not in bez and "usage $" in bez, bez[-200:])
    proveri("rashod: the 100k boundary is inclusive: priced from the verified row",
            cost.cena({**mozak, "cache_read": 100_000 - 392 - 40, "model": "claude-haiku-5-5"}) is not None, "")


def g1_brojac():
    """The counter reports the repeat after a guard rejection and the text/audio order alarms, so a change of order on
    the vendor side is never silent."""
    d = prolaz(ulaz(1), kraj(1, gem_usage()), {"ev": "s2s_prednjacenje", "seq": 1, "ms": 420, "zapas_ms": 1500},
               {"ev": "s2s_ponovljeno", "seq": 1, "ponovljeno_reci": 3, "od_komada": 1, "zapas_ms": 1500},
               ulaz(2), kraj(2, gem_usage()), {"ev": "s2s_prednjacenje", "seq": 2, "ms": 0, "zapas_ms": 1500},
               {"ev": "s2s_tekst_kasni", "seq": 2, "ms": 0},
               ulaz(3), kraj(3, gem_usage()), {"ev": "s2s_zapas_premasen", "seq": 3, "ms": 1800, "zapas_ms": 1500})
    kod, out = pokreni(d)
    proveri("rashod: repeat after a rejection and the order alarms are reported in the summary",
            kod == 0 and "repeat after a guard refusal: turns 1, words 3" in out and "text lead over audio ms min 0, max 420" in out
            and "ALARM text did not lead the audio" in out and "turns 1" in out.split("ALARM lead")[1], out[-400:])
    # A turn cut off at the booking call: the end of audio is an interruption, not the end of speech. The events are
    # taken verbatim from a live run log (turn 7, written before the engine fix): the alarm and the measurement of such
    # a turn are ignored; the same signal in an ordinary turn (turn 9) counts
    d = prolaz(ulaz(2), kraj(2, gem_usage()), {"ev": "s2s_prednjacenje", "seq": 2, "ms": 519, "zapas_ms": 1500},
               ulaz(7), {"ev": "s2s_kraj_na_zapisu", "seq": 7, "funkcija": "zakazi"},
               kraj(7, {**gem_usage(), "ocena": True}), {"ev": "s2s_prednjacenje", "seq": 7, "ms": 0, "zapas_ms": 1500},
               {"ev": "s2s_tekst_kasni", "seq": 7, "ms": 0},
               {"ev": "s2s_zapas_premasen", "seq": 7, "ms": 1600, "zapas_ms": 1500})
    kod, out = pokreni(d)
    proveri("rashod: a turn cut off at the booking call: order alarms and the lead measurement are ignored",
            kod == 0 and "text lead over audio ms min 519, max 519 (n=1)" in out
            and "ALARM" not in out, out[-400:])
    d = prolaz(ulaz(7), {"ev": "s2s_kraj_na_zapisu", "seq": 7, "funkcija": "zakazi"}, kraj(7, {**gem_usage(), "ocena": True}),
               ulaz(9), kraj(9, gem_usage()), {"ev": "s2s_prednjacenje", "seq": 9, "ms": -71, "zapas_ms": 1500},
               {"ev": "s2s_tekst_kasni", "seq": 9, "ms": 71})
    kod, out = pokreni(d)
    proveri("rashod: the alarm of an ordinary turn after a cut-off one (-71 ms) counts: the instrument is not weakened",
            kod == 0 and "text lead over audio ms min -71, max -71 (n=1)" in out
            and "ALARM text did not lead the audio (the release could have let out unapproved text): turns 1" in out, out[-400:])


def g3_brojac():
    """Streamed verbatim speech: the counter prints the first sound the caller hears (prvi_zvuk_ms) and partial verbatim
    speech whose remainder is spoken by our own voice."""
    izg = {"ev": "s2s_potrosnja", "vrsta": "izgovori", "usage": gem_usage(300, 60)}
    d = prolaz(ulaz(1), kraj(1, gem_usage()), izg,
               {"ev": "s2s_doslovno", "seq": 1, "ok": True, "tekst": "A", "transkript": "A", "ms": 4000, "prvi_zvuk_ms": 700},
               ulaz(2), kraj(2, gem_usage()), izg,
               {"ev": "s2s_doslovno", "seq": 2, "ok": False, "tekst": "A b", "transkript": "A x", "ms": 900,
                "prvi_zvuk_ms": 1100, "razlog": "razislo", "pusteno_tekst": "A"}, {"ev": "s2s_nas_glas", "seq": 2, "tekst": "b"},
               ulaz(3), kraj(3, gem_usage()), izg,
               {"ev": "s2s_doslovno", "seq": 3, "ok": False, "tekst": "C", "transkript": "greska: rok", "ms": 3000,
                "prvi_zvuk_ms": None, "razlog": "rok"}, {"ev": "s2s_nas_glas", "seq": 3, "tekst": "C"})
    kod, out = pokreni(d)
    proveri("rashod: first sound of verbatim speech (median, max, n) and partial verbatim speech are reported as numbers",
            kod == 0 and "first audio of verbatim speech ms median 1100, max 1100 (n=2)" in out
            and "verbatim speech partial (the rest in our voice): 1" in out and "verbatim by engine yes/no 1/2" in out, out[-500:])
    d = prolaz(ulaz(1), kraj(1, gem_usage()))
    kod, out = pokreni(d)
    proveri("rashod: without verbatim speech there are no lines about the first sound and partial speech",
            "first audio of verbatim speech" not in out and "verbatim speech partial" not in out, out[-300:])
    # verbatim speech cancelled by a barge-in: OpenAI reports the usage of the cancelled response, so the total is
    # right; Gemini sends usage only with turnComplete, so cancelled speech without usage is a measurement failure
    snjato = {"ev": "s2s_snjato", "seq": 2, "faza": "izgovori"}
    d = prolaz(ulaz(1), kraj(1, gem_usage()), ulaz(2), kraj(2, gem_usage()), snjato, izg)
    kod, out = pokreni(d)
    proveri("rashod: verbatim speech cancelled by a barge-in, its usage is present: counted, total is right",
            kod == 0 and "verbatim speech cancelled: barge-in 1" in out and "MEASUREMENT FAIL" not in out, out[-400:])
    d = prolaz(ulaz(1), kraj(1, gem_usage()), ulaz(2), kraj(2, gem_usage()), snjato)
    kod, out = pokreni(d)
    proveri("rashod: verbatim speech cancelled by a barge-in without vendor usage: MEASUREMENT FAILURE, not zero",
            kod != 0 and "MEASUREMENT FAIL" in out and "verbatim speech by engine 1, usage present for 0" in out, out[-400:])
    # A live K9PG turn 8 (events verbatim): the end of the call cut off the readback and Gemini sent no usage. The
    # measurement failure stays, and its line names the reason for the cancellation; a barge-in has its own line
    nema = {"ev": "s2s_potrosnja_nema", "seq": 8, "vrsta": "izgovori", "razlog": "usageMetadata nije stigao"}
    kz = {"ev": "s2s_snjato", "seq": 8, "faza": "izgovori", "razlog": "kraj_zvonka"}
    d = prolaz(ulaz(8), kraj(8, gem_usage()), kz, nema)
    kod, out = pokreni(d)
    proveri("rashod: verbatim speech cancelled by the end of the call without Gemini usage: MEASUREMENT FAILURE with the reason, not \"did not arrive\"",
            kod != 0 and out.count("MEASUREMENT FAIL") == 1 and "verbatim speech cancelled: end of call 1" in out
            and "turn 8: usage of verbatim speech cancelled by end of call, not reported by the vendor (usageMetadata nije stigao)" in out
            and "did not arrive" not in out and "barge-in" not in out, out[-500:])
    d = prolaz(ulaz(7), kraj(7, gem_usage()), {**kz, "seq": 7, "razlog": "perebivanje"}, {**nema, "seq": 7},
               ulaz(8), kraj(8, gem_usage()), kz, nema)
    kod, out = pokreni(d)
    proveri("rashod: two cancellations for different reasons: each with its own reason, per turn",
            kod != 0 and "verbatim speech cancelled: barge-in 1, end of call 1" in out
            and "turn 7: usage of verbatim speech cancelled by barge-in, not reported by the vendor" in out
            and "turn 8: usage of verbatim speech cancelled by end of call, not reported by the vendor" in out, out[-600:])
    d = prolaz(ulaz(8), kraj(8, gem_usage()), {"ev": "s2s_snjato", "seq": 8, "faza": "izgovori"}, nema)
    kod, out = pokreni(d)
    proveri("rashod: a log without the razlog field (only prekini_hod wrote the cancellation) counts as cancelled by a barge-in",
            kod != 0 and "turn 8: usage of verbatim speech cancelled by barge-in, not reported by the vendor" in out
            and "verbatim speech cancelled: barge-in 1" in out, out[-400:])
    d = prolaz(ulaz(8), kraj(8, gem_usage()), nema)
    kod, out = pokreni(d)
    proveri("rashod: a log without a cancellation event has no reason, so the plain \"did not arrive\" line is used",
            kod != 0 and "turn 8: usage of verbatim speech did not arrive (usageMetadata nije stigao)" in out
            and "verbatim speech cancelled" not in out, out[-400:])
    # Verbatim-speech deadline after audio had arrived: the transcript is "greska: rok" but the vendor did speak
    # (govorio). Gemini sends no usage without turnComplete, so this is a measurement failure, not zero; OpenAI sends
    # the usage of the cancelled response
    rok = {"ev": "s2s_doslovno", "seq": 2, "ok": False, "tekst": "C", "govorio": True, "transkript": "greska: rok",
           "ms": 3001, "prvi_zvuk_ms": None, "razlog": "rok"}
    d = prolaz(ulaz(1), kraj(1, gem_usage()), ulaz(2), kraj(2, gem_usage()), rok, {"ev": "s2s_nas_glas", "seq": 2, "tekst": "C"})
    kod, out = pokreni(d)
    proveri("rashod: \"greska: rok\" with audio received (govorio) and no vendor usage: MEASUREMENT FAILURE, not zero",
            kod != 0 and "verbatim speech by engine 1, usage present for 0" in out, out[-400:])
    d = prolaz(ulaz(1, OAI), kraj(1, oai_usage()), ulaz(2, OAI), kraj(2, oai_usage()), rok,
               {"ev": "s2s_potrosnja", "vrsta": "izgovori", "status": "cancelled", "usage": oai_usage()})
    kod, out = pokreni(d)
    proveri("rashod: \"greska: rok\" with audio received and the usage of the cancelled response: total is right, no failure",
            kod == 0 and "MEASUREMENT FAIL" not in out, out[-400:])
    d = prolaz(ulaz(1), kraj(1, gem_usage()), {**rok, "govorio": False, "transkript": "greska: ConnectionError",
                                               "razlog": "ConnectionError"})
    kod, out = pokreni(d)
    proveri("rashod: vendor failure before the first sound and text (govorio False): speech never started, no usage expected",
            kod == 0 and "MEASUREMENT FAIL" not in out, out[-400:])
    # The adapter itself reports that the request went out but there is no usage (s2s_potrosnja_nema): a measurement
    # failure line with the reason, once (the summary check of speech against usage does not repeat it)
    nema = {"ev": "s2s_potrosnja_nema", "vrsta": "izgovori", "razlog": "response.done nije stigao 5.0 s"}
    d = prolaz(ulaz(1, OAI), kraj(1, oai_usage()), ulaz(2, OAI), kraj(2, oai_usage()), rok, nema)
    kod, out = pokreni(d)
    proveri("rashod: s2s_potrosnja_nema is a MEASUREMENT FAILURE with the reason, once",
            kod != 0 and out.count("MEASUREMENT FAIL") == 1 and "usage of verbatim speech did not arrive (response.done nije stigao"
            in out, out[-400:])
    d = prolaz(ulaz(1, OAI), kraj(1, oai_usage()), nema)
    kod, out = pokreni(d)
    proveri("rashod: s2s_potrosnja_nema without a speech event (deadline before the first sound) is also a MEASUREMENT FAILURE",
            kod != 0 and out.count("MEASUREMENT FAIL") == 1, out[-400:])
    # Two speeches in a call: for the first the adapter reported that there is no usage, about the second it said
    # nothing. These are two distinct failures and both appear as lines (nema is counted once and does not cover a
    # speech without an event)
    d = prolaz(ulaz(1, OAI), kraj(1, oai_usage()), {**rok, "seq": 1}, {**nema, "seq": 1}, ulaz(2, OAI), kraj(2, oai_usage()),
               {**rok, "seq": 2})
    kod, out = pokreni(d)
    proveri("rashod: two speeches, one with s2s_potrosnja_nema and one with no event: TWO MEASUREMENT FAILURE lines",
            kod != 0 and out.count("MEASUREMENT FAIL") == 2 and "turn 1: usage of verbatim speech did not arrive" in out
            and "verbatim speech by engine 2, usage present for 0" in out, out[-500:])
    # the turn number in the failure line comes from the adapter event seq, not "turn None"
    d = prolaz(ulaz(7, OAI), kraj(7, oai_usage()), {**rok, "seq": 7}, {**nema, "seq": 7})
    kod, out = pokreni(d)
    proveri("rashod: s2s_potrosnja_nema with seq: the failure line names turn 7",
            kod != 0 and "turn 7: usage of verbatim speech did not arrive" in out and "turn None" not in out, out[-400:])
    # A Gemini turn cut off at the booking call: the usage is an estimate (ocena), included in the sum and printed on
    # its own "estimated N turns $X" line; with no basis for an estimate (s2s_potrosnja_nema vrsta hod) there is one
    # measurement failure with the reason
    oc = {**gem_usage(1000, 100), "misli": 50, "ocena": True}
    d = prolaz(ulaz(1), kraj(1, gem_usage()), ulaz(2), kraj(2, oc))
    kod, out = pokreni(d)
    c1, c2 = cost.cena(gem_usage()), cost.cena(oc)
    proveri("rashod: an estimated turn is in the sum and on its own estimate line, no failure",
            kod == 0 and f"usage ${c1 + c2:.4f} for 2 turns" in out and f"estimated 1 turns ${c2:.4f}" in out
            and "MEASUREMENT FAIL" not in out, out[-500:])
    # The estimated turn also had actual usage (the first generation of the turn): its dollar share is printed
    # separately. fakt_deo in the log has no "model": the adapter stores potrosnja() output, the model only at the top level
    fakt = {k: v for k, v in gem_usage(5000, 10).items() if k != "model"}
    oc5 = {**gem_usage(10000, 30), "ocena": True, "ocena_osnova": {"fakt_deo": fakt}}
    d = prolaz(ulaz(1), kraj(1, gem_usage()), ulaz(2), kraj(2, oc5))
    kod, out = pokreni(d)
    c5, cf = cost.cena(oc5), cost.cena({**fakt, "model": oc5["model"]})
    proveri("rashod: an estimated turn with an actual part: the estimate line also names the actual usage",
            kod == 0 and f"estimated 1 turns ${c5:.4f}" in out and f"of which actual usage before the record call ${cf:.4f}" in out
            and cf > 0, out[-500:])
    # the actual share is only printed: the turn counts once in the grand total
    c1 = cost.cena(gem_usage())
    proveri("rashod: grand total with an estimated turn and an actual share: turn 1 plus turn 2, the share is not "
            "counted twice", kod == 0 and f"usage ${c1 + c5:.4f} for 2 turns" in out, out[-500:])
    d = prolaz(ulaz(1), kraj(1, gem_usage()))
    kod, out = pokreni(d)
    proveri("rashod: without estimated turns there is no estimate line", kod == 0 and "estimated" not in out, out[-300:])
    d = prolaz(ulaz(1), {"ev": "s2s_potrosnja_nema", "seq": 1, "vrsta": "hod",
                         "razlog": "turn cut off at the record call, no turn with usage to estimate from in the call"}, kraj(1, None))
    kod, out = pokreni(d)
    proveri("rashod: a cut-off turn without a basis for an estimate: ONE measurement failure with the reason, not zero",
            kod != 0 and out.count("MEASUREMENT FAIL") == 1 and "turn 1: usage of the s2s turn is unknown (turn cut off" in out,
            out[-500:])
    # logs written before the govorio field (a live K9PO event, verbatim): the speech is judged by its transcript, with no
    # false zero: with usage there is no failure, without usage there is
    zivo = {"seq": 6, "ok": True, "tekst": "Upisujem: Jelena Stojanović, telefon nula šest četiri, dva dva dva, tri tri "
            "četiri četiri, četvrtak, 10:30, doktor Marković. Da li je sve tačno?", "transkript": "Upisujem: Jelena "
            "Stojanović, telefon nula šest četiri, dva dva dva, tri tri četiri četiri, četvrtak, 10:30, doktor Marković. "
            "Da li je sve tačno?", "ms": 2549, "ev": "s2s_doslovno", "t": 517627.19932279, "_rx_i": 2692}
    d = prolaz(ulaz(6, OAI), kraj(6, oai_usage()), zivo)
    kod, out = pokreni(d)
    proveri("rashod: a log without the govorio field and without speech usage: MEASUREMENT FAILURE, not a false zero",
            kod != 0 and "verbatim speech by engine 1, usage present for 0" in out, out[-400:])
    d = prolaz(ulaz(6, OAI), kraj(6, oai_usage()), {"ev": "s2s_potrosnja", "vrsta": "izgovori", "usage": oai_usage()}, zivo)
    kod, out = pokreni(d)
    proveri("rashod: a log without the govorio field and with speech usage: total is right, no failure",
            kod == 0 and "MEASUREMENT FAIL" not in out and "verbatim by engine yes/no 1/0" in out, out[-400:])


async def mozak_warm():
    m = llm.Mozak("PRAVILA", model="claude-haiku-5-5")

    async def create(**kw):
        return types.SimpleNamespace(usage=types.SimpleNamespace(input_tokens=8, output_tokens=1, cache_read_input_tokens=0,
                                                                 cache_creation_input_tokens=3100, inference_geo="global"))
    m.client = types.SimpleNamespace(messages=types.SimpleNamespace(create=create))
    return await m.warm()


if __name__ == "__main__":
    main()
