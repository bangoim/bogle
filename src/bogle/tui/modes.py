"""The modes of the interface (issue #120).

Leaf module: it knows nothing of the app or the screens, so both can import it.
Each mode is a Textual mode of its own (a screen stack that survives a switch);
:data:`START` is the screen ``bogle`` always opens on, and the only way into the
other two.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from textual.app import App

START = "inicio"
INVESTMENTS = "investimentos"
SPENDING = "gastos"

SUB_TITLES: dict[str, str] = {START: "", INVESTMENTS: "rebalanceamento passivo", SPENDING: "gastos"}
"""What the header says under the program's name, per mode."""


@dataclass(slots=True)
class SpendingMode:
    """State shared by every screen of the Gastos mode."""

    month: date | None = None
    """The month shown; ``None`` follows the running month."""


def spending_mode(app: App[Any]) -> SpendingMode:
    """The Gastos state the app holds (``Screen.app`` does not type the attribute)."""
    state = getattr(app, "spending", None)
    if not isinstance(state, SpendingMode):
        raise RuntimeError("o app nao guarda o estado do modo Gastos")
    return state
