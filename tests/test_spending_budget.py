"""Tests for the monthly budget per group (issue #119).

Through the sync and the test database, with Pluggy's whole category tree; the
bands, the pace and the alerts of ``bogle check`` also over lines built by hand.

The data, with "today" on 2026-11-20 (a month of 30 days; the card from April,
the account from June, each compared from the month after):

====== ================================== ==============================
month  card (Alimentação)                 account (Moradia, fixo)
====== ================================== ==============================
04     supermarket 50
05     supermarket 100
06     supermarket 400                    rent 1500
07     supermarket 500                    rent 1500
08     supermarket 600                    rent 1500
09     supermarket 300                    rent 1500
10     supermarket 700                    rent 1500
11     supermarket 500 (5th), refund -100 rent 1500 (15th)
       (12th), a probable duplicate 44,
       a line marked ignored 77, a
       PENDING 999 on the 25th
====== ================================== ==============================
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg.rows import DictRow

from bogle.domain.errors import ValidationError
from bogle.spending import repository
from bogle.spending.analysis import Coverage
from bogle.spending.budget import (
    NEAR_BAND,
    OVER_BAND,
    BudgetStatus,
    GroupBudget,
    alerts_due,
    budget_status,
    budget_warnings,
    checked_limit,
    evaluate,
    median_spending,
    pending_alerts,
    project,
    record_alerts,
    remove_limit,
    set_limit,
    suggest_limit,
)
from bogle.spending.categories import find_group, remove_group
from bogle.spending.classify import Kind
from bogle.spending.marking import set_kind
from bogle.spending.models import CategoryGroup, ExpenseLine
from bogle.spending.sync import run_sync
from tests.pluggy_fakes import ITEM, NOW, FakePluggy, account, category_tree, item, tx

Conn = psycopg.Connection[DictRow]

CARD = "acc-card"
BANK = "acc-bank"
TODAY = date(2026, 11, 20)

GROCERIES = ("10000000", "Groceries")
HOUSING = ("17000000", "Housing")

D = Decimal


def market(tx_id: str, day: date, amount: str, **kw: Any) -> Any:
    return tx(tx_id, CARD, day, amount, description="MERCADO BOM", category=GROCERIES, **kw)


def rent(tx_id: str, day: date) -> Any:
    return tx(tx_id, BANK, day, "-1500", description="Aluguel", category=HOUSING, at="15:00:00.000")


def local_id(conn: Conn, pluggy_id: str) -> int:
    row = conn.execute("SELECT id FROM spending.transactions WHERE pluggy_id = %s", (pluggy_id,)).fetchone()
    assert row is not None
    return row["id"]


@pytest.fixture
def synced(conn: Conn) -> Conn:
    fake = FakePluggy()
    fake.categories = category_tree()
    fake.add_item(item(), account(CARD, name="Cartão"), account(BANK, kind="BANK", number="12345-6", name="Conta"))
    fake.set_transactions(
        CARD,
        market("apr", date(2026, 4, 10), "50"),
        market("may", date(2026, 5, 10), "100"),
        market("jun", date(2026, 6, 10), "400"),
        market("jul", date(2026, 7, 10), "500"),
        market("aug", date(2026, 8, 10), "600"),
        market("sep", date(2026, 9, 10), "300"),
        market("oct", date(2026, 10, 10), "700"),
        market("nov", date(2026, 11, 5), "500"),
        market("nov-refund", date(2026, 11, 12), "-100", kind="CREDIT", operation="ESTORNO"),
        market("nov-dup", date(2026, 11, 11), "44"),
        market("nov-ignored", date(2026, 11, 13), "77"),
        market("nov-future", date(2026, 11, 25), "999", status="PENDING"),
    )
    fake.set_transactions(BANK, *(rent(f"rent-{month}", date(2026, month, 15)) for month in range(6, 12)))
    report = run_sync(conn, fake, (ITEM,), now=NOW, full=True)
    assert report.failures == []
    set_kind(conn, local_id(conn, "nov-ignored"), Kind.IGNORED, now=NOW)
    conn.execute(
        "INSERT INTO spending.duplicate_suggestions (transaction_id, duplicate_of_id) VALUES (%s, %s)",
        (local_id(conn, "nov-dup"), local_id(conn, "nov")),
    )
    conn.commit()
    return conn


def entry_of(status: BudgetStatus, name: str) -> GroupBudget:
    return next(entry for entry in status.groups if entry.group.name == name)


# ------------------------------------------------------------- do banco


class TestUsed:
    """Criterion: the share used counts exclusions and refunds."""

    def test_the_spending_is_the_month_so_far_with_exclusions_and_refunds(self, synced: Conn) -> None:
        set_limit(synced, "alimentacao", D("500"))
        food = entry_of(budget_status(synced, TODAY), "Alimentação")
        # 500 - 100 de estorno; fora: a duplicata, a ignorada e o PENDING de 25/11.
        assert food.spent == D("400")
        assert food.used == D("0.8")
        assert food.balance == D("100")
        assert food.band == NEAR_BAND

    def test_changing_the_limit_counts_for_the_running_month(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("1000"))
        assert entry_of(budget_status(synced, TODAY), "Alimentação").band is None
        group, stored = set_limit(synced, "Alimentação", D("350"))
        assert (group.name, stored) == ("Alimentação", D("350.00"))
        food = entry_of(budget_status(synced, TODAY), "Alimentação")
        assert (food.limit, food.spent, food.band) == (D("350"), D("400"), OVER_BAND)
        # Um valor so, o atual: nada a recalcular.
        assert repository.budget_limits(synced) == [(food.group, D("350.00"))]

    def test_a_group_without_limit_is_out(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("1000"))
        status = budget_status(synced, TODAY)
        assert [entry.group.name for entry in status.groups] == ["Alimentação"]
        # Moradia gastou 1500 sem limite: nem aviso, nem alerta.
        assert budget_warnings(status, values=True) == []
        assert pending_alerts(synced, TODAY) == []

    def test_nothing_with_a_limit(self, synced: Conn) -> None:
        status = budget_status(synced, TODAY)
        assert status.groups == ()
        assert status.total_used is None

    def test_totals_are_only_the_groups_with_a_limit(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("500"))
        set_limit(synced, "Lazer", D("300"))
        status = budget_status(synced, TODAY)
        assert (status.total_limit, status.total_spent, status.total_balance) == (D("800"), D("400"), D("400"))
        assert status.total_used == D("0.5")
        assert entry_of(status, "Lazer").spent == D("0")


class TestPace:
    """Criterion: a fixed group is out of the pace."""

    def test_a_variable_group_is_projected_to_the_month_end(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("550"))
        food = entry_of(budget_status(synced, TODAY), "Alimentação")
        assert food.projection == D("600")  # 400 em 20 dias, num mes de 30
        assert food.band is None
        assert food.off_pace
        assert budget_warnings(budget_status(synced, TODAY), values=True) == [
            "Orçamento de Alimentação: no ritmo atual, o mês fecha em 600.00, acima de 550.00"
        ]

    def test_a_fixed_group_has_no_projection(self, synced: Conn) -> None:
        set_limit(synced, "Moradia", D("1600"))
        housing = entry_of(budget_status(synced, TODAY), "Moradia")
        assert housing.projection is None
        assert not housing.off_pace
        assert housing.band == NEAR_BAND
        assert budget_warnings(budget_status(synced, TODAY), values=False) == ["Moradia: passou de 80% do limite"]

    def test_the_pace_counts_today(self) -> None:
        assert project(D("100"), date(2026, 2, 1)) == D("2800")
        assert project(D("310"), date(2026, 1, 31)) == D("310")

    def test_the_projection_is_in_cents_and_multiplies_before_dividing(self) -> None:
        # 80 em 3 dias de um mes de 30: 800 exatos, nao 799,99...
        assert project(D("80"), date(2026, 11, 3)) == D("800.00")
        assert str(project(D("100"), date(2026, 11, 7))) == "428.57"
        assert (
            not evaluate([(FOOD, D("800"))], [line("80", date(2026, 11, 3))], COVERAGE, today=date(2026, 11, 3))
            .groups[0]
            .off_pace
        )

    def test_a_projection_that_rounds_to_the_limit_is_not_off_pace(self) -> None:
        # 354,84 em 22 dias de um mes de 31: 500,0018, que em centavos e o limite.
        today = date(2026, 12, 22)
        assert project(D("354.84"), today) == D("500.00")
        status = evaluate([(FOOD, D("500"))], [line("354.84", date(2026, 12, 10))], COVERAGE, today=today)
        assert status.groups[0].projection == D("500.00")
        assert not status.groups[0].off_pace


class TestClosedMonth:
    """A closed month counts whole, against the current limit, and is not projected."""

    OCTOBER = date(2026, 10, 1)

    def test_a_closed_month_counts_to_its_end_and_is_not_projected(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("600"))
        status = budget_status(synced, TODAY, month=self.OCTOBER)
        food = entry_of(status, "Alimentação")
        assert (food.spent, food.projection, food.band) == (D("700"), None, OVER_BAND)
        assert status.closed
        assert status.month == self.OCTOBER
        assert not budget_status(synced, TODAY).closed

    def test_a_closed_month_never_warns_about_the_pace(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("750"))
        status = budget_status(synced, TODAY, month=self.OCTOBER)
        assert not status.groups[0].off_pace
        assert budget_warnings(status, values=False) == ["Alimentação: passou de 80% do limite"]
        assert budget_warnings(status, values=True) == ["Orçamento de Alimentação em 93.33%: 700.00 de 750.00"]

    def test_a_closed_month_is_judged_against_the_current_limit(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("1000"))
        assert entry_of(budget_status(synced, TODAY, month=self.OCTOBER), "Alimentação").band is None
        set_limit(synced, "Alimentação", D("650"))
        assert entry_of(budget_status(synced, TODAY, month=self.OCTOBER), "Alimentação").band == OVER_BAND

    def test_the_running_month_given_explicitly_is_the_default(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("550"))
        assert budget_status(synced, TODAY, month=date(2026, 11, 1)) == budget_status(synced, TODAY)
        assert budget_status(synced, TODAY, month=date(2026, 11, 17)) == budget_status(synced, TODAY)

    def test_a_month_that_has_not_started_is_refused(self, synced: Conn) -> None:
        with pytest.raises(ValidationError, match="Mês 2026-12 ainda não começou"):
            budget_status(synced, TODAY, month=date(2026, 12, 1))
        set_limit(synced, "Alimentação", D("550"))
        with pytest.raises(ValidationError, match="Mês 2026-12 ainda não começou"):
            budget_status(synced, TODAY, month=date(2026, 12, 1))

    def test_a_closed_month_without_limits_is_empty(self, synced: Conn) -> None:
        status = budget_status(synced, TODAY, month=self.OCTOBER)
        assert (status.month, status.groups, status.closed) == (self.OCTOBER, (), True)

    def test_the_whole_closed_month_counts_past_todays_day(self) -> None:
        lines = [line("10", date(2026, 10, 5)), line("20", date(2026, 10, 31)), line("40", date(2026, 11, 3))]
        status = evaluate([(FOOD, D("100"))], lines, COVERAGE, today=date(2026, 11, 20), month=self.OCTOBER)
        assert status.groups[0].spent == D("30")
        assert status.groups[0].projection is None

    def test_bogle_check_still_reads_the_running_month(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("480"))
        [alert] = pending_alerts(synced, TODAY)
        assert alert.month == date(2026, 11, 1)
        assert alert.entry.spent == D("400")


class TestAlerts:
    """Criterion: each band alerts at most once per group and month in ``bogle check``."""

    def test_each_band_once_per_month(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("480"))
        [alert] = pending_alerts(synced, TODAY)
        assert (alert.band, alert.month) == (NEAR_BAND, date(2026, 11, 1))
        assert alert.line == "Orçamento de Alimentação em 83.33%: 400.00 de 480.00"
        record_alerts(synced, [alert])
        assert pending_alerts(synced, TODAY) == []
        # Passou de 100%: a faixa seguinte, uma vez.
        set_limit(synced, "Alimentação", D("390"))
        [over] = pending_alerts(synced, TODAY)
        assert over.band == OVER_BAND
        assert over.line == "Orçamento de Alimentação estourado: 400.00 de 390.00"
        record_alerts(synced, [over])
        assert pending_alerts(synced, TODAY) == []
        # Voltou para 80% e subiu de novo: as duas ja foram avisadas.
        set_limit(synced, "Alimentação", D("480"))
        assert pending_alerts(synced, TODAY) == []
        set_limit(synced, "Alimentação", D("390"))
        assert pending_alerts(synced, TODAY) == []

    def test_straight_to_100_alerts_once_and_records_both(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("300"))
        [alert] = pending_alerts(synced, TODAY)
        assert (alert.band, alert.records) == (OVER_BAND, (NEAR_BAND, OVER_BAND))
        record_alerts(synced, [alert])
        assert repository.budget_alerts_sent(synced, date(2026, 11, 1)) == {
            (alert.entry.group.id, NEAR_BAND),
            (alert.entry.group.id, OVER_BAND),
        }
        set_limit(synced, "Alimentação", D("480"))
        assert pending_alerts(synced, TODAY) == []

    def test_a_new_month_alerts_again(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("300"))
        record_alerts(synced, pending_alerts(synced, date(2026, 10, 31)))  # outubro: 700
        [alert] = pending_alerts(synced, TODAY)
        assert alert.month == date(2026, 11, 1)

    def test_the_pace_is_not_an_alert(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("550"))
        assert pending_alerts(synced, TODAY) == []


class TestLimits:
    def test_removing_the_limit(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("500"))
        assert remove_limit(synced, "alimentação", today=TODAY).name == "Alimentação"
        assert budget_status(synced, TODAY).groups == ()
        with pytest.raises(ValidationError, match="não tem limite"):
            remove_limit(synced, "Alimentação", today=TODAY)

    def test_removing_the_limit_forgets_the_bands_of_the_month(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("300"))
        food = find_group(synced, "Alimentação")
        for month in (date(2026, 10, 1), date(2026, 11, 1)):
            repository.record_budget_alerts(synced, [(food.id, month, NEAR_BAND), (food.id, month, OVER_BAND)])
        synced.commit()
        assert pending_alerts(synced, TODAY) == []
        remove_limit(synced, "Alimentação", today=TODAY)
        # A faixa de outubro fica; as de novembro saem.
        assert repository.budget_alerts_sent(synced, date(2026, 10, 1)) == {(food.id, NEAR_BAND), (food.id, OVER_BAND)}
        assert repository.budget_alerts_sent(synced, date(2026, 11, 1)) == set()
        set_limit(synced, "Alimentação", D("300"))
        [alert] = pending_alerts(synced, TODAY)
        assert alert.band == OVER_BAND

    def test_changing_the_limit_keeps_the_bands(self, synced: Conn) -> None:
        set_limit(synced, "Alimentação", D("300"))
        record_alerts(synced, pending_alerts(synced, TODAY))
        set_limit(synced, "Alimentação", D("350"))
        assert pending_alerts(synced, TODAY) == []

    def test_removing_the_group_removes_its_limit_and_alerts(self, synced: Conn) -> None:
        set_limit(synced, "Lazer", D("100"))
        group = find_group(synced, "Lazer")
        repository.record_budget_alerts(synced, [(group.id, date(2026, 11, 1), NEAR_BAND)])
        synced.commit()
        remove_group(synced, "Lazer", "Outros")
        assert repository.budget_limits(synced) == []
        assert repository.budget_alerts_sent(synced, date(2026, 11, 1)) == set()

    def test_an_unknown_group(self, synced: Conn) -> None:
        with pytest.raises(ValidationError, match="Grupo 'Nada' não encontrado"):
            set_limit(synced, "Nada", D("100"))

    @pytest.mark.parametrize("value", ["0", "-10", "0.004"])
    def test_a_limit_must_be_above_zero(self, value: str) -> None:
        with pytest.raises(ValidationError, match="maior que zero"):
            checked_limit(D(value))

    def test_a_limit_is_kept_in_cents(self) -> None:
        assert checked_limit(D("100.005")) == D("100.01")
        assert checked_limit(D("99.999")) == D("100.00")
        with pytest.raises(ValidationError, match="grande demais"):
            checked_limit(D("1000000000000"))

    def test_the_edges_of_the_largest_limit(self) -> None:
        assert checked_limit(D("999999999999.994")) == D("999999999999.99")
        with pytest.raises(ValidationError, match="grande demais"):
            checked_limit(D("999999999999.995"))

    def test_enormous_values_are_refused_not_crashed(self) -> None:
        with pytest.raises(ValidationError, match="grande demais"):
            checked_limit(D("1e26"))
        with pytest.raises(ValidationError, match="maior que zero"):
            checked_limit(D("-1e26"))


class TestSuggestion:
    def test_the_median_of_the_last_six_whole_months(self, synced: Conn) -> None:
        group, found = suggest_limit(synced, "Alimentação", TODAY)
        assert group.name == "Alimentação"
        # Maio a outubro: 100, 400, 500, 600, 300, 700 (so o cartao gasta em Alimentacao).
        assert (found.value, found.months) == (D("450.00"), 6)

    def test_three_months_are_enough(self, synced: Conn) -> None:
        # Em agosto: julho, junho e maio (abril, o mes de entrada do cartao, fica fora).
        _, found = suggest_limit(synced, "Alimentação", date(2026, 8, 15))
        assert (found.value, found.months) == (D("400.00"), 3)

    def test_an_account_that_never_spent_in_the_group_does_not_shorten_it(self, synced: Conn) -> None:
        # Alimentacao so gastou no cartao (de abril): maio a outubro, mesmo com a conta so de junho.
        _, found = suggest_limit(synced, "Alimentação", TODAY)
        assert found.months == 6

    def test_the_account_of_the_group_sets_the_months(self, synced: Conn) -> None:
        # Moradia so gastou na conta (de junho, comparada de julho): julho a outubro, 1500 em cada.
        _, found = suggest_limit(synced, "Moradia", TODAY)
        assert (found.value, found.months) == (D("1500.00"), 4)
        with pytest.raises(ValidationError, match="Sem 3 meses completos"):
            suggest_limit(synced, "Moradia", date(2026, 8, 15))  # so julho

    def test_a_group_without_spending_takes_the_months_any_account_compares(self, synced: Conn) -> None:
        with pytest.raises(ValidationError, match=r"mediana do gasto de Lazer nos últimos 6 meses é 0\.00"):
            suggest_limit(synced, "Lazer", TODAY)

    def test_fewer_than_three_months_suggest_nothing(self, synced: Conn) -> None:
        with pytest.raises(ValidationError, match="Sem 3 meses completos") as raised:
            suggest_limit(synced, "Alimentação", date(2026, 7, 15))
        assert "bogle spending budget set 'Alimentação' <valor>" in str(raised.value)

    def test_without_accounts(self, conn: Conn) -> None:
        with pytest.raises(ValidationError, match="Sem 3 meses completos"):
            suggest_limit(conn, "Alimentação", TODAY)


# ---------------------------------------------------------- linhas a mao

FOOD = CategoryGroup(1, "Alimentação", "variavel")
HOME = CategoryGroup(2, "Moradia", "fixo")
COVERAGE = Coverage({1: date(2026, 1, 1)})


def line(value: str, day: date = date(2026, 11, 10), group: CategoryGroup = FOOD, account_id: int = 1) -> ExpenseLine:
    return ExpenseLine(
        account_id=account_id,
        local_date=day,
        value=D(value),
        category_id=None,
        category=None,
        group=group,
        merchant="Loja",
    )


class TestBands:
    @pytest.mark.parametrize(
        ("spent", "band"), [("799.99", None), ("800", NEAR_BAND), ("1000", NEAR_BAND), ("1000.01", OVER_BAND)]
    )
    def test_the_edges(self, spent: str, band: int | None) -> None:
        status = evaluate([(FOOD, D("1000"))], [line(spent)], COVERAGE, today=date(2026, 11, 30))
        assert status.groups[0].band == band

    def test_lines_outside_the_month_or_the_coverage_do_not_count(self) -> None:
        lines = [
            line("100"),
            line("50", date(2026, 10, 31)),
            line("70", date(2026, 11, 21)),
            line("30", account_id=2),  # conta sem cobertura
        ]
        status = evaluate([(FOOD, D("1000"))], lines, COVERAGE, today=date(2026, 11, 20))
        assert status.groups[0].spent == D("100")

    def test_over_the_limit_the_pace_says_nothing_more(self) -> None:
        status = evaluate([(FOOD, D("100"))], [line("150")], COVERAGE, today=date(2026, 11, 10))
        assert not status.groups[0].off_pace
        assert budget_warnings(status, values=True) == ["Orçamento de Alimentação estourado: 150.00 de 100.00"]
        assert budget_warnings(status, values=False) == ["Alimentação: limite estourado"]

    def test_near_and_off_pace_in_one_line(self) -> None:
        status = evaluate([(FOOD, D("100")), (HOME, D("10"))], [line("85")], COVERAGE, today=date(2026, 11, 15))
        assert budget_warnings(status, values=True) == [
            "Orçamento de Alimentação em 85.00%: 85.00 de 100.00; no ritmo atual, o mês fecha em 170.00"
        ]
        assert budget_warnings(status, values=False) == [
            "Alimentação: passou de 80% do limite; a projeção passa do limite"
        ]


class TestAlertsDue:
    def entry(self, spent: str) -> BudgetStatus:
        return evaluate([(FOOD, D("100"))], [line(spent)], COVERAGE, today=date(2026, 11, 30))

    def test_near(self) -> None:
        [alert] = alerts_due(self.entry("90"), set())
        assert (alert.band, alert.records) == (NEAR_BAND, (NEAR_BAND,))
        assert alerts_due(self.entry("90"), {(FOOD.id, NEAR_BAND)}) == []

    def test_over_after_near(self) -> None:
        [alert] = alerts_due(self.entry("120"), {(FOOD.id, NEAR_BAND)})
        assert alert.band == OVER_BAND
        assert alerts_due(self.entry("120"), {(FOOD.id, NEAR_BAND), (FOOD.id, OVER_BAND)}) == []

    def test_below_both(self) -> None:
        assert alerts_due(self.entry("79"), set()) == []


class TestMedianSpending:
    """The sample is held back only by the accounts that spent in the group."""

    # O cartao desde janeiro (comparado de fevereiro); a conta desde julho (comparada de agosto).
    TWO = Coverage({1: date(2026, 1, 1), 2: date(2026, 7, 1)})
    NOW = date(2026, 11, 20)

    def rent(self, month: int, account_id: int = 2, value: str = "1500") -> ExpenseLine:
        return line(value, date(2026, month, 15), HOME, account_id)

    def test_a_group_of_the_newer_account_has_three_months(self) -> None:
        # Cartao desde janeiro, aluguel na conta desde julho, hoje em novembro: agosto, setembro e outubro.
        lines = [self.rent(month) for month in range(7, 11)]
        found = median_spending(lines, self.TWO, HOME, today=self.NOW)
        assert found is not None
        assert (found.value, found.months) == (D("1500.00"), 3)

    def test_a_group_of_the_older_account_has_six(self) -> None:
        lines = [line("100", date(2026, month, 10), FOOD) for month in range(5, 11)]
        found = median_spending(lines, self.TWO, FOOD, today=self.NOW)
        assert found is not None
        assert (found.value, found.months) == (D("100.00"), 6)

    def test_a_group_in_both_accounts_is_held_by_the_newer(self) -> None:
        lines = [line("50", date(2026, month, 10), HOME, 1) for month in range(5, 11)]
        lines += [self.rent(month, value="100") for month in range(7, 11)]
        found = median_spending(lines, self.TWO, HOME, today=self.NOW)
        assert found is not None
        assert (found.value, found.months) == (D("150.00"), 3)

    def test_a_month_of_the_sample_without_spending_is_zero(self) -> None:
        lines = [line("100", date(2026, 10, 10), FOOD)]
        found = median_spending(lines, self.TWO, FOOD, today=self.NOW)
        assert found is not None
        assert (found.value, found.months) == (D("0.00"), 6)

    def test_without_spending_the_months_are_those_any_account_compares(self) -> None:
        found = median_spending([], self.TWO, FOOD, today=self.NOW)
        assert found is not None
        assert (found.value, found.months) == (D("0.00"), 6)

    def test_too_few_months(self) -> None:
        assert median_spending([self.rent(9)], self.TWO, HOME, today=date(2026, 10, 20)) is None
        assert median_spending([], Coverage({}), HOME, today=self.NOW) is None
