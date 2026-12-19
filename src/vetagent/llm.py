"""Claude conversation engine: streams replies sentence by sentence and runs tools.

Model choice: Claude Sonnet 5.5 (claude-sonnet-5-5) at effort "low".
- Accuracy: strong instruction following and reliable tool calls, which is what
  scripted triage needs. Opus is stronger but about twice the price, and its
  thinking can't be turned off, which adds delay before speech.
- Cost: $2 / $10 per million input/output tokens, with cached prompt reads at
  $0.10. The system prompt and tools are cached, so a 3-minute call is roughly
  one to three cents of LLM time.
- Latency: at "low" effort it skips thinking on most simple turns, so the first
  words arrive quickly. Raise to "medium" if triage quality needs it.
Change the model in settings.yaml; nothing here is model-specific except the
optional server-side fallback.
"""

from __future__ import annotations

import logging
import re
from typing import AsyncIterator

import anthropic

from .config import LlmSettings
from .script import Script
from .tools import PAUSE_TOOLS, TERMINAL_TOOLS, CallState, ToolExecutor, tool_definitions

log = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 5
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ConversationEngine:
    def __init__(
        self,
        client: anthropic.AsyncAnthropic,
        settings: LlmSettings,
        script: Script,
        executor: ToolExecutor,
    ):
        self.client = client
        self.settings = settings
        self.executor = executor
        self.state: CallState = executor.state
        # Stable across calls -> served from the prompt cache.
        self.system = [{"type": "text", "text": script.render_system_prompt()}]
        self.tools = tool_definitions(script)
        self.messages: list[dict] = []
        self.usage: list[dict] = []

    def seed(self, call_context: str, greeting: str) -> None:
        """Start the conversation with the call context and the greeting already spoken."""
        self.messages = [
            {"role": "user", "content": call_context},
            {"role": "assistant", "content": greeting},
        ]

    def _stream(self):
        s = self.settings
        kwargs = dict(
            model=s.model,
            max_tokens=s.max_tokens,
            system=self.system,
            tools=self.tools,
            messages=self.messages,
            output_config={"effort": s.effort},
            # Auto-caching: caches up to the last block, so each turn reads the
            # previous turns from cache instead of paying full price again.
            cache_control={"type": "ephemeral"},
        )
        # Tool inputs here are small, so eager_input_streaming is left off:
        # that keeps the API's strict schema validation of every tool call.
        client = self.client.with_options(timeout=s.request_timeout_s)
        if s.server_side_fallback:
            return client.beta.messages.stream(betas=[FALLBACK_BETA], fallbacks="default", **kwargs)
        return client.messages.stream(**kwargs)

    async def respond(self, caller_text: str | None, note: str | None = None) -> AsyncIterator[str]:
        """Add the caller's words (and/or an operator note) and yield the reply in speakable pieces."""
        if caller_text:
            last = self.messages[-1] if self.messages else None
            if last and last["role"] == "user" and isinstance(last["content"], list):
                last["content"].append({"type": "text", "text": caller_text})  # right after tool results
            else:
                self.messages.append({"role": "user", "content": caller_text})
        if note:
            if self.messages and self.messages[-1]["role"] == "user":
                # Mid-conversation system message: operator authority, keeps the cache prefix.
                self.messages.append({"role": "system", "content": note})
            else:
                self.messages.append({"role": "user", "content": f"[Clinic system note, not the caller: {note}]"})
        for _ in range(MAX_TOOL_ROUNDS):
            splitter = SentenceSplitter()
            async with self._stream() as stream:
                async for event in stream:
                    if event.type == "text":
                        for piece in splitter.push(event.text):
                            yield piece
                final = await stream.get_final_message()
            tail = splitter.flush()
            if tail:
                yield tail

            self._record_usage(final)
            # Pass back the whole turn (thinking, fallback and tool blocks included).
            self.messages.append({"role": "assistant", "content": final.content})

            if final.stop_reason == "refusal":
                # The session says a fixed line and transfers (open) or takes a voice message (closed).
                log.warning("model declined (%s)", getattr(final, "stop_details", None))
                self.state.model_refused = True
                return

            tool_uses = [b for b in final.content if b.type == "tool_use"]
            if not tool_uses:
                return
            if final.stop_reason == "max_tokens":
                log.warning("reply cut off at max_tokens with a tool call pending; not running it")
                return

            results, terminal = [], False
            for tu in tool_uses:
                text, is_error = await self.executor.run(tu.name, dict(tu.input))
                log.info("tool %s(%s) -> %s", tu.name, tu.input, text[:200])
                results.append(
                    {"type": "tool_result", "tool_use_id": tu.id, "content": text, "is_error": is_error}
                )
                terminal = terminal or tu.name in TERMINAL_TOOLS or (tu.name in PAUSE_TOOLS and not is_error)
            self.messages.append({"role": "user", "content": results})
            if terminal:
                return  # transfer / hang-up happens after the speech finishes
        log.warning("tool loop hit MAX_TOOL_ROUNDS")

    def _record_usage(self, msg) -> None:
        u = msg.usage
        self.usage.append(
            {
                "input": u.input_tokens,
                "output": u.output_tokens,
                "cache_read": getattr(u, "cache_read_input_tokens", 0) or 0,
                "cache_write": getattr(u, "cache_creation_input_tokens", 0) or 0,
                "model": msg.model,
            }
        )


_BOUNDARY = re.compile(r"([.!?])\s+")


class SentenceSplitter:
    """Cut streamed text into sentences so speech can start before the reply ends."""

    def __init__(self, min_chars: int = 12):
        self.buf = ""
        self.min_chars = min_chars

    def push(self, text: str) -> list[str]:
        self.buf += text
        out: list[str] = []
        start = 0
        for m in _BOUNDARY.finditer(self.buf):
            end = m.end(1)
            piece = self.buf[start:end].strip()
            if len(piece) >= self.min_chars:
                out.append(piece)
                start = m.end()
        self.buf = self.buf[start:]
        return out

    def flush(self) -> str:
        piece, self.buf = self.buf.strip(), ""
        return piece
