"""Call engine setting (receptionist/settings.py) without an external network: a value from the catalog, building the
configuration, reading the file and its sha256 snapshot, key checks against a fake vendor (answers 200/401/404/500,
timeout, model list), atomic write and refusal that leaves the file unchanged, availability by keys, the command line,
and the agent taking its engine from the setting and writing a snapshot.

Run: .venv/bin/python -m tests.settings   (exit code 1 on any failure)
"""
import asyncio
import contextlib
import hashlib
import io
import json
import os
import stat
import sys
import tempfile

from aiohttp import web
from aiohttp.test_utils import TestServer

from receptionist import settings
from receptionist.config import GEMINI_LIVE, KASKADA, KONFIGI, OPENAI_POLU, OPENAI_RT

greske: list[str] = []
KLJUCEVI = ("ELEVENLABS_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY")


def proveri(uslov: bool, opis: str, detalj: str = ""):
    print(("ok   " if uslov else "FAIL ") + opis + ("" if uslov else f"  [{detalj}]"))
    if not uslov:
        greske.append(opis)


def greska(f, *a) -> str | None:
    try:
        f(*a)
    except settings.Greska as e:
        return e.kod
    except Exception as e:  # noqa: BLE001 - not a Greska (TypeError etc.): the check fails by name instead of aborting the suite
        return type(e).__name__
    return None


def vrednost():
    pv = settings.proveri_vrednost
    proveri(pv({"dvizhok": "gemini_live", "model": "models/gemini-4-live"}) == {"dvizhok": "gemini_live",
                                                                             "model": "models/gemini-4-live"},
            "a value from the catalog is accepted as is")
    proveri(pv({"dvizhok": "openai_rt"}) == {"dvizhok": "openai_rt", "model": "gpt-realtime-2.1-mini"},
            "model not given: the first model of the engine")
    proveri(greska(pv, {"dvizhok": "grok"}) == "nepoznat_dvizhok", "unknown engine: refusal nepoznat_dvizhok")
    proveri(greska(pv, {"dvizhok": "gemini_live", "model": "gemini-1"}) == "nepoznat_model",
            "model not in the engine catalog: refusal nepoznat_model")
    proveri(greska(pv, {"dvizhok": "openai_polu", "model": "gpt-realtime-2.1"}) == "nepoznat_model",
            "a model of another engine (full Realtime was not measured for the half-cascade): refusal")
    proveri(greska(pv, {"dvizhok": "kaskada", "x": 1}) == "nepoznato_polje", "extra field: refusal nepoznato_polje")
    proveri(greska(pv, ["kaskada"]) == "nije_objekat", "not an object: refusal nije_objekat")
    # a list or an object instead of a string used to raise TypeError (HTTP 500 for the owner, call aborted)
    for d in ({"dvizhok": ["kaskada"]}, {"dvizhok": {"a": 1}}, {"dvizhok": 5}, {"dvizhok": "kaskada", "model": ["x"]},
              {"dvizhok": "openai_rt", "model": {"m": 1}}):
        proveri(greska(pv, d) == "nije_tekst", f"engine or model is not a string: refusal nije_tekst: {d}", str(greska(pv, d)))
    try:
        pv({"dvizhok": "grok"})
    except settings.Greska as e:
        proveri("Unknown engine 'grok'" in e.poruka and "gemini_live" in e.poruka,
                "refusal reason in words: what is wrong and what is allowed", e.poruka)


def konfiguracija():
    oc = {KASKADA: ("K10P", "model"), OPENAI_RT: ("K9PO", "rt_model"), OPENAI_POLU: ("K9PH", "rt_model"),
          GEMINI_LIVE: ("K9PG", "gem_model")}
    for v in settings.VARIJANTE.values():
        osnova, polje = oc[v.dvizhok]
        for m in v.modeli:
            k = settings.konfig({"dvizhok": v.dvizhok, "model": m})
            proveri(k.dvizhok == v.dvizhok and getattr(k, polje) == m and k.ime == f"nastavke:{v.dvizhok}"
                    and {a: b for a, b in k.dict().items() if a not in ("ime", polje)}
                    == {a: b for a, b in KONFIGI[osnova].dict().items() if a not in ("ime", polje)},
                    f"configuration {v.dvizhok}/{m} = {osnova} with the model in {polje}, the rest as in the measured one")
    proveri(settings.konfig(settings.PODRAZUMEVANO).dict() | {"ime": "K10P"} == KONFIGI["K10P"].dict(),
            "the product default is K10P (the default of the caller tool)")


