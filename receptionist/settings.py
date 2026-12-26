"""Deployment settings: the voice engine of a call and its model.

One logic for everyone: the owner's settings page (`assets/settings.html`, served by `web_phone.py` at /nastavke and
protected by the owner secret SEKRETAR_NASTAVKE_KLJUC, not by the call secret), the command line and the agent all take
validation, configuration assembly and writing from here. The file `~/.config/crewzo-receptionist/settings.json`
(another path: SEKRETAR_NASTAVKE) holds `{"dvizhok": <name>, "model": <model>}`; without a file the product default
applies (cascade, as K10P). The bridge reads the file at the start of EVERY call: an edit in the middle of a call does
not change the running call, the next call runs on the new engine; an explicit `--konfig` of the bridge
(`./run_web_phone.sh <configuration>`) wins over the file. The snapshot of the call engine is the agent event
`spreman` (the whole configuration and the source: file path and sha256 of its bytes).

Availability of the variants per keys (`dostupnost`) is cached for KES_S: opening the page does not poll the vendors
every time; "check again" (osvezi) is allowed no more often than KES_MIN_S; a result with a refusal lives only
KES_MIN_S (once the key is restored, the next page open sees it). Saving checks the value (engine and model from the
list, the configuration can be built) and the vendor keys of the engine: a free request (a model list or model card, the
ElevenLabs subscription with its remaining characters), then, for Anthropic, OpenAI and Gemini text, one minimal paid
request (a fraction of a cent) because only it shows an account without funds: no key, a vendor refusal, a model that
the key does not have, no funds, or a check that could not be done all give a refusal with a reason in words, and the
file stays unchanged. The write is atomic
(temporary file in the same directory, fsync, chmod 600, os.replace). Key values are never printed.

Command:
  .venv/bin/python -m receptionist.settings                          # current setting and what the keys allow
  .venv/bin/python -m receptionist.settings dvizhok gemini_live [--model models/gemini-4-live]
"""
import argparse
import asyncio
import dataclasses
import hashlib
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass

import aiohttp

from . import fast_model, gemini_live, keys, sazetak
from .config import GEMINI_LIVE, KASKADA, KONFIGI, OPENAI_POLU, OPENAI_RT, Konfig

PUT = os.path.join(os.path.expanduser("~"), ".config", "crewzo-receptionist", "settings.json")
PROVERA_ROK_S = 10.0  # deadline of a vendor key check: longer means "could not check", and saving is refused
KES_S = 600.0  # availability per keys lives 10 minutes: keys change rarely, and saving re-checks its own engine anyway
KES_MIN_S = 10.0  # "check again" no more often than this: repeated clicks must not turn into vendor polling
_kes: dict = {"t": None, "kada": None, "rez": None}  # monotonic time, human time (unix), result
# (event loop, lock): an asyncio.Lock is bound to its loop; tests and the command create their own
_brava_petlje: list = [None, None]


def _brava() -> asyncio.Lock:
    """Lock for availability checks of the current event loop; a new loop gets a new lock (compared by identity, not by
    id: the id of a dead loop can be reused by a new one)."""
    petlja = asyncio.get_running_loop()
    if _brava_petlje[0] is not petlja:
        _brava_petlje[:] = [petlja, asyncio.Lock()]
    return _brava_petlje[1]

# keys that a call uses on any engine: Scribe recognition (agent._novi_stt) and our ElevenLabs voice (cached phrases,
# the s2s fallback voice engine.nas_glas) need ELEVENLABS; the short summary for the on-duty person at transfer
# (agent.py, PREBACI) needs the Anthropic brain of the same model k.model
OPSTI = (("ELEVENLABS_API_KEY", None),)


