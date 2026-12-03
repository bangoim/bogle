"""Tests for the modes of the interface (issue #120): the start screen, the
switch between Investimentos and Gastos and what each mode keeps while the other
is on.
"""

from __future__ import annotations

from typing import Any

import pytest
from textual.containers import VerticalScroll
from textual.widgets import Input, Static

from bogle.format import MASK
from bogle.tui import services
from bogle.tui.app import BogleApp
from bogle.tui.modes import INVESTMENTS, SPENDING, START
from bogle.tui.navigation import back_to_home
from bogle.tui.screens.assets import AssetFormScreen
from bogle.tui.screens.help import HelpModal, shortcuts_of
from bogle.tui.screens.home import HomeScreen
from bogle.tui.screens.modals import ConfirmModal
from bogle.tui.screens.position import PositionScreen
from bogle.tui.screens.spending_home import SpendingHomeScreen
from bogle.tui.screens.start import StartScreen
from bogle.tui.screens.status import StatusScreen
from bogle.tui.screens.transactions import TransactionsScreen
from bogle.tui.widgets.menu import Menu
from bogle.tui.widgets.metric import Metric
from tests.test_tui_polish import footer_width
from tests.tui_fakes import ToastSpy, make_app, make_overview, open_screen, settle, stub_services


@pytest.fixture(autouse=True)
def _services(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_services(monkeypatch)


class TestStartScreen:
    @pytest.mark.asyncio
    async def test_bogle_opens_on_the_start_screen(self) -> None:
        app = BogleApp()
        async with app.run_test() as pilot:
            await settle(pilot)
            assert app.current_mode == START
            assert isinstance(app.screen, StartScreen)
            assert [option.id for option in app.screen.query_one("#start-menu", Menu).options] == [
                INVESTMENTS,
                SPENDING,
            ]
            assert app.sub_title == ""

    @pytest.mark.asyncio
    async def test_one_enters_investimentos(self) -> None:
        app = BogleApp()
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("1")
            await settle(pilot)
            assert app.current_mode == INVESTMENTS
            assert isinstance(app.screen, HomeScreen)

    @pytest.mark.asyncio
    async def test_two_enters_gastos(self) -> None:
        app = BogleApp()
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("2")
            await settle(pilot)
            assert app.current_mode == SPENDING
            assert isinstance(app.screen, SpendingHomeScreen)

    @pytest.mark.asyncio
    async def test_enter_opens_the_highlighted_mode(self) -> None:
        app = BogleApp()
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("down", "enter")
            await settle(pilot)
            assert app.current_mode == SPENDING

    @pytest.mark.asyncio
    async def test_q_quits(self) -> None:
        app = BogleApp()
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("q")
            await pilot.pause()
            assert not app.is_running

    @pytest.mark.asyncio
    async def test_m_does_nothing_here(self) -> None:
        app = BogleApp()
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("m")
            await settle(pilot)
            assert app.current_mode == START
            assert isinstance(app.screen, StartScreen)

    @pytest.mark.asyncio
    async def test_fits_eighty_by_twenty_four_without_scrolling(self) -> None:
        app = BogleApp()
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            assert app.screen.query_one("#start", VerticalScroll).max_scroll_y == 0
            assert app.screen.query_one("#start-logo", Static).display is True
            assert footer_width(app.screen) <= 80

    @pytest.mark.asyncio
    async def test_a_short_terminal_drops_the_logo(self) -> None:
        app = BogleApp()
        async with app.run_test(size=(80, 20)) as pilot:
            await settle(pilot)
            assert app.screen.has_class("-short")
            assert app.screen.query_one("#start-logo", Static).display is False
            assert app.screen.query_one("#start", VerticalScroll).max_scroll_y == 0

    @pytest.mark.asyncio
    async def test_the_help_lists_the_two_modes(self) -> None:
        app = BogleApp()
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("f1")
            await settle(pilot)
            modal = app.screen
            assert isinstance(modal, HelpModal)
            keys = dict(modal.shortcuts)
            assert (keys["1"], keys["2"], keys["q"]) == ("Investimentos", "Gastos", "Sair")
            # Sem modo para alternar, m e f2 nao sao anunciados.
            assert "Trocar de modo" not in keys.values()
            assert modal.subject == ""


class TestModeSwitch:
    @pytest.mark.asyncio
    async def test_m_goes_to_gastos_and_back_to_the_same_screen(self) -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("1")
            await settle(pilot)
            position = app.screen
            assert isinstance(position, PositionScreen)
            await pilot.press("m")
            await settle(pilot)
            assert app.current_mode == SPENDING
            assert isinstance(app.screen, SpendingHomeScreen)
            await pilot.press("m")
            await settle(pilot)
            assert app.current_mode == INVESTMENTS
            assert app.screen is position
            assert len(app.screen_stack) == 2

    @pytest.mark.asyncio
    async def test_f2_switches_too(self) -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("f2")
            await settle(pilot)
            assert app.current_mode == SPENDING
            await pilot.press("f2")
            await settle(pilot)
            assert app.current_mode == INVESTMENTS

    @pytest.mark.asyncio
    async def test_each_mode_has_its_own_stack(self) -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await settle(pilot)
            position = await open_screen(pilot, PositionScreen())
            await pilot.press("m")
            await settle(pilot)
            assert len(app.screen_stack) == 1  # a pilha de Gastos so tem a base
            status = await open_screen(pilot, StatusScreen())
            await pilot.press("m")
            await settle(pilot)
            assert app.screen is position
            assert len(app.screen_stack) == 2
            app.pop_screen()
            await settle(pilot)
            assert isinstance(app.screen, HomeScreen)
            await pilot.press("m")
            await settle(pilot)
            assert app.screen is status

    @pytest.mark.asyncio
    async def test_back_to_home_stays_inside_the_mode(self) -> None:
        # Registrar e Importar voltam a Home com `back_to_home`: em Gastos ele
        # para na base do modo e nao mexe na pilha de Investimentos.
        app = make_app()
        async with app.run_test() as pilot:
            await settle(pilot)
            position = await open_screen(pilot, PositionScreen())
            await pilot.press("m")
            await settle(pilot)
            await open_screen(pilot, StatusScreen())
            back_to_home(app)
            await settle(pilot)
            assert isinstance(app.screen, SpendingHomeScreen)
            await pilot.press("m")
            await settle(pilot)
            assert app.screen is position
            back_to_home(app)
            await settle(pilot)
            assert isinstance(app.screen, HomeScreen)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("modal", [ConfirmModal("Confirmar compra", "3 AUVP11 a 126.25"), HelpModal([])])
    async def test_m_is_ignored_under_a_modal(self, modal: Any) -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.app.push_screen(modal)
            await settle(pilot)
            await pilot.press("m")
            await settle(pilot)
            assert app.current_mode == INVESTMENTS
            assert app.screen is modal

    @pytest.mark.asyncio
    async def test_m_inside_a_field_is_typed_and_f2_still_switches(self) -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await settle(pilot)
            screen = await open_screen(pilot, TransactionsScreen())
            await pilot.press("f", "m")
            await pilot.pause()
            assert screen.query_one("#filter", Input).value == "m"
            assert app.current_mode == INVESTMENTS
            await pilot.press("f2")
            await settle(pilot)
            assert app.current_mode == SPENDING

    @pytest.mark.asyncio
    async def test_the_subtitle_names_the_mode(self) -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await settle(pilot)
            assert app.sub_title == "rebalanceamento passivo"
            await pilot.press("m")
            await settle(pilot)
            assert app.sub_title == "gastos"
            await pilot.press("m")
            await settle(pilot)
            assert app.sub_title == "rebalanceamento passivo"

    @pytest.mark.asyncio
    async def test_the_help_of_a_base_screen_has_no_subject(self) -> None:
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("f1")
            await settle(pilot)
            modal = app.screen
            assert isinstance(modal, HelpModal)
            assert modal.subject == ""

    @pytest.mark.asyncio
    async def test_hiding_in_one_mode_shows_hidden_in_the_other(self) -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("m")
            await settle(pilot)
            await pilot.press("h")
            await pilot.pause()
            await pilot.press("m")
            await settle(pilot)
            home = app.screen
            assert isinstance(home, HomeScreen)
            assert home.query_one("#patrimony", Metric).value == MASK

    @pytest.mark.asyncio
    async def test_entering_investimentos_loads_the_summary_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # O Textual posta dois ScreenResume na primeira entrada de um modo; a carga
        # mora no mount, nao no resume.
        loads: list[int] = []

        def load(**_: Any) -> Any:
            loads.append(1)
            return make_overview()

        monkeypatch.setattr(services, "load_overview", load)
        app = BogleApp()
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("1")
            await settle(pilot)
            assert len(loads) == 1

    @pytest.mark.asyncio
    async def test_the_home_announces_the_key(self) -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await settle(pilot)
            assert dict(shortcuts_of(app.screen))["m f2"] == "Gastos"

    @pytest.mark.asyncio
    async def test_q_quits_from_the_gastos_base(self) -> None:
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("q")
            await pilot.pause()
            assert not app.is_running


class TestSwitchDuringAWrite:
    @pytest.mark.asyncio
    async def test_no_switch_while_a_form_is_writing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # O worker da gravacao termina empilhando ou fechando telas: com o outro
        # modo na frente, faria isso na pilha errada. `f2` porque num formulario
        # o `m` e digitado no campo em foco.
        toasts = ToastSpy()
        toasts.install(monkeypatch, AssetFormScreen)
        app = make_app()
        async with app.run_test() as pilot:
            await settle(pilot)
            form = await open_screen(pilot, AssetFormScreen())
            form.writing = True
            await pilot.press("f2")
            await settle(pilot)
            assert app.current_mode == INVESTMENTS
            assert app.screen is form
            assert form.WRITING_MESSAGE in toasts.messages
            form.writing = False
            await pilot.press("f2")
            await settle(pilot)
            assert app.current_mode == SPENDING