def fajl():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "settings.json")
        n, izvor = settings.procitaj(p)
        proveri(n == settings.PODRAZUMEVANO and izvor == {"put": p, "sha256": None, "podrazumevano": True},
                "no file: the default, the source has no sha256", str((n, izvor)))
        b = b'{"dvizhok": "gemini_live", "model": "models/gemini-4-live"}'
        open(p, "wb").write(b)
        n, izvor = settings.procitaj(p)
        proveri(n["dvizhok"] == "gemini_live" and izvor["sha256"] == hashlib.sha256(b).hexdigest()
                and izvor["podrazumevano"] is False, "the file is read, sha256 is of the file bytes")
        open(p, "wb").write(b'{"dvizhok": "gemini_live"')
        proveri(greska(settings.procitaj, p) == "fajl_neispravan", "broken JSON: refusal fajl_neispravan, not the default")
        open(p, "wb").write(b'{"dvizhok": "grok"}')
        proveri(greska(settings.procitaj, p) == "fajl_neispravan", "engine not in the catalog in the file: refusal fajl_neispravan")
        open(p, "wb").write(b'{"dvizhok": ["kaskada"]}')
        proveri(greska(settings.procitaj, p) == "fajl_neispravan", "engine given as a list in the file: refusal fajl_neispravan",
                str(greska(settings.procitaj, p)))
        # a setting file with mode 000: refusal fajl_nedostupan naming the path in words, so the owner page shows the
        # reason and the call does not start (a raw PermissionError would end as HTTP 500)
        open(p, "wb").write(b'{"dvizhok": "kaskada"}')
        os.chmod(p, 0o000)
        try:
            try:
                settings.procitaj(p)
                g = None
            except settings.Greska as e:
                g = e
            except Exception as e:  # noqa: BLE001
                g = e
        finally:
            os.chmod(p, 0o600)
        proveri(isinstance(g, settings.Greska) and g.kod == "fajl_nedostupan" and p in g.poruka and "chmod 600" in g.poruka,
                "setting file with mode 000: refusal fajl_nedostupan in words with the path, not an exception", repr(g))
        os.environ["SEKRETAR_NASTAVKE"] = p
        proveri(settings.put() == p, "file path from SEKRETAR_NASTAVKE")
        del os.environ["SEKRETAR_NASTAVKE"]
        proveri(settings.put() == settings.PUT, "without SEKRETAR_NASTAVKE: ~/.config/crewzo-receptionist/settings.json")


class Vendor:
    """Fake vendor: path -> (status, json); "spor" paths wait longer than the check deadline. Keeps a request log."""

    def __init__(self):
        self.odgovori: dict[str, tuple[int, dict]] = {}
        self.zahtevi: list[tuple[str, dict]] = []
        app = web.Application()
        self.ws_zatvori: tuple[bool, str] | None = None  # (send setupComplete first, close reason 1011)
        self.ws_setup: list[dict] = []
        app.router.add_get("/ws-gemini", self.ws)
        app.router.add_get("/{put:.*}", self.h)
        app.router.add_post("/{put:.*}", self.h)  # the balance probe (settings._proba)
        self.srv = TestServer(app)
        self.tela: list[tuple[str, dict]] = []

    async def ws(self, req):
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        self.ws_setup.append(await ws.receive_json())
        if self.ws_zatvori is None or self.ws_zatvori[0]:
            await ws.send_bytes(b'{"setupComplete": {}}')
        if self.ws_zatvori:
            await ws.close(code=1011, message=self.ws_zatvori[1].encode())
        else:
            await ws.receive()  # waits for the checker to close
        return ws

    async def h(self, req):
        self.zahtevi.append((req.path, dict(req.headers)))
        if req.method == "POST":
            self.tela.append((req.path, await req.json()))
        if req.path.startswith("/spor"):
            await asyncio.sleep(1)
        kod, telo = self.odgovori.get(req.path, (200, {}))
        return web.json_response(telo, status=kod)

    def url(self, put: str) -> str:
        return str(self.srv.make_url(put))


@contextlib.contextmanager
def podmena(vendor: Vendor, putevi: dict[str, str]):
    """_zahtev and _proba point to the fake vendor: key -> path (the balance probe at <path>/proba); headers, bodies
    and the list check are the same as for the real one."""
    stari, stara_proba, stari_ws = settings._zahtev, settings._proba, settings.GEMINI_WS
    settings.GEMINI_WS = vendor.url("/ws-gemini")

    def z(ime, k, model):
        _, zag, u_listi = stari(ime, k, model)
        return vendor.url(putevi[ime] + (f"/{model}" if model and u_listi is None else "")), zag, u_listi

    def pr(ime, k, model):
        if (p := stara_proba(ime, k, model)) is None:
            return None
        return vendor.url(putevi[ime] + "/proba"), p[1], p[2]
    settings._zahtev, settings._proba = z, pr
    try:
        yield
    finally:
        settings._zahtev, settings._proba, settings.GEMINI_WS = stari, stara_proba, stari_ws