@dataclass(frozen=True)
class Varijanta:
    dvizhok: str
    naziv: str          # human-readable name (page, command)
    osnova: str         # bench configuration on top of which the model is set (measured on the test rig)
    polje: str          # the Konfig field that holds the engine model
    modeli: tuple[str, ...]  # models measured on the test rig for this engine (README, "Voice engine")
    # (key, model to check; "*" is the settings model, None means no model)
    kljucevi: tuple[tuple[str, str | None], ...]


_K10P, _BRZA = KONFIGI["K10P"], fast_model.MODELI[KONFIGI["K10P"].brza_model]
VARIJANTE: dict[str, Varijanta] = {v.dvizhok: v for v in (
    Varijanta(KASKADA, "Cascade: ElevenLabs hearing and voice, Claude brain", "K10P", "model", (_K10P.model,),
              OPSTI + (("ANTHROPIC_API_KEY", "*"), (_BRZA[3], _BRZA[2]))),
    # the summary for the person on duty is written by the engine's own vendor (sazetak.py): its text model is checked
    # with the engine model, and the cascade's Anthropic key is not needed
    Varijanta(OPENAI_RT, "OpenAI Realtime: speech to speech", "K9PO", "rt_model",
              (KONFIGI["K9PO"].rt_model, KONFIGI["K9PO2"].rt_model),
              OPSTI + (("OPENAI_API_KEY", "*"), ("OPENAI_API_KEY", sazetak.OPENAI_MODEL))),
    Varijanta(OPENAI_POLU, "OpenAI half: OpenAI hearing and brain, ElevenLabs voice", "K9PH", "rt_model",
              (KONFIGI["K9PH"].rt_model,),
              OPSTI + (("OPENAI_API_KEY", "*"), ("OPENAI_API_KEY", sazetak.OPENAI_MODEL))),
    Varijanta(GEMINI_LIVE, "Gemini Live: speech to speech", "K9PG", "gem_model", (KONFIGI["K9PG"].gem_model,),
              OPSTI + (("GEMINI_API_KEY", "*"), ("GEMINI_API_KEY", sazetak.GEMINI_MODEL))),
)}
PODRAZUMEVANO = {"dvizhok": KASKADA, "model": VARIJANTE[KASKADA].modeli[0]}

VENDOR = {"ELEVENLABS_API_KEY": "ElevenLabs", "ANTHROPIC_API_KEY": "Anthropic", "OPENAI_API_KEY": "OpenAI",
          "GEMINI_API_KEY": "Google Gemini", "GROQ_API_KEY": "Groq"}


class Greska(Exception):
    """A settings refusal: kod is for the log and tests, poruka is the reason in words for a person."""

    def __init__(self, kod: str, poruka: str):
        super().__init__(poruka)
        self.kod, self.poruka = kod, poruka


def put() -> str:
    return os.environ.get("SEKRETAR_NASTAVKE") or PUT


def proveri_vrednost(d) -> dict:
    """A setting value from the list: {"dvizhok", "model"} and nothing else; an unset model means the first model of the
    engine."""
    if not isinstance(d, dict):
        raise Greska("nije_objekat", "The setting must be an object with the fields \"dvizhok\" and \"model\".")
    lisnje = set(d) - {"dvizhok", "model"}
    if lisnje:
        raise Greska("nepoznato_polje", f"Unknown setting fields: {', '.join(sorted(lisnje))}.")
    if not isinstance(d.get("dvizhok"), str) or not isinstance(d.get("model", ""), (str, type(None))):
        # a list or an object instead of a string: refuse in words, not with a TypeError (an HTTP 500 for the owner, a
        # dropped call)
        raise Greska("nije_tekst", "The engine and model of the setting must be strings.")
    v = VARIJANTE.get(d.get("dvizhok"))
    if v is None:
        raise Greska("nepoznat_dvizhok", f"Unknown engine '{d.get('dvizhok')}'. Available: {', '.join(VARIJANTE)}.")
    model = d.get("model") or v.modeli[0]
    if model not in v.modeli:
        raise Greska("nepoznat_model", f"Model \"{model}\" of engine \"{v.naziv}\" has not been verified. Allowed: "
                     f"{', '.join(v.modeli)}.")
    return {"dvizhok": v.dvizhok, "model": model}


