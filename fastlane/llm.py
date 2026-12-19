"""Streaming planner calls over the ChatGPT subscription (openai-codex provider), reusing Hermes's own
Codex auxiliary client for auth, headers and prompt-cache keys. Text deltas are handed to ``on_text``
as they arrive so the caller can execute each completed command line while the model keeps writing.

Coupled to private helpers in ``agent.auxiliary_client`` / ``agent.codex_runtime`` (Hermes canary v1.0.6);
a version check failure raises instead of silently falling back.
"""
from __future__ import annotations

import os
import time
from typing import Callable, Optional

_CLIENTS: dict = {}


def _adapter(model: str):
    from agent.auxiliary_client import resolve_provider_client, CodexAuxiliaryClient
    key = model
    if key not in _CLIENTS:
        client, resolved = resolve_provider_client("openai-codex", model)
        if not isinstance(client, CodexAuxiliaryClient):
            raise RuntimeError(f"openai-codex did not resolve to the Codex subscription client (got {type(client).__name__})")
        _CLIENTS[key] = client.chat.completions  # _CodexCompletionsAdapter
    return _CLIENTS[key]


def stream_chat(messages: list[dict], *, model: str = "gpt-6-luna", on_text: Callable[[str], None],
                max_tokens: int = 600, reasoning_effort: Optional[str] = "low", timeout: float = 90.0,
                stop_check: Optional[Callable[[], bool]] = None) -> dict:
    """Run one streamed completion. Returns {'text', 'ttft', 'total', 'usage'}."""
    from agent.codex_runtime import _consume_codex_event_stream
    from agent.sdk_transform_bypass import bypass_sdk_request_transform
    ad = _adapter(model)
    kw = {"model": model, "messages": messages, "max_tokens": max_tokens, "timeout": timeout}
    if reasoning_effort:
        kw["reasoning_effort"] = reasoning_effort
    resp_kwargs, mdl, _t = ad._build_responses_kwargs(kw)
    resp_kwargs.pop("_wire_aliases", None)
    resp_kwargs.pop("_issuer_kind", None)
    if reasoning_effort and "reasoning" not in resp_kwargs:
        resp_kwargs["reasoning"] = {"effort": reasoning_effort}
    t0 = time.monotonic()
    first = [None]
    parts: list[str] = []

    def _delta(d):
        if first[0] is None:
            first[0] = time.monotonic() - t0
        parts.append(d)
        on_text(d)

    deadline = t0 + timeout
    timed_out = [False]

    def _interrupt():
        # wall-clock deadline for the whole stream: a stalled stream must not hang the lane
        if time.monotonic() > deadline:
            timed_out[0] = True
            return True
        return bool(stop_check and stop_check())

    stream = ad._client.responses.create(**bypass_sdk_request_transform({**resp_kwargs, "stream": True}))
    try:
        if hasattr(stream, "output"):  # host returned a completed object
            final = stream
            txt = "".join(getattr(c, "text", "") for o in (final.output or []) for c in (getattr(o, "content", None) or []))
            _delta(txt)
        else:
            final = _consume_codex_event_stream(stream, model=mdl, on_text_delta=_delta, interrupt_check=_interrupt)
    finally:
        try:
            stream.close()
        except Exception:
            pass
    if timed_out[0] and not parts:
        raise TimeoutError(f"planner stream exceeded {timeout:.0f}s")
    if not parts and final is not None:
        # Some turns arrive with no text deltas; the text is still in the final response object (or the model
        # answered in another item type). Recover it so the turn is not wasted.
        items = getattr(final, "output", None) or []
        kinds = [getattr(o, "type", "?") for o in items]
        txt = "".join(getattr(c, "text", "") or "" for o in items for c in (getattr(o, "content", None) or []))
        if not txt:
            txt = getattr(final, "output_text", "") or ""
        if txt:
            _delta(txt)
        elif os.environ.get("FASTLANE_DEBUG"):
            print("EMPTY TURN item kinds:", kinds, repr(items)[:600])
    usage = getattr(final, "usage", None)
    return {"text": "".join(parts), "ttft": first[0], "total": time.monotonic() - t0,
            "usage": {k: getattr(usage, k, None) for k in ("input_tokens", "output_tokens")} if usage else {}}
