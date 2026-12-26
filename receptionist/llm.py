"""Brain: Claude Haiku 5.5, streamed. The instructions and the knowledge base are cached (prompt caching, minimum
512 tokens for Haiku 5.5); the volatile part (the turn's calendar) goes after the cache breakpoint.
"""
import time

import anthropic

from . import keys

MODEL = "claude-haiku-5-5"


class Mozak:
    def __init__(self, system: str, model: str = MODEL, thinking: str = "disabled", effort: str | None = None,
                 cache: bool = True, max_tokens: int = 160):
        # After a failure the agent retries at once with a fallback request (engine.Kaskada.govor, deadline
        # mozak_rok_ms) instead of the SDK retrying after a 20 s wait; a silent stream longer than 5 s counts as a
        # failure (with the SDK defaults, 20 s x 2 attempts = 40.6 s of dead air)
        self.client = anthropic.AsyncAnthropic(api_key=keys.get("ANTHROPIC_API_KEY"), max_retries=0,
                                               timeout=anthropic.Timeout(5.0, connect=2.0))
        self.model = model
        self.system = [{"type": "text", "text": system, **({"cache_control": {"type": "ephemeral"}} if cache else {})}]
        self.extra = {}
        if thinking == "disabled":
            self.extra["thinking"] = {"type": "disabled"}
        if effort:
            self.extra["output_config"] = {"effort": effort}
        self.max_tokens = max_tokens

    async def close(self):
        """End of call: close the client connection pool so no API connection outlives the call."""
        await self.client.close()

    async def warm(self) -> dict:
        """Warm up the connection and write the cache before the call (in production: when the tenant connects or at
        the start of the call). -> warm-up usage in the same shape as a turn's usage: with a cold cache it holds the
        whole cache write of the system part, so the cost model must count it or a cold call is under-priced."""
        fin = await self.client.messages.create(model=self.model, max_tokens=1, system=self.system,
                                                messages=[{"role": "user", "content": "."}], **self.extra)
        return self._usage(fin.usage)

    def _usage(self, u) -> dict:
        return {"in": u.input_tokens, "out": u.output_tokens, "cache_read": u.cache_read_input_tokens or 0,
                "cache_write": u.cache_creation_input_tokens or 0, "geo": getattr(u, "inference_geo", None),
                "model": self.model}

    async def stream(self, messages: list[dict], kontekst: str):
        """Async generator of (kind, payload, t_mono): 'text' chunks, then 'usage'."""
        msgs = list(messages)
        # the volatile turn context goes as a system message after the history (the cached prefix stays intact)
        msgs.append({"role": "system", "content": kontekst})
        async with self.client.messages.stream(model=self.model, max_tokens=self.max_tokens, system=self.system,
                                               messages=msgs, **self.extra) as st:
            async for ev in st:
                if ev.type == "content_block_delta" and getattr(ev.delta, "type", "") == "text_delta":
                    yield "text", ev.delta.text, time.monotonic()
            fin = await st.get_final_message()
            yield "usage", self._usage(fin.usage), time.monotonic()
