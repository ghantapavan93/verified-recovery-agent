"""SandboxMesAdapter — the interface + configuration boundary for a FUTURE host MES integration.

This adapter intentionally does NOTHING. It exists to define where a real REST / webhook / event-stream
integration would plug in, and to hold its configuration — but it invents no host MES endpoints and makes no
network calls. Every method raises ``NotImplementedError`` pointing at the open questions. Do not claim the
system is connected to the host MES until a real endpoint (or a sanitised dataset via ReplayMesAdapter) is
provided and tested. See docs/KNOWN_LIMITATIONS.md.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class SandboxConfig:
    base_url: str = ""            # set when the host MES provides an endpoint
    auth_mode: str = "unset"      # e.g. oauth2 | api_key | mtls — to be confirmed with the host MES
    tenant_id: str = ""
    plant_id: str = ""
    verify_tls: bool = True
    timeout_s: float = 10.0


_MSG = ("SandboxMesAdapter is an interface/config boundary only — no host MES endpoint is wired and "
        "none is assumed. Provide a sanitised dataset (ReplayMesAdapter) or a real, agreed endpoint "
        "with tests before use. See docs/KNOWN_LIMITATIONS.md.")


class SandboxMesAdapter:
    """Stub implementation of MesRecoveryPort. All methods raise until a real integration is agreed."""

    def __init__(self, config: Optional[SandboxConfig] = None):
        self.config = config or SandboxConfig()

    def __getattr__(self, name: str):
        # any port method (read or proposal) resolves to an honest "not wired" error
        if name.startswith(("get_", "request_", "propose_", "publish_", "attach_", "create_")):
            def _unwired(*_a, **_k):
                raise NotImplementedError(f"{name}: {_MSG}")
            return _unwired
        raise AttributeError(name)
