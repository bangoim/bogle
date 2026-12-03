"""Tests for the Gastos services of the TUI (issue #120).

Against the real ``bogle_test`` database, like ``test_tui_services.py``: the data
is the card and the account of ``test_spending_bills.py`` (the card closes on the
3rd and is due on the 10th; the account has a salary of 5000 on the 1st, from
August), synced and read back through :mod:`bogle.tui.services`.
"""

from __future__ import annotations

import decimal
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, override

import psycopg
import pytest
from psycopg.rows import DictRow

from bogle.data.pluggy import CONFIG_VARS
from bogle.settings import SPENDING_LAST_SYNC_AT, set_value
from bogle.spending.analysis import month_summary
from bogle.spending.bills import bills_overview
from bogle.spending.budget import budget_status, set_limit
from bogle.spending.sync import run_sync
from bogle.tui import services
from tests.pluggy_fakes import ITEM, NOW, FakePluggy, account, category_tree, item, tx
from tests.test_spending_bills import BANK, CARD, SALARY, history

Conn = psycopg.Connection[DictRow]

TODAY = date(2026, 11, 28)
D = Decimal


@pytest.fixture
def synced(conn: Conn) -> Conn:
    fake = FakePluggy()
    fake.categories = category_tree()
    fake.add_item(item(), account(CARD, name="Cartão"), account(BANK, kind="BANK", number="12345-6", name="Conta"))
    lines, bills = history()
    fake.set_transactions(CARD, *lines)
    fake.set_bills(CARD, *bills)
    fake.set_transactions(
        BANK,
        *(
            tx(f"salary-{month}", BANK, date(2026, month, 1), "5000", kind="CREDIT", category=SALARY, at="15:00:00.000")
            for month in (8, 9, 10, 11)
        ),
    )
    report = run_sync(conn, fake, (ITEM,), now=NOW, full=True)
    assert report.failures == []
    conn.commit()
    return conn


def only_the_account(conn: Conn, *, with_salary: bool) -> None:
    """The checking account alone: no card, and (or not) a transaction."""
    fake = FakePluggy()
    fake.categories = category_tree()
    fake.add_item(item(), account(BANK, kind="BANK", number="12345-6", name="Conta"))
    if with_salary:
        fake.set_transactions(
            BANK, tx("salary", BANK, date(2026, 11, 1), "5000", kind="CREDIT", category=SALARY, at="15:00:00.000")
        )
    run_sync(conn, fake, (ITEM,), now=NOW, full=True)
    conn.commit()


