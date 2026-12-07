"""Host-MES adapter boundary.

``MesPort`` is the *only* contact point a future authorized host MES integration would replace.
Everything else in the app depends on this interface, never on host-MES internals.
"""

from app.adapters.mes_port import MesPort
from app.adapters.synthetic import ScenarioPhysics, SyntheticMesPort

__all__ = ["MesPort", "SyntheticMesPort", "ScenarioPhysics"]