def konfig(n: dict) -> Konfig:
    """Call configuration for a setting: the bench configuration of the engine with the model of the setting
    (dataclasses.replace validates it with the same Konfig.__post_init__ as the bench)."""
    n = proveri_vrednost(n)
    v = VARIJANTE[n["dvizhok"]]
    return dataclasses.replace(KONFIGI[v.osnova], ime=f"nastavke:{v.dvizhok}", **{v.polje: n["model"]})


def procitaj(p: str | None = None) -> tuple[dict, dict]:
    """(setting, source). No file means the product default, and the source has no sha256. A file that cannot be parsed
    or a value not from the list raises Greska: a call does not start on an unintelligible setting (no silent
    degradation)."""
    p = p or put()
    try:
        with open(p, "rb") as f:
            b = f.read()
    except FileNotFoundError:
        return dict(PODRAZUMEVANO), {"put": p, "sha256": None, "podrazumevano": True}
    except OSError as e:  # mode 000, foreign file, directory: the owner gets a reason in words, not an HTTP 500
        raise Greska("fajl_nedostupan", f"Settings file {p} cannot be read ({type(e).__name__}: {e.strerror or e}): "
                     f"the server needs read permission (chmod 600 by the server owner) or save the setting again."
                     ) from None
    try:
        d = json.loads(b.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise Greska("fajl_neispravan", f"Settings file {p} is not readable ({type(e).__name__}): save the setting again.")
    try:
        n = proveri_vrednost(d)
    except Greska as e:
        raise Greska("fajl_neispravan", f"Settings file {p}: {e.poruka} Save the setting again.")
    return n, {"put": p, "sha256": hashlib.sha256(b).hexdigest(), "podrazumevano": False}


def _zahtev(ime: str, k: str, model: str | None) -> tuple[str, dict, str | None]:
    """(url, headers, model id that must be in the model list, or None to look only at the response code).
    Read only: model lists and cards, the subscription; nothing is spent (the balance is _proba)."""
    if ime == "ELEVENLABS_API_KEY":
        return "https://api.elevenlabs.io/v1/user/subscription", {"xi-api-key": k}, None
    if ime == "ANTHROPIC_API_KEY":
        return (f"https://api.anthropic.com/v1/models/{model}" if model else "https://api.anthropic.com/v1/models",
                {"x-api-key": k, "anthropic-version": "2023-06-01"}, None)
    if ime == "OPENAI_API_KEY":
        return (f"https://api.openai.com/v1/models/{model}" if model else "https://api.openai.com/v1/models",
                {"Authorization": f"Bearer {k}"}, None)
    if ime == "GEMINI_API_KEY":
        return (f"https://generativelanguage.googleapis.com/v1beta/{model}" if model else
                "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1", {"x-goog-api-key": k}, None)
    if ime == "GROQ_API_KEY":  # Groq model ids contain "/" ("qwen/..."), so check against the list
        return "https://api.groq.com/openai/v1/models", {"Authorization": f"Bearer {k}"}, model
    raise ValueError(f"nepoznat kljuc {ime}")


PROBA_TEKST = "OK"


def _proba(ime: str, k: str, model: str | None) -> tuple[str, dict, dict] | None:
    """(url, headers, json) of the smallest paid request (a one-word prompt, at most 16 tokens out, a fraction of a
    cent) that only an account with funds answers, or None where the free check already says it. A model list or card
    answers 200 on an account with a zero balance: on the live call of 26.12.2026 the check said "the key works" and
    the first Anthropic request of the call got 400 "Your credit balance is too low". ElevenLabs reports its remaining
    characters for free (the subscription), a live Gemini model is opened as a session (_gemini_otvara)."""
    if ime == "ANTHROPIC_API_KEY" and model:
        return ("https://api.anthropic.com/v1/messages", {"x-api-key": k, "anthropic-version": "2023-06-01"},
                {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": PROBA_TEKST}]})
    if ime == "OPENAI_API_KEY" and model == sazetak.OPENAI_MODEL:
        # once per account: the realtime models share its balance; 1 token out is refused as "limit reached", 16 is not
        return (sazetak.OPENAI_URL, {"Authorization": f"Bearer {k}"},
                {"model": model, "max_completion_tokens": 16, "reasoning_effort": "none",
                 "messages": [{"role": "user", "content": PROBA_TEKST}]})
    if ime == "GEMINI_API_KEY" and model and "live" not in model:
        return (sazetak.GEMINI_URL.format(model=model), {"x-goog-api-key": k},
                {"contents": [{"role": "user", "parts": [{"text": PROBA_TEKST}]}],
                 "generationConfig": {"maxOutputTokens": 16}})
    return None


def _bez_sredstava(telo) -> bool:
    """The vendor's words for an account without funds: Anthropic "credit balance is too low" (seen live), OpenAI
    insufficient_quota, Google "credits are depleted" (seen on the live Gemini session)."""
    t = json.dumps(telo).lower() if not isinstance(telo, str) else telo.lower()
    return "credit balance" in t or "insufficient_quota" in t or "credits are depleted" in t


async def _kljuc_nevazeci(odg: aiohttp.ClientResponse) -> bool:
    """A 400 response is a key refusal, not a temporary failure: for a wrong key Google answers 400 INVALID_ARGUMENT
    with error.details[].reason = "API_KEY_INVALID" (seen on /v1beta/models). Treating it as a transient error would
    tell the owner "try again later" for a wrong Gemini key."""
    try:
        telo = await odg.json(content_type=None)
    except (ValueError, aiohttp.ClientError):
        return False
    err = telo.get("error") if isinstance(telo, dict) else None
    detalji = err.get("details") if isinstance(err, dict) else None
    return isinstance(detalji, list) and any(isinstance(d, dict) and d.get("reason") == "API_KEY_INVALID" for d in detalji)


async def _gemini_otvara(k: str, model: str, sesija: aiohttp.ClientSession) -> tuple[str, str] | None:
    """A live Gemini model opens a session: None or (code, reason). No audio is sent, so nothing is spent. The model
    card answers 200 even on an empty account (the page said "allowed" while sessions were closed with 1011)."""
    setup = {"setup": {"model": model, "generationConfig": {"responseModalities": ["AUDIO"]}}}
    async with sesija.ws_connect(GEMINI_WS, headers={"x-goog-api-key": k}) as ws:
        await ws.send_json(setup)
        spreman = False
        while True:
            try:  # one more second after setupComplete: an account refusal may follow
                m = await ws.receive(timeout=1.0 if spreman else PROVERA_ROK_S)
            except asyncio.TimeoutError:
                return None if spreman else ("provera_nedostupna",
                                             "Gemini did not confirm the session, try again later.")
            if m.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                spreman = spreman or "setupComplete" in json.loads(m.data)
                continue
            razlog = str(m.extra or "") if m.type == aiohttp.WSMsgType.CLOSE else ""
            if "credits are depleted" in razlog:
                return "nema_sredstava", "The Gemini account has run out of prepaid credits: top up the account or change the key."
            return "sesija_odbijena", f"Gemini does not open a session: {keys.skrij(razlog) or 'no reason given'}"[:300]


async def proveri_kljuc(ime: str, model: str | None, sesija: aiohttp.ClientSession) -> dict:
    """{"kljuc", "model", "ok", "kod", "poruka"}: the key is set, the vendor accepts it, has the model and the account
    has funds. The funds take one minimal paid request for Anthropic, OpenAI and Gemini text (_proba); the result is
    cached (dostupnost), so a page open does not repeat it."""
    r = {"kljuc": ime, "model": model}
    vendor = VENDOR.get(ime, ime)
    try:
        k = keys.get(ime)
    # other users can read the secrets file: keys are not taken from it, the owner gets the reason and the fix
    except keys.LosaPrava as e:
        return {**r, "ok": False, "kod": "kljucevi_prava", "poruka": f"Key {vendor} was not used: {e}."}
    except keys.NemaKljuca:  # neither in the environment nor in the secrets file
        return {**r, "ok": False, "kod": "nema_kljuca", "poruka": f"No {vendor} key on the server."}
    url, zag, u_listi = _zahtev(ime, k, model)
    try:
        async with sesija.get(url, headers={**zag, "User-Agent": "Mozilla/5.0"},
                              timeout=aiohttp.ClientTimeout(total=PROVERA_ROK_S)) as odg:
            if odg.status in (401, 403) or (odg.status == 400 and await _kljuc_nevazeci(odg)):
                return {**r, "ok": False, "kod": "kljuc_odbijen", "poruka": f"{vendor} does not accept the key (HTTP {odg.status})."}
            if odg.status == 404 and model:
                return {**r, "ok": False, "kod": "model_nedostupan", "poruka": f"The {vendor} key has no model {model}."}
            if odg.status != 200:
                return {**r, "ok": False, "kod": "provera_nedostupna",
                        "poruka": f"Could not check the {vendor} key (HTTP {odg.status}), try again later."}
            telo = await odg.json(content_type=None)
            if u_listi and u_listi not in {m.get("id") for m in telo.get("data", [])}:
                return {**r, "ok": False, "kod": "model_nedostupan", "poruka": f"The {vendor} key has no model {u_listi}."}
            if ime == "ELEVENLABS_API_KEY" and isinstance(telo, dict) and \
                    (telo.get("character_count") or 0) >= (telo.get("character_limit") or float("inf")):
                return {**r, "ok": False, "kod": "nema_sredstava",
                        "poruka": "ElevenLabs characters for this billing period are used up: upgrade the plan, wait "
                                  "for the next period or change the key."}
        if (proba := _proba(ime, k, model)) is not None:
            url, zag, telo = proba
            async with sesija.post(url, headers={**zag, "User-Agent": "Mozilla/5.0"}, json=telo,
                                   timeout=aiohttp.ClientTimeout(total=PROVERA_ROK_S)) as odg:
                if odg.status != 200:
                    odgovor = await odg.text()
                    if _bez_sredstava(odgovor):
                        return {**r, "ok": False, "kod": "nema_sredstava",
                                "poruka": f"The {vendor} account has run out of credits: top up the account or change "
                                          f"the key."}
                    if odg.status in (401, 403):
                        return {**r, "ok": False, "kod": "kljuc_odbijen",
                                "poruka": f"{vendor} does not accept the key (HTTP {odg.status})."}
                    return {**r, "ok": False, "kod": "provera_nedostupna",
                            "poruka": f"Could not check the {vendor} balance (HTTP {odg.status}), try again later."}
        if ime == "GEMINI_API_KEY" and model and "live" in model and (los := await _gemini_otvara(k, model, sesija)):
            return {**r, "ok": False, "kod": los[0], "poruka": los[1]}
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
        return {**r, "ok": False, "kod": "provera_nedostupna",
                "poruka": f"Could not check the {vendor} key ({type(e).__name__}), try again later."}
    return {**r, "ok": True, "kod": "ok", "poruka": ""}


def _potrebno(dvizhok: str, model: str) -> list[tuple[str, str | None]]:
    return [(k, model if m == "*" else m) for k, m in VARIJANTE[dvizhok].kljucevi]


async def _proveri_sve(parovi, sesija=None) -> dict:
    parovi = list(dict.fromkeys(parovi))
    vlasna = sesija is None
    sesija = sesija or aiohttp.ClientSession()
    try:
        rez = await asyncio.gather(*(proveri_kljuc(k, m, sesija) for k, m in parovi))
    finally:
        if vlasna:
            await sesija.close()
    return dict(zip(parovi, rez))


async def dostupnost(sesija: aiohttp.ClientSession | None = None, osvezi: bool = False) -> list[dict]:
    """Every engine and each of its models: whether it can be chosen (all keys of the engine are verified) and, if not,
    why, in words. The result comes from the cache while it is younger than KES_S (with osvezi, or when the result
    contains a refusal, younger than KES_MIN_S: a restored or fixed key is seen at once by the next page open instead
    of after 10 minutes); checks run one at a time (_brava)."""
    async with _brava():
        star = None if _kes["t"] is None else time.monotonic() - _kes["t"]
        if star is not None and star < (KES_MIN_S if osvezi or _ima_otkaz(_kes["rez"]) else KES_S):
            return _kes["rez"]
        rez = await _dostupnost(sesija)
        _kes.update(t=time.monotonic(), kada=time.time(), rez=rez)
        return rez


def _ima_otkaz(rez: list[dict] | None) -> bool:
    """The availability result contains a model that cannot be chosen (no key, a vendor refusal, a failed check)."""
    return any(not m["ok"] for v in rez or [] for m in v["modeli"])


def ponisti_proveru():
    """The key check result is stale (a call did not start because of a vendor refusal): the next availability request
    re-checks the keys instead of returning a cache in which the key is still "accepted"."""
    _kes["t"] = None


def provereno() -> float | None:
    """When (unix time) the keys whose result is in the availability cache were checked; None means not checked yet."""
    return _kes["kada"]


async def _dostupnost(sesija: aiohttp.ClientSession | None) -> list[dict]:
    parovi = [p for v in VARIJANTE.values() for m in v.modeli for p in _potrebno(v.dvizhok, m)]
    rez = await _proveri_sve(parovi, sesija)
    out = []
    for v in VARIJANTE.values():
        modeli = []
        for m in v.modeli:
            los = [rez[p] for p in _potrebno(v.dvizhok, m) if not rez[p]["ok"]]
            modeli.append({"model": m, "ok": not los, "poruka": " ".join(dict.fromkeys(x["poruka"] for x in los))})
        out.append({"dvizhok": v.dvizhok, "naziv": v.naziv, "modeli": modeli})
    return out


async def sacuvaj(d, p: str | None = None, sesija: aiohttp.ClientSession | None = None) -> tuple[dict, dict]:
    """Validate the value, the configuration and the engine keys, then write atomically; any refusal is a Greska and the
    file stays as it was."""
    n = proveri_vrednost(d)
    konfig(n)
    rez = await _proveri_sve(_potrebno(n["dvizhok"], n["model"]), sesija)
    los = [x for x in rez.values() if not x["ok"]]
    if los:
        raise Greska(los[0]["kod"], "Not saved: " + " ".join(dict.fromkeys(x["poruka"] for x in los)))
    p = p or put()
    return n, _zapisi(p, n)


def _zapisi(p: str, n: dict) -> dict:
    """Atomic write of the setting: temporary file in the same directory, fsync, chmod 600, os.replace. -> source."""
    b = (json.dumps(n, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
    try:
        os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".nastavke.", suffix=".tmp")
    except OSError as e:  # settings directory is not writable: refuse in words, the file stays as it was
        raise Greska("fajl_nedostupan", f"Not saved: directory {os.path.dirname(p)} is not writable "
                     f"({type(e).__name__}: {e.strerror or e}).") from None
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(b)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except BaseException as e:
        if os.path.exists(tmp):
            os.unlink(tmp)
        if isinstance(e, OSError):  # the write failed (disk, permissions): refuse in words, the file stays as it was
            raise Greska("fajl_nedostupan", f"Not saved: file {p} was not written "
                         f"({type(e).__name__}: {e.strerror or e}).") from None
        raise
    return {"put": p, "sha256": hashlib.sha256(b).hexdigest(), "podrazumevano": False}


GEMINI_WS = gemini_live.URL


def opis(n: dict) -> str:
    return f"{VARIJANTE[n['dvizhok']].naziv}, model {n['model']}"


def opis_konfiga(k: Konfig) -> str:
    """Engine and model of a bench configuration in words (an explicit --konfig of the bridge: what really runs in
    calls)."""
    v = VARIJANTE[k.dvizhok]
    return f"{v.naziv}, model {getattr(k, v.polje)}"


async def _kljuc(ime: str, novi_iz: str | None) -> int:
    """The key is accepted and the live Gemini models open a session: exit code 0; otherwise the reason in words and
    code 1. A new key is checked before the replacement: an unusable key leaves the secrets file unchanged."""
    iz_okruzenja = bool(os.environ.get(ime))
    if novi_iz:
        if iz_okruzenja:
            raise Greska("kljuc_okruzenje", f"{ime} is set in the environment: it wins over the file, so replacing "
                         f"it in the file has no effect.")
        try:
            if os.stat(novi_iz).st_mode & 0o077:
                raise Greska("kljucevi_prava", f"File {novi_iz} is readable by others: chmod 600.")
            novi = open(novi_iz, encoding="utf-8").read().strip().removeprefix(f"{ime}=").strip()
        except OSError as e:
            raise Greska("nema_kljuca", f"The new key could not be read: {type(e).__name__}.") from e
        if len(novi.split()) != 1:
            raise Greska("nema_kljuca", "The new key file must contain exactly one value.")
        os.environ[ime] = novi
    modeli = (Konfig.gem_model,) if ime == "GEMINI_API_KEY" else (None,)
    try:
        rez = await _proveri_sve([(ime, m) for m in modeli])
    finally:
        if novi_iz:
            del os.environ[ime]
    if los := [r["poruka"] for r in rez.values() if not r["ok"]]:
        raise Greska("kljuc_odbijen", " ".join(dict.fromkeys(los)) + (" The key was not replaced." if novi_iz else ""))
    if novi_iz:
        try:
            kopija = keys.zameni(ime, novi)
        except (keys.NemaKljuca, OSError) as e:
            raise Greska("kljuc_nije_zamenjen", f"Key not replaced: {keys.skrij(str(e))}") from e
        print(f"{ime}: the new key was checked and written, previous file: {kopija}")
    else:
        print(f"{ime}: the key works")
    return 0


async def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m receptionist.settings", description=__doc__.split("\n\n")[0])
    pod = ap.add_subparsers(dest="cmd")
    dv = pod.add_parser("dvizhok", help="change the voice engine of calls")
    dv.add_argument("ime", choices=list(VARIJANTE))
    dv.add_argument("--model")
    kl = pod.add_parser("kljuc", help="check a vendor key; with --novi-iz, check a new one and replace it "
                                      "(the value is never printed)")
    kl.add_argument("ime", choices=keys.IMENA)
    kl.add_argument("--novi-iz", metavar="FAJL", help="file (mode 600) holding the new key value")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "kljuc":
            return await _kljuc(a.ime, a.novi_iz)
        if a.cmd == "dvizhok":
            n, izvor = await sacuvaj({"dvizhok": a.ime, **({"model": a.model} if a.model else {})})
            print(f"saved: {opis(n)} ({izvor['put']}, sha256 {izvor['sha256'][:12]}); takes effect from the next call")
            return 0
        n, izvor = procitaj()
        print(f"now: {opis(n)} ({'default, no file' if izvor['podrazumevano'] else izvor['put']})")
        for v in await dostupnost(osvezi=True):
            for m in v["modeli"]:
                print(f"  {v['dvizhok']:12} {m['model']:24} {'available' if m['ok'] else 'unavailable: ' + m['poruka']}")
        return 0
    except Greska as e:
        print(e.poruka, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