class TestSpendingOverview:
    def test_without_accounts(self, conn: Conn) -> None:
        overview = services.load_spending_overview(today=TODAY)
        assert overview == services.SpendingOverview(
            today=TODAY,
            month=date(2026, 11, 1),
            first_month=None,
            last_synced_at=None,
            has_accounts=False,
            summary=None,
            budget=None,
        )

    def test_the_running_month_is_what_the_domain_says(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("500"))
        synced.commit()
        overview = services.load_spending_overview(today=TODAY)
        assert overview.summary == month_summary(synced, today=TODAY)
        assert overview.budget == budget_status(synced, TODAY)
        assert (overview.today, overview.month) == (TODAY, date(2026, 11, 1))
        assert overview.first_month == date(2026, 8, 1)
        assert overview.last_synced_at == NOW
        assert overview.has_accounts

    def test_the_open_bill_of_the_card(self, synced: Conn) -> None:
        [opened] = services.load_spending_overview(today=TODAY).open_bills
        [card] = bills_overview(synced, today=TODAY).cards
        assert card.open is not None
        assert opened == services.OpenBill(
            card="Cartão",
            total=card.open.total,
            purchases=card.open.purchases,
            closing=date(2026, 12, 3),
            due=date(2026, 12, 10),
            estimated=True,
        )
        # bakery 80, fridge 3/3 100, course 2/10 50 e sneakers 1/4 75, tudo lancado ate hoje.
        assert (opened.total, opened.purchases) == (D("305"), 4)

    def test_a_closed_month_has_no_open_bill_and_no_projection(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("500"))
        synced.commit()
        overview = services.load_spending_overview(date(2026, 10, 1), today=TODAY)
        assert overview.month == date(2026, 10, 1)
        assert overview.open_bills == ()
        assert overview.summary is not None
        assert (overview.summary.month, overview.summary.partial) == (date(2026, 10, 1), False)
        assert overview.budget is not None
        assert overview.budget.closed
        assert [entry.projection for entry in overview.budget.groups] == [None]

    @pytest.mark.parametrize("month", [None, date(2026, 10, 1)])
    def test_the_budget_and_the_groups_agree_on_what_a_group_spent(self, synced: Conn, month: date | None) -> None:
        # As duas tabelas da tela mostram o gasto do grupo com limite, por dois
        # caminhos do dominio: no mes corrente e num mes fechado, o numero e o mesmo.
        # Compras e o grupo com gasto nos dois meses do fixture.
        set_limit(synced, "Compras", D("500"))
        synced.commit()
        overview = services.load_spending_overview(month, today=TODAY)
        assert overview.summary is not None
        assert overview.budget is not None
        by_group = {entry.group.id: entry.value for entry in overview.summary.groups}
        [entry] = overview.budget.groups
        assert entry.spent > 0
        assert entry.spent == by_group[entry.group.id]

    def test_a_month_before_the_coverage_is_held_at_the_first(self, synced: Conn) -> None:
        overview = services.load_spending_overview(date(2026, 1, 1), today=TODAY)
        assert overview.month == overview.first_month == date(2026, 8, 1)
        assert overview.summary is not None
        assert overview.summary.month == date(2026, 8, 1)

    def test_a_month_ahead_is_held_at_the_running_one(self, synced: Conn) -> None:
        overview = services.load_spending_overview(date(2027, 1, 1), today=TODAY)
        assert overview.month == date(2026, 11, 1)
        assert overview.summary == month_summary(synced, today=TODAY)
        assert overview.open_bills

    def test_a_day_of_the_month_is_the_month(self, synced: Conn) -> None:
        assert services.load_spending_overview(date(2026, 10, 17), today=TODAY).month == date(2026, 10, 1)

    def test_without_a_card_there_is_no_bill_line_and_no_error(self, conn: Conn) -> None:
        only_the_account(conn, with_salary=True)
        overview = services.load_spending_overview(today=TODAY)
        assert overview.summary is not None
        assert overview.open_bills == ()

    def test_accounts_without_transactions(self, conn: Conn) -> None:
        only_the_account(conn, with_salary=False)
        overview = services.load_spending_overview(today=TODAY)
        assert overview.has_accounts
        assert (overview.summary, overview.budget, overview.first_month) == (None, None, None)
        assert overview.month == date(2026, 11, 1)

    def test_today_is_the_day_in_sao_paulo(self, conn: Conn, monkeypatch: pytest.MonkeyPatch) -> None:
        class Frozen(datetime):
            @override
            @classmethod
            def now(cls, tz: Any = None) -> Frozen:
                return cls(2026, 12, 1, 1, 30, tzinfo=UTC).astimezone(tz)

        monkeypatch.setattr(services, "datetime", Frozen)
        overview = services.load_spending_overview()
        assert overview.today == date(2026, 11, 30)
        assert overview.month == date(2026, 11, 1)


class TestAutoSync:
    def test_within_a_day_of_the_last_sync_nothing_runs(self, conn: Conn) -> None:
        set_value(conn, SPENDING_LAST_SYNC_AT, datetime.now(UTC) - timedelta(hours=1))
        conn.commit()
        outcome = services.auto_sync_spending()
        assert (outcome.ran, outcome.notice) == (False, None)

    def test_without_pluggy_configured_it_says_so_and_does_not_raise(
        self, conn: Conn, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in CONFIG_VARS:
            monkeypatch.setenv(name, "")
        outcome = services.auto_sync_spending()
        assert outcome.ran is False
        assert outcome.notice is not None
        assert outcome.notice.startswith("gastos não sincronizados (")

    def test_a_failure_the_domain_does_not_expect_is_a_notice_not_a_crash(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Um valor da Pluggy que o parser nao aguenta (#150, #151) escapa do
        # sync_if_due; no worker da TUI, a excecao fecharia o app.
        def broken(**_: Any) -> None:
            raise decimal.Overflow

        monkeypatch.setattr(services, "sync_if_due", broken)
        outcome = services.auto_sync_spending()
        assert outcome.ran is False
        assert outcome.notice == "gastos não sincronizados (Overflow)"
