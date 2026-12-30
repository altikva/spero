# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Pluggable LLM client. Claude is the default backend; NullLLM needs no key.

"""Pluggable LLM client. Claude is the default backend; NullLLM needs no key.

The rest of the AI layer depends only on the ``LLMClient`` protocol, so it runs
(degraded but useful) with no model configured and is trivially testable.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

DEFAULT_MODEL = "claude-sonnet-4-6"


class LLMError(Exception):
    """A model is configured and did not answer. The message can be shown."""


@runtime_checkable
class LLMClient(Protocol):
    async def complete(self, prompt: str, *, system: str | None = None) -> str:
        """Return the model's text answer, or '' if no model is configured.

        Raises :class:`LLMError` when a configured model cannot be reached or
        does not answer.
        """
        ...


class NullLLM:
    """No model configured. Returns '' so callers fall back to their heuristics."""

    async def complete(self, prompt: str, *, system: str | None = None) -> str:
        return ""


def explain(exc: Exception) -> str:
    """One line on why a call to the model failed."""
    status = getattr(exc, "status_code", None)
    kind = type(exc).__name__ + (f" ({status})" if status else "")
    # The SDK's message is the whole error document; its body holds the sentence.
    body = getattr(exc, "body", None)
    error = body.get("error") if isinstance(body, dict) else None
    said = error.get("message") if isinstance(error, dict) else None
    return " ".join(f"{kind}: {said or exc}".split())[:300]


class AnthropicLLM:
    """Claude backend. Requires the ``ai`` extra (``pip install spero[ai]``) and a key."""

    def __init__(self, *, model: str = DEFAULT_MODEL, api_key: str | None = None) -> None:
        import anthropic  # imported lazily so the dependency stays optional

        # Bounded so a slow/hung API call can't stall a supervision tick.
        self._client = anthropic.AsyncAnthropic(api_key=api_key, timeout=30.0, max_retries=1)
        self.model = model

    async def complete(self, prompt: str, *, system: str | None = None) -> str:
        try:
            message = await self._client.messages.create(
                model=self.model,
                max_tokens=1024,
                system=system or "You are an SRE assistant for the Spero supervision agent.",
                messages=[{"role": "user", "content": prompt}],
            )
        except Exception as exc:
            raise LLMError(explain(exc)) from exc
        text = "".join(block.text for block in message.content if block.type == "text")
        if not text.strip():
            raise LLMError(f"{self.model} gave no answer (stop reason: {message.stop_reason})")
        return text
