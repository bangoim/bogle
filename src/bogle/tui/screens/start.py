"""The opening screen: which mode to enter (issue #120).

``bogle`` always lands here. Two numbered items, one per mode; there is no way
back to this screen once a mode is chosen (``m`` switches between the two
modes), so it carries nothing but the logo and the choice.
"""

from __future__ import annotations

from typing import ClassVar, override

from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.screen import Screen
from textual.widgets import Footer, Header, Static

from bogle.tui.modes import INVESTMENTS, SPENDING
from bogle.tui.screens.home import LOGO
from bogle.tui.widgets.menu import Menu, MenuItem, menu_bindings

MODE_ITEMS = (
    MenuItem("1", INVESTMENTS, "Investimentos", "carteira, aportes e relatórios"),
    MenuItem("2", SPENDING, "Gastos", "resumo do mês e orçamento"),
)


class StartScreen(Screen[None]):
    AUTO_FOCUS = "#start-menu"
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("q", "app.quit", "Sair"),
        *menu_bindings(MODE_ITEMS),
    ]

    @override
    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll(id="start"):
            yield Static(LOGO, id="start-logo")
            yield Menu(MODE_ITEMS, id="start-menu")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#start-menu").border_title = "Modo"

    async def action_open(self, item_id: str) -> None:
        await self.app.run_action(f"app.enter_mode('{item_id}')")

    async def on_option_list_option_selected(self, event: Menu.OptionSelected) -> None:
        if event.option.id is not None:
            await self.action_open(event.option.id)
