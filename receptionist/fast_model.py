"""Fast model of the two-model reply: "VRSTA|TEMA" for the caller's utterance within a deadline, otherwise nothing.

Candidates and parameters follow the measurement of the first stage: Groq qwen/qwen3.8-27b without reasoning (time to a
ready phrase p50 189 ms / p90 386 ms over 19 turns on the free tier) and Haiku 5.5 as the control (498 / 599 ms over
60). One httpx client per call: the connection is warmed before the first turn (warm), otherwise the first turn pays the
TLS handshake. The model answers with one line; the stream is read up to a line break or its end. Keys: GROQ_API_KEY and
the Anthropic key come from receptionist.keys (environment or the bench secrets file); values are never printed.

Fallback (REZERVA): free Groq allows 100 requests per day per model (x-ratelimit-* headers; measured: qwen exhausted,
429 with retry-after 864 s; in a live K10 run 429 came on 4 of 8 turns). A model that answers 429 or 5xx leaves the
rotation until retry-after (otherwise for 60 s), and the same turn immediately asks the next one: qwen -> gpt-oss-20b
(Groq, its own daily count; measured on 6 utterances: kinds correct, 145-442 ms) -> Haiku 5.5 (paid, no daily limit).
Warm-up is GET /models: the connection is warmed without spending the model's daily request count.
"""
import asyncio
import json
import time
from dataclasses import dataclass

import httpx

from . import keys, first_phrase

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"

# ime -> (API kind, url, model, key, request parameters, turn deadline in ms). The deadline is slightly above the
# measured p90 "time to a ready phrase": Groq 386, Haiku 599 (Haiku with a 400 ms deadline missed it 5 times out of 5)
MODELI = {
    "groq_qwen27": ("oai", GROQ_URL, "qwen/qwen3.8-27b", "GROQ_API_KEY", {"max_tokens": 40, "reasoning_effort": "none"}, 400),
    "haiku55": ("anthropic", ANTHROPIC_URL, "claude-haiku-5-5", "ANTHROPIC_API_KEY",
                {"max_tokens": 20, "thinking": {"type": "disabled"}}, 700),
    # reasoning cannot be switched off for gpt-oss: use low and leave a token budget for it; the deadline is above the
    # worst of 6 measurements (442 ms)
    "groq_oss20": ("oai", GROQ_URL, "openai/gpt-oss-20b", "GROQ_API_KEY", {"max_tokens": 200, "reasoning_effort": "low"},
                   500),
}
REZERVA = {"groq_qwen27": ["groq_oss20", "haiku55"], "groq_oss20": ["haiku55"]}
PAUZA_S = 60.0  # time out of rotation after 429/5xx without retry-after


@dataclass
class Rezultat:
    sirovo: str | None      # "VRSTA|TEMA" or None (deadline, error)
    prvi_ms: float | None   # from the request to the first non-empty text
    kraj_ms: float          # from the request to the end of the line or an error
    # "", "rok", "http:<code>", "veza:<class>", "sve_van_reda"; with fallback: the errors of the rotation joined by ;
    greska: str = ""
    model: str = ""         # who answered (or the last one asked)


class Veza:
    """One model of the rotation: API, key, turn deadline, and the time until which it is out of rotation (429/5xx)."""

    def __init__(self, ime: str, rok_ms: int | None):
        self.vid, self.url, self.model, kljuc, self.extra, rok_modela = MODELI[ime]
        self.ime, self.rok = ime, (rok_ms or rok_modela) / 1000
        if self.vid == "anthropic":
            self.h = {"x-api-key": keys.get(kljuc), "anthropic-version": "2023-06-01", "content-type": "application/json"}
        else:
            self.h = {"Authorization": f"Bearer {keys.get(kljuc)}", "content-type": "application/json"}
        self.van_reda_do = 0.0


