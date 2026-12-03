"""Tests for the base screen of the Gastos mode (issue #120): the month's panel,
the month selector, the loads and the automatic sync.

The services are faked (no database, no Pluggy); the values expected are the
ones the shared formatters give over the fakes of :mod:`tests.tui_fakes`.
"""

from __future__ import annotations

import threading
from datetime import date
from decimal import Decimal
from typing import Any

import psycopg
import pytest

from bogle.error_messages import DATABASE_HINT
from bogle.format import MASK
from bogle.spending.analysis import CategorySpending, GroupSpending, month_end
from bogle.spending.budget import GroupBudget
from bogle.spending.models import AutoSync, CategoryGroup, SyncReport
from bogle.spending.sync import NO_ACCOUNTS
from bogle.tui import services
from bogle.tui.modes import INVESTMENTS, SPENDING
from bogle.tui.screens.help import HelpModal
from bogle.tui.screens.spending_home import SpendingHomeScreen, _bill_line
from bogle.tui.screens.status import StatusScreen
from bogle.tui.widgets.metric import Metric
from tests.test_tui_polish import footer_width
from tests.tui_fakes import (
    FOOD,
    SPENDING_TODAY,
    ToastSpy,
    make_app,
    make_budget_status,
    make_month_summary,
    make_spending_overview,
    settle,
    stub_services,
)

JUNE = date(2026, 6, 1)
OCTOBER = date(2026, 10, 1)
NOVEMBER = date(2026, 11, 1)


