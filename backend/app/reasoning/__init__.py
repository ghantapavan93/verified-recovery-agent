"""Bounded AI reasoning.

The reasoning layer interprets manuals, extracts recovery requirements, compares history, finds
missing evidence, detects document conflicts, and writes explanations. It **never** owns state or
permissions — it returns data that deterministic code and the Agent Action Gateway then act on.

The deterministic provider carries the entire demo with no API key; a hosted provider can enrich
explanations but always falls back to deterministic output.
"""

from __future__ import annotations

import logging

from app.config import get_settings
from app.reasoning.base import ReasoningProvider
from app.reasoning.deterministic import DeterministicReasoningProvider

_settings = get_settings()
_log = logging.getLogger("vra.reasoning")


def get_reasoning_provider() -> ReasoningProvider:
    """The hosted provider needs an endpoint it can call: an API key for a hosted service, or an explicit
    base URL (for example a local Anthropic-compatible server). Otherwise the deterministic provider."""
    if _settings.reasoning_provider == "hosted":
        if _settings.reasoning_api_key or _settings.reasoning_base_url:
            from app.reasoning.hosted import HostedReasoningProvider

            return HostedReasoningProvider()
        _log.warning("VRA_REASONING=hosted but no API key or base URL is set; using deterministic")
    return DeterministicReasoningProvider()


__all__ = ["ReasoningProvider", "DeterministicReasoningProvider", "get_reasoning_provider"]