class Brzi:
    def __init__(self, ime: str, rok_ms: int | None = None, transport: httpx.AsyncBaseTransport | None = None):
        # rok_ms sets the deadline of the first model (measurements, tests); fallbacks keep their own deadlines
        self.ime = ime
        self.red = [Veza(ime, rok_ms)] + [Veza(z, None) for z in REZERVA.get(ime, [])]
        self.rok = self.red[0].rok
        self.cl = httpx.AsyncClient(transport=transport, timeout=10.0)

    @staticmethod
    def _telo(v: Veza, msgs: list[dict]) -> dict:
        if v.vid == "anthropic":
            return {"model": v.model, "system": first_phrase.SISTEM_B, "messages": msgs, "stream": True, **v.extra}
        return {"model": v.model, "messages": [{"role": "system", "content": first_phrase.SISTEM_B}] + msgs, "stream": True,
                **v.extra}

    @staticmethod
    def _komad(v: Veza, ev: dict) -> str:
        if v.vid == "anthropic":
            return ev["delta"].get("text", "") if ev.get("type") == "content_block_delta" else ""
        ch = ev.get("choices") or [{}]
        return (ch[0].get("delta") or {}).get("content") or ""

    async def _tok(self, v: Veza, msgs: list[dict], t0: float, st: dict) -> str:
        async with self.cl.stream("POST", v.url, headers=v.h, json=self._telo(v, msgs)) as r:
            if r.status_code != 200:
                st["greska"] = f"http:{r.status_code}"
                if r.status_code == 429 or r.status_code >= 500:
                    try:
                        pauza = float(r.headers.get("retry-after", ""))
                    except ValueError:
                        pauza = PAUZA_S
                    v.van_reda_do = time.monotonic() + pauza
                return ""
            tekst = ""
            async for line in r.aiter_lines():
                if not line.startswith("data:") or (d := line[5:].strip()) == "[DONE]":
                    continue
                try:
                    komad = self._komad(v, json.loads(d))
                except ValueError:
                    continue
                if komad.strip() and "prvi" not in st:
                    st["prvi"] = (time.monotonic() - t0) * 1000
                tekst += komad
                if "\n" in tekst.strip():
                    break  # one line only: do not wait for more
            return tekst.strip().splitlines()[0] if tekst.strip() else ""

    async def vrsta_tema(self, user: str, history: list[dict]) -> Rezultat:
        """Kind and topic of the utterance. A model of the rotation answers within its own deadline; if it answers
        429/5xx it leaves the rotation and the turn asks the next one at once (a refusal arrives within tens of ms).
        If it misses the deadline or the rotation is empty, sirovo is None and the turn proceeds as K9."""
        t0, msgs, greske = time.monotonic(), first_phrase.poruke(user, history), []
        st: dict = {}
        v = self.red[0]
        for v in self.red:
            if v.van_reda_do > time.monotonic():
                continue
            st = {}
            try:
                async with asyncio.timeout(v.rok):
                    sirovo = await self._tok(v, msgs, t0, st)
            except TimeoutError:
                st["greska"], sirovo = "rok", ""
            except httpx.HTTPError as e:
                st["greska"], sirovo = f"veza:{type(e).__name__}", ""
            if sirovo or v.van_reda_do <= time.monotonic():
                # an answer came or the model stays in rotation (deadline, drop): the turn time is spent, no fallback is
                # asked
                greske.append(st.get("greska", ""))
                break
            greske.append(st.get("greska", ""))
        else:
            if not greske:
                greske.append("sve_van_reda")
            sirovo = ""
        return Rezultat(sirovo or None, st.get("prvi"), (time.monotonic() - t0) * 1000,
                        ";".join(g for g in greske if g), v.ime)

    async def warm(self):
        """Warm the connections before the call with GET /models (the model's daily request count is not spent); own
        5 s deadline, an error does not affect the call."""
        for url, h in {(v.url.rsplit("/", 2)[0] + "/models" if v.vid == "oai" else v.url.rsplit("/", 1)[0] + "/models",
                        tuple(v.h.items())) for v in self.red}:
            try:
                async with asyncio.timeout(5):
                    await self.cl.get(url, headers=dict(h))
            except (TimeoutError, httpx.HTTPError):
                pass

    async def close(self):
        await self.cl.aclose()
