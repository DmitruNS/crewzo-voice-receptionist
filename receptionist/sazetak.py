"""Summary for the person on duty at a warm transfer ([PREBACI]): one sentence "who calls and why", written by the
vendor of the engine that runs the call, so a transfer depends only on the keys that call already needs.

  cascade (Claude brain)          -> Anthropic, the call's own model (Konfig.model)
  OpenAI Realtime, OpenAI half    -> OpenAI text, OPENAI_MODEL
  Gemini Live                     -> Gemini text, GEMINI_MODEL

Models: taken from the vendors' own model lists for the bench keys and measured on a summary of the live test call
(27.12.2026): gpt-5.4-mini with reasoning off answered in 0.92-2.41 s, gemini-3.5-flash-lite in 0.88 s
(gemini-3.8-flash answered 503 "high demand" twice). A failure here (key, balance, network, ROK_S) raises: the agent
then transfers with an empty summary and records sazetak_pao (agent.py), the caller is never kept from the person on
duty.
"""
import httpx

from . import keys
from .config import GEMINI_LIVE, KASKADA, OPENAI_POLU, OPENAI_RT, Konfig
from .llm import Mozak

UPUTSTVO = "Napiši jednu rečenicu (do 20 reči) za dežurnog lekara: ko zove i zašto. Bez uvoda."
OPENAI_MODEL = "gpt-5.4-mini"
GEMINI_MODEL = "models/gemini-3.5-flash-lite"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/{model}:generateContent"
MAX_TOKENA = 80
ROK_S = 6.0  # the transfer waits for the summary: longer than the slowest measured answer, short enough for the caller


def _proveri(r: httpx.Response):
    """A refusal keeps the vendor's own words (for example insufficient_quota): they reach the owner through sazetak_pao
    and the last call failure; the key is masked there (keys.skrij)."""
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")


async def napisi(k: Konfig, razgovor: str, tel: str) -> str:
    """The summary sentence (may be empty if the vendor returned no text); raises on any vendor failure."""
    ulaz = f"Pozivalac: {tel}\n{razgovor}"
    if k.dvizhok == KASKADA:
        tekst = ""
        m = Mozak(UPUTSTVO, model=k.model, cache=False, max_tokens=MAX_TOKENA)
        async for vrsta, komad, _ in m.stream([{"role": "user", "content": razgovor}], f"Pozivalac: {tel}"):
            if vrsta == "text":
                tekst += komad
        return tekst.strip()
    async with httpx.AsyncClient(timeout=ROK_S) as c:
        if k.dvizhok in (OPENAI_RT, OPENAI_POLU):
            r = await c.post(OPENAI_URL, headers={"Authorization": "Bearer " + keys.get("OPENAI_API_KEY")},
                             json={"model": OPENAI_MODEL, "max_completion_tokens": MAX_TOKENA,
                                   "reasoning_effort": "none",
                                   "messages": [{"role": "system", "content": UPUTSTVO},
                                                {"role": "user", "content": ulaz}]})
            _proveri(r)
            return (r.json()["choices"][0]["message"]["content"] or "").strip()
        if k.dvizhok == GEMINI_LIVE:
            r = await c.post(GEMINI_URL.format(model=GEMINI_MODEL),
                             headers={"x-goog-api-key": keys.get("GEMINI_API_KEY")},
                             json={"systemInstruction": {"parts": [{"text": UPUTSTVO}]},
                                   "contents": [{"role": "user", "parts": [{"text": ulaz}]}],
                                   "generationConfig": {"maxOutputTokens": MAX_TOKENA}})
            _proveri(r)
            delovi = r.json()["candidates"][0]["content"]["parts"]
            return "".join(d.get("text", "") for d in delovi).strip()
    raise ValueError(f"no summary vendor for the engine {k.dvizhok}")