@contextlib.contextmanager
def kljucevi(*bez: str):
    """Keys in the environment (keys.get reads env first); bez lists keys that are absent entirely (empty env, secrets file not visible)."""
    staro = {k: os.environ.get(k) for k in KLJUCEVI + ("SEKRETAR_KLJUCEVI",)}
    with tempfile.TemporaryDirectory() as prazan:
        os.environ["SEKRETAR_KLJUCEVI"] = os.path.join(prazan, "nema")
        for k in KLJUCEVI:
            if k in bez:
                os.environ.pop(k, None)
            else:
                os.environ[k] = "tajna-" + k
        try:
            yield
        finally:
            for k, v in staro.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


PUTEVI = {"ELEVENLABS_API_KEY": "/el", "ANTHROPIC_API_KEY": "/an", "OPENAI_API_KEY": "/oa", "GEMINI_API_KEY": "/ge",
          "GROQ_API_KEY": "/gr"}


async def provera_kljuca():
    v = Vendor()
    await v.srv.start_server()
    import aiohttp
    try:
        with kljucevi("GEMINI_API_KEY"), podmena(v, PUTEVI):
            v.odgovori["/gr"] = (200, {"data": [{"id": "qwen/qwen3.8-27b"}]})
            v.odgovori["/oa/gpt-realtime-2.1"] = (404, {})
            v.odgovori["/an/claude-haiku-5-5"] = (200, {})
            async with aiohttp.ClientSession() as s:
                r = {k: await settings.proveri_kljuc(k, m, s) for k, m in
                     (("ELEVENLABS_API_KEY", None), ("ANTHROPIC_API_KEY", "claude-haiku-5-5"),
                      ("GROQ_API_KEY", "qwen/qwen3.8-27b"), ("OPENAI_API_KEY", "gpt-realtime-2.1"),
                      ("GEMINI_API_KEY", "models/gemini-4-live"))}
                proveri(r["ELEVENLABS_API_KEY"]["ok"] and r["ANTHROPIC_API_KEY"]["ok"] and r["GROQ_API_KEY"]["ok"],
                        "key accepted (200), model present (model card 200, listed by Groq)", str(r))
                proveri(r["OPENAI_API_KEY"]["kod"] == "model_nedostupan" and "has no model gpt-realtime-2.1"
                        in r["OPENAI_API_KEY"]["poruka"], "model card 404: model_nedostupan in words", str(r))
                proveri(r["GEMINI_API_KEY"]["kod"] == "nema_kljuca" and r["GEMINI_API_KEY"]["poruka"]
                        == "No Google Gemini key on the server.", "no key: nema_kljuca, no request to the vendor",
                        str(r["GEMINI_API_KEY"]))
                proveri(not any(p.startswith("/ge") for p, _ in v.zahtevi), "the vendor is not asked without a key")
                # the secrets file is readable by others: no key is taken from it, the owner gets the reason and what to do
                put = os.environ["SEKRETAR_KLJUCEVI"]
                fd = os.open(put, os.O_WRONLY | os.O_CREAT, 0o644)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write("GEMINI_API_KEY=iz-fajla\n")
                os.chmod(put, 0o644)
                x = await settings.proveri_kljuc("GEMINI_API_KEY", "models/gemini-4-live", s)
                proveri(x["kod"] == "kljucevi_prava" and "chmod 600" in x["poruka"] and "iz-fajla" not in x["poruka"]
                        and not any(p.startswith("/ge") for p, _ in v.zahtevi),
                        "secrets file 644: kljucevi_prava in words, the value is not named, the vendor is not asked", str(x))
                os.remove(put)
                v.odgovori["/gr"] = (200, {"data": [{"id": "drugi"}]})
                x = await settings.proveri_kljuc("GROQ_API_KEY", "qwen/qwen3.8-27b", s)
                proveri(x["kod"] == "model_nedostupan", "model missing from the Groq list: model_nedostupan", str(x))
                v.odgovori["/el"] = (401, {})
                x = await settings.proveri_kljuc("ELEVENLABS_API_KEY", None, s)
                proveri(x["kod"] == "kljuc_odbijen" and "HTTP 401" in x["poruka"], "401 - kljuc_odbijen", str(x))
                # Google answers a wrong key with 400 INVALID_ARGUMENT, reason API_KEY_INVALID: this is a key refusal, not
                # "try again later"; a 400 without that reason is still provera_nedostupna
                os.environ["GEMINI_API_KEY"] = "pogresan"
                v.odgovori["/ge/models/gemini-4-live"] = (400, {"error": {
                    "code": 400, "message": "API key not valid. Please pass a valid API key.", "status": "INVALID_ARGUMENT",
                    "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID",
                                 "domain": "googleapis.com"}]}})
                x = await settings.proveri_kljuc("GEMINI_API_KEY", "models/gemini-4-live", s)
                proveri(x["kod"] == "kljuc_odbijen" and x["poruka"] == "Google Gemini does not accept the key (HTTP 400).",
                        "400 API_KEY_INVALID (Google): kljuc_odbijen, not \"try again later\"", str(x))
                v.odgovori["/ge/models/gemini-4-live"] = (400, {"error": {"code": 400, "status": "INVALID_ARGUMENT",
                                                                          "details": [{"reason": "MODEL_INVALID"}]}})
                x = await settings.proveri_kljuc("GEMINI_API_KEY", "models/gemini-4-live", s)
                proveri(x["kod"] == "provera_nedostupna", "400 with another reason: provera_nedostupna", str(x))
                os.environ.pop("GEMINI_API_KEY")
                # a keys file with mode 000: refusal kljucevi_prava in words, not an exception and not HTTP 500
                fd = os.open(put, os.O_WRONLY | os.O_CREAT, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write("GEMINI_API_KEY=iz-fajla\n")
                os.chmod(put, 0o000)
                try:
                    x = await settings.proveri_kljuc("GEMINI_API_KEY", "models/gemini-4-live", s)
                except Exception as e:  # noqa: BLE001
                    x = {"kod": f"EXCEPTION {type(e).__name__}", "poruka": str(e)}
                finally:
                    os.chmod(put, 0o600)
                    os.remove(put)
                proveri(x["kod"] == "kljucevi_prava" and put in x["poruka"] and "chmod 600" in x["poruka"]
                        and "iz-fajla" not in x["poruka"], "keys file 000: kljucevi_prava in words with the path", str(x))
                v.odgovori["/el"] = (500, {})
                x = await settings.proveri_kljuc("ELEVENLABS_API_KEY", None, s)
                proveri(x["kod"] == "provera_nedostupna", "500: provera_nedostupna (not \"accepted\")", str(x))
                v.odgovori["/el"] = (404, {})
                x = await settings.proveri_kljuc("ELEVENLABS_API_KEY", None, s)
                proveri(x["kod"] == "provera_nedostupna", "404 without a model: provera_nedostupna, not model_nedostupan", str(x))
                stari_rok = settings.PROVERA_ROK_S
                settings.PROVERA_ROK_S = 0.2
                try:
                    with podmena(v, {**PUTEVI, "ELEVENLABS_API_KEY": "/spor"}):
                        x = await settings.proveri_kljuc("ELEVENLABS_API_KEY", None, s)
                finally:
                    settings.PROVERA_ROK_S = stari_rok
                proveri(x["kod"] == "provera_nedostupna" and "TimeoutError" in x["poruka"],
                        "vendor silent beyond the deadline: provera_nedostupna", str(x))
                hdr = dict(next(h for p, h in v.zahtevi if p.startswith("/an")))
                proveri(hdr.get("x-api-key") == "tajna-ANTHROPIC_API_KEY" and hdr.get("User-Agent") == "Mozilla/5.0",
                        "the key goes in the vendor header, User-Agent is set")
                proveri(all(r_["poruka"].count("tajna") == 0 for r_ in r.values()), "the key value never appears in the reason")
                await sredstva(v, s)
    finally:
        await v.srv.close()


async def sredstva(v: "Vendor", s):
    """Funds: the free check answers 200 on an account with a zero balance (live call 26.12.2026), so Anthropic, OpenAI
    and Gemini text get one minimal paid request; ElevenLabs reports its remaining characters in the subscription."""
    v.odgovori.update({"/el": (200, {"character_count": 10, "character_limit": 100}), "/an/claude-haiku-5-5": (200, {}),
                       "/an/proba": (200, {}), "/oa/gpt-5.4-mini": (200, {}), "/oa/proba": (200, {}),
                       "/ge/models/gemini-3.5-flash-lite": (200, {}), "/ge/proba": (200, {})})
    os.environ["GEMINI_API_KEY"] = "tajna-GEMINI_API_KEY"
    try:
        v.tela.clear()
        ok = [await settings.proveri_kljuc(k, m, s) for k, m in (
            ("ANTHROPIC_API_KEY", "claude-haiku-5-5"), ("OPENAI_API_KEY", "gpt-5.4-mini"),
            ("GEMINI_API_KEY", "models/gemini-3.5-flash-lite"), ("ELEVENLABS_API_KEY", None))]
        tela = dict(v.tela)
        proveri(all(x["ok"] for x in ok) and tela["/an/proba"]["max_tokens"] == 1 and
                tela["/oa/proba"]["max_completion_tokens"] == 16 and tela["/oa/proba"]["model"] == "gpt-5.4-mini" and
                tela["/ge/proba"]["generationConfig"]["maxOutputTokens"] == 16 and len(tela) == 3,
                "funds: one minimal paid request each for Anthropic, OpenAI, Gemini text; ElevenLabs free",
                f"{ok} {tela}")
        v.tela.clear()
        await settings.proveri_kljuc("OPENAI_API_KEY", "gpt-realtime-2.1", s)
        await settings.proveri_kljuc("GEMINI_API_KEY", "models/gemini-4-live", s)
        proveri(not v.tela, "no paid probe for a realtime model (once per account) or a live Gemini model (session)",
                str(v.tela))
        v.odgovori["/an/proba"] = (400, {"type": "error", "error": {"type": "invalid_request_error", "message":
                                         "Your credit balance is too low to access the Anthropic API."}})
        v.odgovori["/oa/proba"] = (429, {"error": {"code": "insufficient_quota",
                                                   "message": "You exceeded your quota."}})
        v.odgovori["/ge/proba"] = (429, {"error": {"message": "Your prepayment credits are depleted."}})
        v.odgovori["/el"] = (200, {"character_count": 100, "character_limit": 100})
        bez = {k: await settings.proveri_kljuc(k, m, s) for k, m in (
            ("ANTHROPIC_API_KEY", "claude-haiku-5-5"), ("OPENAI_API_KEY", "gpt-5.4-mini"),
            ("GEMINI_API_KEY", "models/gemini-3.5-flash-lite"), ("ELEVENLABS_API_KEY", None))}
        proveri(all(x["kod"] == "nema_sredstava" for x in bez.values()) and bez["ANTHROPIC_API_KEY"]["poruka"] ==
                "The Anthropic account has run out of credits: top up the account or change the key." and
                "characters for this billing period are used up" in bez["ELEVENLABS_API_KEY"]["poruka"] and
                not any("tajna" in x["poruka"] for x in bez.values()),
                "no funds (Anthropic 400 credit balance, OpenAI insufficient_quota, Google credits depleted, "
                "ElevenLabs characters used up): nema_sredstava in words", str(bez))
        v.odgovori["/an/proba"] = (529, {"error": {"type": "overloaded_error"}})
        v.odgovori["/oa/proba"] = (401, {})
        x, y = (await settings.proveri_kljuc("ANTHROPIC_API_KEY", "claude-haiku-5-5", s),
                await settings.proveri_kljuc("OPENAI_API_KEY", "gpt-5.4-mini", s))
        proveri(x["kod"] == "provera_nedostupna" and "balance (HTTP 529)" in x["poruka"]
                and y["kod"] == "kljuc_odbijen",
                "probe overloaded: provera_nedostupna; probe 401: kljuc_odbijen", f"{x} {y}")
    finally:
        os.environ.pop("GEMINI_API_KEY", None)


async def gemini_sesija_i_zamena():
    """An empty Gemini account is visible before the call starts (model card 200, then session closed with 1011), and the key is replaced with one command."""
    v = Vendor()
    await v.srv.start_server()
    import io
    try:
        with tempfile.TemporaryDirectory() as d, kljucevi("GEMINI_API_KEY"), podmena(v, PUTEVI):
            p, n = os.path.join(d, "kljucevi"), os.path.join(d, "novi")
            os.environ["SEKRETAR_KLJUCEVI"] = p
            pre = "# zaglavlje\nGROQ_API_KEY=ostaje\nGEMINI_API_KEY=stari-tajni-1\nOPENAI_API_KEY=i-ovaj\n"
            for put_f, tekst in ((p, pre), (n, "novi-tajni-22\n")):
                open(put_f, "w").write(tekst)
                os.chmod(put_f, 0o600)

            async def cmd(*a):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    kod = await settings._main(["kljuc", "GEMINI_API_KEY", *a])
                return kod, out.getvalue()
            kod, t = await cmd()
            proveri(kod == 0 and len(v.ws_setup) == 1 and v.ws_setup[0]["setup"]["model"] == settings.Konfig.gem_model,
                    "Gemini key: the live model opened a session: working", f"{kod} {t} {v.ws_setup}")
            for setup_pre in (True, False):
                v.ws_zatvori = (setup_pre, "Your prepayment credits are depleted. Please go to AI Studio")
                kod, t = await cmd()
                proveri(kod == 1 and "run out of prepaid credits" in t,
                        f"empty account: refusal in words (setupComplete before close: {setup_pre})", f"{kod} {t}")
            kod, t = await cmd("--novi-iz", n)
            proveri(kod == 1 and "was not replaced" in t and open(p).read() == pre and sorted(os.listdir(d)) == ["kljucevi", "novi"],
                    "unusable new key: the secrets file is untouched", f"{kod} {t}")
            v.ws_zatvori = None
            v.zahtevi.clear()
            kod, t = await cmd("--novi-iz", n)
            posle = open(p).read()
            kopije = [f for f in os.listdir(d) if ".prethodni-" in f]
            proveri(kod == 0 and posle == pre.replace("stari-tajni-1", "novi-tajni-22") and "tajni" not in t,
                    "replacement: only the key line changes, the value is not printed", f"{kod} {t}")
            proveri(len(kopije) == 1 and open(os.path.join(d, kopije[0])).read() == pre
                    and all(os.stat(os.path.join(d, f)).st_mode & 0o777 == 0o600 for f in (kopije[0], "kljucevi"))
                    and settings.keys.get("GEMINI_API_KEY") == "novi-tajni-22",
                    "replacement: the old file is kept, mode 600, the process reads the new key without a restart", str(kopije))
            proveri(all(z.get("x-goog-api-key") == "novi-tajni-22" for _, z in v.zahtevi), "the new key was the one checked")
            os.chmod(n, 0o644)
            kod, t = await cmd("--novi-iz", n)
            proveri(kod == 1 and "chmod 600" in t, "the new key file is readable by others: refusal", f"{kod} {t}")
    finally:
        await v.srv.close()


async def cuvanje_i_dostupnost():
    v = Vendor()
    await v.srv.start_server()
    try:
        with tempfile.TemporaryDirectory() as d, kljucevi("GEMINI_API_KEY"), podmena(v, PUTEVI):
            p = os.path.join(d, "pod", "settings.json")
            v.odgovori["/gr"] = (200, {"data": [{"id": "qwen/qwen3.8-27b"}]})
            n, izvor = await settings.sacuvaj({"dvizhok": "openai_rt", "model": "gpt-realtime-2.1"}, p)
            b = open(p, "rb").read()
            proveri(json.loads(b) == {"dvizhok": "openai_rt", "model": "gpt-realtime-2.1"}
                    and izvor["sha256"] == hashlib.sha256(b).hexdigest(), "value saved, sha256 is of the file bytes")
            proveri(stat.S_IMODE(os.stat(p).st_mode) == 0o600 and stat.S_IMODE(os.stat(os.path.dirname(p)).st_mode) == 0o700,
                    "file 600, directory 700")
            proveri(os.listdir(os.path.dirname(p)) == ["settings.json"], "no temporary file after the write")
            proveri(settings.procitaj(p)[1]["sha256"] == izvor["sha256"], "reading gives the same sha256 as writing")
            pre = len(v.zahtevi)
            try:
                await settings.sacuvaj({"dvizhok": "gemini_live"}, p)
                kod = None
            except settings.Greska as e:
                kod, poruka = e.kod, e.poruka
            proveri(kod == "nema_kljuca" and poruka.startswith("Not saved: No Google Gemini key")
                    and open(p, "rb").read() == b, "an engine without a key is not saved, the file is byte for byte the same",
                    str(kod))
            proveri(len(v.zahtevi) - pre == 1 and not any(z[0].startswith("/an") for z in v.zahtevi[pre:]),
                    "all keys of the engine were checked (ElevenLabs; Gemini without a request; no Anthropic: the "
                    "summary for the person on duty is written by Gemini itself)",
                    str(v.zahtevi[pre:]))
            v.odgovori["/an/claude-haiku-5-5"] = (401, {})
            try:
                await settings.sacuvaj({"dvizhok": "kaskada"}, p)
                kod = None
            except settings.Greska as e:
                kod = e.kod
            proveri(kod == "kljuc_odbijen" and open(p, "rb").read() == b, "vendor refusal: not saved, the file is unchanged")
            del v.odgovori["/an/claude-haiku-5-5"]
            pre = len(v.zahtevi)
            proveri(await _kod(settings.sacuvaj({"dvizhok": "grok"}, p)) == "nepoznat_dvizhok"
                    and len(v.zahtevi) == pre, "an invalid value is rejected before any vendor request")
            dos = {x["dvizhok"]: x for x in await settings.dostupnost(osvezi=True)}
            proveri([m["ok"] for m in dos["openai_rt"]["modeli"]] == [True, True] and dos["kaskada"]["modeli"][0]["ok"]
                    and dos["openai_polu"]["modeli"][0]["ok"], "availability: engines with accepted keys can be selected")
            g = dos["gemini_live"]["modeli"][0]
            proveri(not g["ok"] and g["poruka"] == "No Google Gemini key on the server.",
                    "availability: Gemini without a key cannot be selected, the reason is in words", str(g))
            v.odgovori["/oa/gpt-realtime-2.1"] = (404, {})
            _ostari(settings.KES_MIN_S)  # "check again" after KES_MIN_S sees the new vendor answer
            dos = {x["dvizhok"]: x for x in await settings.dostupnost(osvezi=True)}
            proveri([m["ok"] for m in dos["openai_rt"]["modeli"]] == [True, False],
                    "availability per model: the key has no full Realtime, only that model is unavailable")
            # command: show and change through the same module (the command re-checks, it does not use the page cache)
            _ostari(settings.KES_MIN_S)
            os.environ["SEKRETAR_NASTAVKE"] = p
            try:
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc1 = await settings._main([])
                    rc2 = await settings._main(["dvizhok", "gemini_live"])
                    rc3 = await settings._main(["dvizhok", "openai_polu"])
                proveri(rc1 == 0 and "now: OpenAI Realtime: speech to speech, model gpt-realtime-2.1" in out.getvalue()
                        and any(ln.split()[:3] == ["gemini_live", "models/gemini-4-live", "unavailable:"]
                                and ln.endswith("No Google Gemini key on the server.") for ln in out.getvalue().splitlines()),
                        "command without arguments: current setting and availability", out.getvalue())
                proveri(rc2 == 1 and "No Google Gemini key" in err.getvalue(), "command: refusal gives exit code 1 and a reason",
                        err.getvalue())
                proveri(rc3 == 0 and settings.procitaj(p)[0] == {"dvizhok": "openai_polu", "model": "gpt-realtime-2.1-mini"}
                        and "takes effect from the next call" in out.getvalue(), "command: the change is saved")
            finally:
                del os.environ["SEKRETAR_NASTAVKE"]
    finally:
        await v.srv.close()


def _ostari(s: float):
    """Make the availability cache s seconds older (instead of waiting)."""
    settings._kes["t"] -= s + 0.001


async def kes_dostupnosti():
    """Availability by keys is cached: opening the owner page does not poll the vendors every time, "check again" is
    allowed no more often than KES_MIN_S, and simultaneous openings share one check."""
    v = Vendor()
    await v.srv.start_server()
    settings._kes.update(t=None, kada=None, rez=None)
    try:
        with kljucevi(), podmena(v, PUTEVI):
            v.odgovori["/gr"] = (200, {"data": [{"id": "qwen/qwen3.8-27b"}]})  # all keys accepted: the cache lives KES_S
            proveri(settings.provereno() is None, "before the first check there is no check time")
            a, b = await asyncio.gather(settings.dostupnost(), settings.dostupnost())
            n = len(v.zahtevi)
            proveri(n > 0 and a is b and isinstance(settings.provereno(), float),
                    "two simultaneous openings share one key check, the check time is set", f"requests {n}")
            await settings.dostupnost()
            await settings.dostupnost(osvezi=True)
            proveri(len(v.zahtevi) == n, "reopening and an immediate \"check again\" are served from the cache, no vendor request",
                    f"{len(v.zahtevi) - n}")
            _ostari(settings.KES_MIN_S)
            await settings.dostupnost()
            proveri(len(v.zahtevi) == n, "cache younger than KES_S: opening makes no requests")
            await settings.dostupnost(osvezi=True)
            proveri(len(v.zahtevi) == 2 * n, "\"check again\" after KES_MIN_S: the keys are checked again")
            _ostari(settings.KES_S)
            await settings.dostupnost()
            proveri(len(v.zahtevi) == 3 * n, "cache older than KES_S: opening checks the keys again")
            # a refusal in the cache lives KES_MIN_S: once the key is restored the next page opening sees it
            v.odgovori["/an/claude-haiku-5-5"] = (401, {})
            _ostari(settings.KES_MIN_S)
            dos = {x["dvizhok"]: x for x in await settings.dostupnost(osvezi=True)}
            pre = len(v.zahtevi)
            proveri(not dos["kaskada"]["modeli"][0]["ok"], "Anthropic key revoked: the cascade is unavailable", str(dos["kaskada"]))
            await settings.dostupnost()
            proveri(len(v.zahtevi) == pre, "refusal in a cache younger than KES_MIN_S: opening makes no requests (no vendor polling)")
            del v.odgovori["/an/claude-haiku-5-5"]  # the key is restored
            _ostari(settings.KES_MIN_S)
            dos = {x["dvizhok"]: x for x in await settings.dostupnost()}
            proveri(len(v.zahtevi) > pre and dos["kaskada"]["modeli"][0]["ok"],
                    "refusal in a cache older than KES_MIN_S: opening the page re-checks, the key is restored so the cascade "
                    "is available (it must not stay unavailable until KES_S, 10 minutes)", f"{len(v.zahtevi) - pre} {dos['kaskada']}")
            pre = len(v.zahtevi)
            _ostari(settings.KES_MIN_S)
            await settings.dostupnost()
            proveri(len(v.zahtevi) == pre, "all keys accepted: the cache lives KES_S again, opening makes no requests")
    finally:
        await v.srv.close()


async def atomarnost():
    """A failure in the middle of a write (fsync of the temporary file) leaves the old file byte for byte and no
    temporary file (writing straight into the target file would fail this test)."""
    v = Vendor()
    await v.srv.start_server()
    stari = os.fsync

    def pukni(fd):
        raise OSError(28, "No space left on device")
    try:
        with tempfile.TemporaryDirectory() as d, kljucevi(), podmena(v, PUTEVI):
            p = os.path.join(d, "settings.json")
            v.odgovori["/gr"] = (200, {"data": [{"id": "qwen/qwen3.8-27b"}]})
            await settings.sacuvaj({"dvizhok": "kaskada"}, p)
            b = open(p, "rb").read()
            os.fsync = pukni
            try:
                await settings.sacuvaj({"dvizhok": "openai_rt", "model": "gpt-realtime-2.1"}, p)
                greska = None
            except settings.Greska as e:
                greska = e
            finally:
                os.fsync = stari
            # a write failure is a setting refusal in words (owner page: 400 with the reason, not HTTP 500)
            proveri(greska is not None and greska.kod == "fajl_nedostupan" and "No space left on device" in greska.poruka,
                    "a write failure reaches the caller as a refusal in words (no silent success, no HTTP 500)",
                    repr(greska and greska.poruka))
            posle = open(p, "rb").read() if os.path.exists(p) else None
            proveri(posle == b, "failure mid-write: the old file is byte for byte intact",
                    "no file" if posle is None else posle[:80].decode("utf-8", "replace"))
            proveri(os.listdir(d) == ["settings.json"], "failure mid-write: no temporary file", str(os.listdir(d)))
    finally:
        os.fsync = stari
        await v.srv.close()


async def _kod(korutina) -> str | None:
    try:
        await korutina
    except settings.Greska as e:
        return e.kod
    return None


def agent_snimak():
    """Agent: the call engine comes from the setting in the start message (the same settings.konfig), otherwise from the
    configuration name; the engine snapshot for spreman is the configuration plus the source of the setting."""
    from receptionist import agent
    with kljucevi():
        izvor = {"vrednost": {"dvizhok": "gemini_live", "model": "models/gemini-4-live"}, "put": "/x/settings.json",
                 "sha256": "ab" * 32, "podrazumevano": False}
        p = agent.Poziv(None, {"nastavke": izvor, "konfig": "K10P"})
        s = p.snimak_dvizhka()
        proveri(p.k.dvizhok == "gemini_live" and type(p.dvizhok).__name__ == "GeminiLive"
                and s == {"konfig": p.k.dict(), "nastavke": izvor},
                "agent: the setting wins over the configuration name, the snapshot carries the configuration and the source sha256", str(s)[:200])
        p = agent.Poziv(None, {"konfig": "K9PO"})
        proveri(p.k is KONFIGI["K9PO"] and p.snimak_dvizhka() == {"konfig": KONFIGI["K9PO"].dict()},
                "agent: without a setting the configuration by name is used (test rig), the snapshot has no source")
        try:
            agent.Poziv(None, {"nastavke": {"vrednost": {"dvizhok": "grok"}}})
            ok = False
        except settings.Greska as e:
            ok = e.kod == "nepoznat_dvizhok"
        proveri(ok, "agent: an invalid setting in the start message refuses the call, no silent default")


async def main():
    vrednost()
    konfiguracija()
    fajl()
    await provera_kljuca()
    await gemini_sesija_i_zamena()
    await cuvanje_i_dostupnost()
    await kes_dostupnosti()
    await atomarnost()
    agent_snimak()
    print(f"\nfailures: {len(greske)}")
    sys.exit(1 if greske else 0)


if __name__ == "__main__":
    asyncio.run(main())
