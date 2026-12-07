"""One spelling per fault code (ADR 0006, rule c).

A fault code arrives from an edge gateway, an uploaded export or a contract template. ``f27``, `` F27``,
``F27`` followed by a zero-width space and the full-width ``Ｆ２７`` are all the code the contract calls F27,
so every one is stored, and compared, as ``F27``. Normalising at ingest is what makes a recurrence count as
a recurrence; the closure invariant normalises both sides again when it compares.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Optional

# What a fault code may look like once normalised: ASCII letters and digits, and a few separators. Anything
# else (a letter from another script that looks like a Latin one, a control character) is refused at ingest
# rather than stored as a code that merely resembles another.
_CODE = re.compile(r"[A-Z0-9_.:/-]{1,32}")


def normalize_fault_code(raw: Optional[str]) -> Optional[str]:
    """NFKC, drop format characters (Unicode category Cf) and whitespace, case-fold, upper-case.

    ``None`` or a value that normalises to nothing returns ``None``: no fault.
    """
    if raw is None:
        return None
    s = unicodedata.normalize("NFKC", str(raw))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Cf" and not ch.isspace())
    s = s.casefold().upper()
    return s or None


def is_well_formed(code: Optional[str]) -> bool:
    """True when a normalised code uses only the characters a fault code may contain."""
    return code is None or bool(_CODE.fullmatch(code))