@pytest.fixture(autouse=True)
def _services(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_services(monkeypatch)


def use_overview(monkeypatch: pytest.MonkeyPatch, overview: Any) -> None:
    monkeypatch.setattr(services, "load_spending_overview", lambda *_, **__: overview)


class Loads:
    """Stands in for ``load_spending_overview``: answers per month and records the months asked for."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, error: Exception | None = None) -> None:
        self.months: list[date | None] = []
        self.error = error
        self.gate: threading.Event | None = None
        monkeypatch.setattr(services, "load_spending_overview", self.load)

    def load(self, month: date | None = None, **_: Any) -> services.SpendingOverview:
        self.months.append(month)
        if self.gate is not None:
            self.gate.wait(5)
        if self.error is not None:
            raise self.error
        shown = min(max(month or NOVEMBER, JUNE), NOVEMBER)
        running = shown == NOVEMBER
        return make_spending_overview(
            month=shown,
            summary=make_month_summary(
                month=shown, partial=running, until=SPENDING_TODAY if running else month_end(shown)
            ),
            budget=make_budget_status(month=shown),
            open_bills=make_spending_overview().open_bills if running else (),
        )


class SyncSpy:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, outcome: AutoSync) -> None:
        self.calls = 0
        self.outcome = outcome
        monkeypatch.setattr(services, "auto_sync_spending", self.run)

    def run(self) -> AutoSync:
        self.calls += 1
        return self.outcome


def headline(screen: SpendingHomeScreen) -> Metric:
    return screen.query_one("#spending-headline", Metric)


def title(screen: SpendingHomeScreen) -> str:
    return str(screen.query_one("#spending-summary").border_title)


def visible(screen: SpendingHomeScreen, block: str) -> bool:
    return screen.query_one(f"#{block}").display


async def gastos(pilot: Any) -> SpendingHomeScreen:
    await settle(pilot)
    screen = pilot.app.screen
    assert isinstance(screen, SpendingHomeScreen)
    return screen


class TestSummary:
    @pytest.mark.asyncio
    async def test_the_title_says_the_month_the_day_and_how_fresh_the_data_is(self) -> None:
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            assert title(await gastos(pilot)) == "Gastos de 2026-11 até o dia 20 - dados até 20/11 08:00"

    @pytest.mark.asyncio
    async def test_without_a_sync_the_title_has_no_freshness(self, monkeypatch: pytest.MonkeyPatch) -> None:
        use_overview(monkeypatch, make_spending_overview(last_synced_at=None))
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            assert title(await gastos(pilot)) == "Gastos de 2026-11 até o dia 20"

    @pytest.mark.asyncio
    async def test_with_limits_the_headline_is_what_fits_in_the_budget(self) -> None:
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert (headline(screen).caption, headline(screen).value) == ("Cabe no orçamento", "100.00")

    @pytest.mark.asyncio
    async def test_without_limits_the_headline_is_the_leftover_and_it_is_not_said_twice(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        use_overview(monkeypatch, make_spending_overview(budget=make_budget_status(groups=())))
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert (headline(screen).caption, headline(screen).value) == ("Sobra do mês", "+3,100.00")
            assert screen.month_line == "O mês em uma conta: entrou 5,000.00; fixos 1,500.00; variável 400.00."
            assert not visible(screen, "spending-budget")
            assert not visible(screen, "spending-warnings")
            assert screen.budget_rows == []
            assert screen.warnings == ""

    @pytest.mark.asyncio
    async def test_with_limits_the_month_line_keeps_the_leftover(self) -> None:
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert screen.month_line == (
                "O mês em uma conta: entrou 5,000.00; fixos 1,500.00; variável 400.00; sobra +3,100.00."
            )

    @pytest.mark.asyncio
    async def test_the_budget_table_leaves_the_total_balance_to_the_headline(self) -> None:
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert screen.budget_rows == [
                ("Alimentação", "500.00", "400.00", "80.00%", "100.00", "600.00"),
                ("Total", "500.00", "400.00", "80.00%", "", ""),
            ]

    @pytest.mark.asyncio
    async def test_the_warnings_are_numbered_and_name_no_values(self) -> None:
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert screen.warnings == ("Atenção:\n1. Alimentação: passou de 80% do limite; a projeção passa do limite")

    @pytest.mark.asyncio
    async def test_no_warning_hides_the_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calm = make_budget_status(groups=(GroupBudget(FOOD, Decimal("1000"), Decimal("100"), Decimal("150")),))
        use_overview(monkeypatch, make_spending_overview(budget=calm))
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert not visible(screen, "spending-warnings")
            assert visible(screen, "spending-budget")

    @pytest.mark.asyncio
    async def test_the_open_bill_of_the_card(self) -> None:
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert screen.bills == (
                "Fatura aberta de Cartão: 305.00 em 4 compras; fecha em 13 dias (2026-12-03), "
                "vence em 2026-12-10 (datas estimadas)."
            )

    @pytest.mark.asyncio
    async def test_no_card_hides_the_bills(self, monkeypatch: pytest.MonkeyPatch) -> None:
        use_overview(monkeypatch, make_spending_overview(open_bills=()))
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert screen.bills == ""
            assert not visible(screen, "spending-bills")

    @pytest.mark.asyncio
    async def test_the_spending_by_group_has_only_groups(self) -> None:
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert screen.group_headers == ("Grupo", "No mês", "Média até o dia 20", "Variação")
            assert screen.group_rows == [
                ("Moradia (fixo)", "1,500.00", "-", "-"),
                ("Alimentação", "400.00", "350.00", "+14.29%"),
                ("Total", "1,900.00", "-", "-"),
            ]

    @pytest.mark.asyncio
    async def test_without_months_to_compare_the_groups_have_two_columns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        use_overview(monkeypatch, make_spending_overview(summary=make_month_summary(compared=())))
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert screen.group_headers == ("Grupo", "No mês")
            assert screen.group_rows[-1] == ("Total", "1,900.00")

    @pytest.mark.asyncio
    async def test_a_closed_month_is_judged_by_the_balance_and_has_no_bill(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        closed = make_month_summary(
            month=OCTOBER, partial=False, until=date(2026, 10, 31), total_average=Decimal("1800")
        )
        use_overview(
            monkeypatch,
            make_spending_overview(
                month=OCTOBER,
                summary=closed,
                budget=make_budget_status(month=OCTOBER, groups=(_closed_food(),)),
                open_bills=(),
            ),
        )
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert title(screen) == "Gastos de 2026-10 - dados até 20/11 08:00"
            assert headline(screen).caption == "Saldo do orçamento"
            assert screen.group_headers[2] == "Média de 3 meses"
            assert screen.group_rows[-1] == ("Total", "1,900.00", "1,800.00", "+5.56%")
            # Sem projecao em mes fechado: a coluna inteira sai, nao fica vazia.
            assert screen.budget_rows[0] == ("Alimentação", "500.00", "450.00", "90.00%", "50.00")
            assert not visible(screen, "spending-bills")

    @pytest.mark.asyncio
    async def test_a_name_with_brackets_is_text_not_markup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        odd = CategoryGroup(9, "Casa[/]", "variavel")
        summary = make_month_summary(
            groups=(GroupSpending(odd, Decimal("10"), None, (CategorySpending(None, "x", Decimal("10"), None),)),),
            total=Decimal("10"),
        )
        bill = services.OpenBill("Cartão[/]", Decimal("1"), 1, date(2026, 12, 3), date(2026, 12, 10), estimated=False)
        budget = make_budget_status(groups=(GroupBudget(odd, Decimal("20"), Decimal("10"), None),))
        use_overview(monkeypatch, make_spending_overview(summary=summary, budget=budget, open_bills=(bill,)))
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert screen.group_rows[0][0] == "Casa[/]"
            assert screen.budget_rows[0][0] == "Casa[/]"
            assert screen.bills.startswith("Fatura aberta de Cartão[/]: 1.00 em 1 compra; fecha em 13 dias")

    @pytest.mark.asyncio
    async def test_the_help_explains_how_to_read_the_panel(self) -> None:
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            await pilot.press("f1")
            await settle(pilot)
            modal = app.screen
            assert isinstance(modal, HelpModal)
            assert "Cabe no orçamento: soma dos limites" in modal.notes
            assert "Mês fechado: julgado pelo limite atual" in modal.notes


def _closed_food() -> Any:
    return GroupBudget(FOOD, Decimal("500"), Decimal("450"), None)


class TestPureLines:
    def test_a_bill_that_closes_tomorrow_and_one_purchase(self) -> None:
        bill = services.OpenBill("Cartão", Decimal("80"), 1, date(2026, 11, 21), date(2026, 11, 28), estimated=False)
        assert _bill_line(bill, SPENDING_TODAY) == (
            "Fatura aberta de Cartão: 80.00 em 1 compra; fecha amanhã (2026-11-21), vence em 2026-11-28."
        )


class TestEmpty:
    @pytest.mark.asyncio
    async def test_without_accounts_it_says_what_the_cli_says(self, monkeypatch: pytest.MonkeyPatch) -> None:
        use_overview(
            monkeypatch,
            make_spending_overview(
                first_month=None, last_synced_at=None, has_accounts=False, summary=None, budget=None, open_bills=()
            ),
        )
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert screen.note == NO_ACCOUNTS
            assert title(screen) == "Gastos"
            assert not headline(screen).display
            assert not visible(screen, "spending-groups")

    @pytest.mark.asyncio
    async def test_accounts_without_transactions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        use_overview(
            monkeypatch,
            make_spending_overview(first_month=None, summary=None, budget=None, open_bills=()),
        )
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert screen.note == "Nenhuma transação nas contas de gastos ainda."
            assert title(screen) == "Gastos - dados até 20/11 08:00"
            assert not headline(screen).display


class TestMonthSelector:
    @pytest.mark.asyncio
    async def test_the_left_bracket_goes_back_a_month(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            await pilot.press("[")
            await settle(pilot)
            assert loads.months == [None, OCTOBER]
            assert app.spending.month == OCTOBER
            assert title(screen).startswith("Gastos de 2026-10 - ")

    @pytest.mark.asyncio
    async def test_two_presses_go_back_two_months(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            await pilot.press("[")
            await settle(pilot)
            await pilot.press("[")
            await settle(pilot)
            assert loads.months == [None, OCTOBER, date(2026, 9, 1)]

    @pytest.mark.asyncio
    async def test_coming_back_to_the_running_month_follows_it_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            await pilot.press("[")
            await settle(pilot)
            await pilot.press("]")
            await settle(pilot)
            assert loads.months == [None, OCTOBER, None]
            assert app.spending.month is None

    @pytest.mark.asyncio
    async def test_it_stops_at_the_running_month(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            await pilot.press("]")
            await settle(pilot)
            assert loads.months == [None]

    @pytest.mark.asyncio
    async def test_it_stops_at_the_first_month_with_data(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            for _ in range(7):  # nov -> jun sao cinco; os outros dois nao andam
                await pilot.press("[")
                await settle(pilot)
            assert loads.months == [None, OCTOBER, date(2026, 9, 1), date(2026, 8, 1), date(2026, 7, 1), JUNE]
            assert app.spending.month == JUNE

    @pytest.mark.asyncio
    async def test_nothing_moves_before_the_first_load(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch)
        loads.gate = threading.Event()
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("[")
            await pilot.pause()
            loads.gate.set()
            await settle(pilot)
            assert loads.months == [None]
            assert app.spending.month is None

    @pytest.mark.asyncio
    async def test_nothing_moves_after_a_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch, error=psycopg.OperationalError("connection refused"))
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            await pilot.press("[")
            await settle(pilot)
            assert loads.months == [None]

    @pytest.mark.asyncio
    async def test_the_month_survives_a_visit_to_the_other_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            await pilot.press("[")
            await settle(pilot)
            await pilot.press("m")
            await settle(pilot)
            await pilot.press("m")
            await settle(pilot)
            assert app.screen is screen
            assert app.spending.month == OCTOBER
            assert title(screen).startswith("Gastos de 2026-10 - ")
            assert loads.months == [None, OCTOBER]


class TestReload:
    @pytest.mark.asyncio
    async def test_r_rereads_the_database(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            await pilot.press("r")
            await settle(pilot)
            assert loads.months == [None, None]

    @pytest.mark.asyncio
    async def test_the_first_entry_loads_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            assert loads.months == [None]

    @pytest.mark.asyncio
    async def test_switching_modes_does_not_reload(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            await pilot.press("m")
            await settle(pilot)
            await pilot.press("m")
            await settle(pilot)
            assert loads.months == [None]

    @pytest.mark.asyncio
    async def test_the_help_does_not_reload(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            await pilot.press("f1")
            await settle(pilot)
            await pilot.press("f1")
            await settle(pilot)
            assert loads.months == [None]

    @pytest.mark.asyncio
    async def test_coming_back_from_a_screen_it_opened_reloads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            screen._open(StatusScreen())
            await settle(pilot)
            assert loads.months == [None]
            await pilot.press("escape")
            await settle(pilot)
            assert loads.months == [None, None]


class TestAutoSync:
    @pytest.mark.asyncio
    async def test_a_sync_that_ran_reloads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch)
        SyncSpy(monkeypatch, AutoSync(ran=True))
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            assert loads.months == [None, None]

    @pytest.mark.asyncio
    async def test_a_sync_that_did_not_run_does_not(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch)
        SyncSpy(monkeypatch, AutoSync(ran=False))
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            assert loads.months == [None]

    @pytest.mark.asyncio
    async def test_a_notice_is_a_warning_toast(self, monkeypatch: pytest.MonkeyPatch) -> None:
        notice = "gastos não sincronizados (sem configuração); dados de 20/11 08:00"
        SyncSpy(monkeypatch, AutoSync(ran=False, notice=notice, problem=notice))
        toasts = ToastSpy()
        toasts.install(monkeypatch, SpendingHomeScreen)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            assert toasts.severity_of("gastos não sincronizados") == "warning"

    @pytest.mark.asyncio
    async def test_without_a_notice_there_is_no_toast(self, monkeypatch: pytest.MonkeyPatch) -> None:
        SyncSpy(monkeypatch, AutoSync(ran=True))
        toasts = ToastSpy()
        toasts.install(monkeypatch, SpendingHomeScreen)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            assert toasts.calls == []

    @pytest.mark.asyncio
    async def test_it_runs_once_per_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        spy = SyncSpy(monkeypatch, AutoSync(ran=False))
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            await pilot.press("m")
            await settle(pilot)
            await pilot.press("m")
            await settle(pilot)
            await pilot.press("r")
            await settle(pilot)
            assert spy.calls == 1

    @pytest.mark.asyncio
    async def test_the_investments_mode_never_syncs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        spy = SyncSpy(monkeypatch, AutoSync(ran=False))
        app = make_app(INVESTMENTS)
        async with app.run_test() as pilot:
            await settle(pilot)
            assert spy.calls == 0


class TestFailures:
    @pytest.mark.asyncio
    async def test_a_database_that_is_down_is_a_toast_and_a_note(self, monkeypatch: pytest.MonkeyPatch) -> None:
        Loads(monkeypatch, error=psycopg.OperationalError("connection refused"))
        toasts = ToastSpy()
        toasts.install(monkeypatch, SpendingHomeScreen)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert screen.note == DATABASE_HINT
            assert toasts.severity_of(DATABASE_HINT) == "error"
            assert headline(screen).value == "-"
            assert screen.overview is None

    @pytest.mark.asyncio
    async def test_the_privacy_toggle_does_not_undo_a_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        Loads(monkeypatch, error=psycopg.OperationalError("connection refused"))
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            await pilot.press("h")
            await settle(pilot)
            assert screen.note == DATABASE_HINT
            assert headline(screen).value == "-"
            assert screen.group_rows == []


class TestHiddenAmounts:
    @pytest.mark.asyncio
    async def test_h_masks_the_money_and_keeps_the_percentages(self) -> None:
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            await pilot.press("h")
            await settle(pilot)
            assert headline(screen).value == MASK
            assert screen.budget_rows == [
                ("Alimentação", MASK, MASK, "80.00%", MASK, MASK),
                ("Total", MASK, MASK, "80.00%", "", ""),
            ]
            assert MASK in screen.month_line
            assert MASK in screen.bills

    @pytest.mark.asyncio
    async def test_hidden_in_investimentos_arrives_hidden_here(self) -> None:
        app = make_app(INVESTMENTS)
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("h")
            await settle(pilot)
            await pilot.press("m")
            screen = await gastos(pilot)
            assert headline(screen).value == MASK
            assert screen.group_rows[0][1] == MASK


class TestLayout:
    @pytest.mark.asyncio
    async def test_the_footer_fits_in_eighty_columns(self) -> None:
        app = make_app(SPENDING)
        async with app.run_test(size=(80, 24)) as pilot:
            screen = await gastos(pilot)
            assert footer_width(screen) <= 80

    @pytest.mark.asyncio
    async def test_the_help_lists_the_month_keys_and_the_other_mode(self) -> None:
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            await pilot.press("f1")
            await settle(pilot)
            modal = app.screen
            assert isinstance(modal, HelpModal)
            keys = dict(modal.shortcuts)
            assert keys["[ ]"] == "Mês"
            assert keys["m f2"] == "Investimentos"


class TestOverBudget:
    @pytest.mark.asyncio
    async def test_over_the_budget_the_headline_says_by_how_much(self, monkeypatch: pytest.MonkeyPatch) -> None:
        over = GroupBudget(FOOD, Decimal("500"), Decimal("700"), Decimal("1050"))
        use_overview(monkeypatch, make_spending_overview(budget=make_budget_status(groups=(over,))))
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            # "Cabe no orçamento -200.00" leria ao contrario.
            assert (headline(screen).caption, headline(screen).value) == ("Passou do orçamento", "200.00")

    @pytest.mark.asyncio
    async def test_hidden_over_the_budget_is_masked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        over = GroupBudget(FOOD, Decimal("500"), Decimal("700"), Decimal("1050"))
        use_overview(monkeypatch, make_spending_overview(budget=make_budget_status(groups=(over,))))
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            await pilot.press("h")
            await settle(pilot)
            assert headline(screen).value == MASK


class TestNoSpending:
    @pytest.mark.asyncio
    async def test_a_month_without_spending_has_no_group_table(self, monkeypatch: pytest.MonkeyPatch) -> None:
        empty = make_month_summary(groups=(), total=Decimal("0"), fixed=Decimal("0"), variable=Decimal("0"))
        use_overview(monkeypatch, make_spending_overview(summary=empty))
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            # Um "Total 0.00" sozinho repetiria a linha do mes.
            assert (screen.group_headers, screen.group_rows) == ((), [])
            assert not visible(screen, "spending-groups")


class TestStateDuringALoad:
    @pytest.mark.asyncio
    async def test_a_redraw_while_a_month_loads_keeps_the_month_asked_for(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        loads = Loads(monkeypatch)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            loads.gate = threading.Event()
            await pilot.press("left_square_bracket")
            await pilot.pause()
            # O toggle de privacidade redesenha o mes que esta na tela (novembro);
            # isso nao pode desfazer o outubro que acabou de ser pedido.
            await pilot.press("h")
            await pilot.pause()
            assert app.spending.month == OCTOBER
            loads.gate.set()
            await settle(pilot)
            assert screen.overview is not None
            assert screen.overview.month == OCTOBER
            assert app.spending.month == OCTOBER

    @pytest.mark.asyncio
    async def test_reloading_an_empty_panel_shows_that_it_is_loading(self, monkeypatch: pytest.MonkeyPatch) -> None:
        gate = threading.Event()
        answers = [make_spending_overview(has_accounts=False, summary=None, budget=None, first_month=None)]

        def load(month: date | None = None, **_: Any) -> services.SpendingOverview:
            if answers:
                return answers.pop()
            gate.wait(5)
            return make_spending_overview()

        monkeypatch.setattr(services, "load_spending_overview", load)
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            screen = await gastos(pilot)
            assert not headline(screen).display
            await pilot.press("r")
            await pilot.pause()
            assert headline(screen).display
            assert headline(screen).value == "..."
            gate.set()
            await settle(pilot)
            assert headline(screen).value == "100.00"


class TestAutoSyncThatStoredNothing:
    @pytest.mark.asyncio
    async def test_a_sync_that_ran_but_stored_no_account_does_not_reload(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loads = Loads(monkeypatch)
        SyncSpy(monkeypatch, AutoSync(ran=True, report=SyncReport()))
        app = make_app(SPENDING)
        async with app.run_test() as pilot:
            await gastos(pilot)
            assert loads.months == [None]
