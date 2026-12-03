"""Monthly budget per category group (issue #119).

Only local logic over what #116 and #117 already store: a group may have one
monthly limit (``spending.budgets``); a group without one is out of the budget
and never warns. The limit is the current one, no history: changing it counts
for the running month as it stands, with nothing recalculated.

The rules:

- The month's spending of a group is what :mod:`bogle.spending.analysis` sums
  for it: the lines of ``spending.expenses`` (exclusions and refunds already
  applied) from the 1st of the month up to today, of the accounts that cover
  it. The month is the running one unless asked otherwise (the TUI browses the
  past ones): a closed month counts whole, against the current limit, and is
  not projected. A month that has not started is refused.
- Two bands: near the limit from :data:`NEAR` of it used, over it above the
  limit (exactly the limit is still near).
- The pace: only for variable groups (a fixed one falls on a set day), the
  spending so far spread over the days gone and carried to the end of the month.
  A projection above the limit warns; a group already over says it already.
- ``bogle check`` reports each band once per group and month
  (``spending.budget_alerts``). A group that reaches 100 without ever being
  reported at 80 gets the 100 alone, and both are recorded. Recorded only once
  the alert went out: the command does that, :func:`record_alerts`.
- The suggested limit is the median of the group's monthly spending over the
  whole months before the running one, going back up to :data:`SUGGEST_MONTHS`
  while every account that spent in the group within that window is compared
  (as in the summary's average, from the month after the account's first); the
  first month some of them is not compared ends the sample. With fewer than
  :data:`SUGGEST_MIN_MONTHS`, none. A month of the sample without spending in
  the group is zero. When no account spent in the group in the window, the
  months are those that any account compares.

The table of ``bogle spending budget`` and the TUI read :class:`BudgetStatus`;
the warnings come out as lines (:func:`budget_warnings`, :func:`alert_line`),
with the values when nothing else on screen shows them.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from statistics import median

import psycopg
from psycopg.rows import DictRow

import bogle.format as fmt
from bogle.domain.errors import ValidationError
from bogle.spending import repository
from bogle.spending.analysis import Coverage, add_months, month_end, month_label, month_of
from bogle.spending.categories import find_group
from bogle.spending.models import CategoryGroup, ExpenseLine, GroupNature

Connection = psycopg.Connection[DictRow]

NEAR = Decimal("0.8")
"""The share of the limit used from which a group is near it."""
NEAR_BAND = 80
OVER_BAND = 100
"""The bands as stored and reported: near the limit, over it."""

SUGGEST_MONTHS = 6
SUGGEST_MIN_MONTHS = 3
"""The suggested limit takes up to six whole months before the running one, and needs three."""

MAX_LIMIT = Decimal("999999999999.99")
"""The largest ``NUMERIC(14, 2)``."""

ZERO = Decimal(0)
CENT = Decimal("0.01")


# ----------------------------------------------------------------- estado


@dataclass(frozen=True, slots=True)
class GroupBudget:
    group: CategoryGroup
    limit: Decimal
    spent: Decimal
    """The month's spending up to today (the whole of a closed month), refunds netted."""
    projection: Decimal | None
    """The month's end at the pace so far; ``None`` for a fixed group and for a closed month."""

    @property
    def used(self) -> Decimal:
        """The share of the limit spent."""
        return self.spent / self.limit

    @property
    def balance(self) -> Decimal:
        return self.limit - self.spent

    @property
    def band(self) -> int | None:
        """:data:`OVER_BAND` above the limit, :data:`NEAR_BAND` from :data:`NEAR` of it, else ``None``."""
        if self.spent > self.limit:
            return OVER_BAND
        if self.used >= NEAR:
            return NEAR_BAND
        return None

    @property
    def off_pace(self) -> bool:
        """The projection passes the limit, and the group is not over it already."""
        return self.projection is not None and self.projection > self.limit and self.band != OVER_BAND


@dataclass(frozen=True, slots=True)
class BudgetStatus:
    month: date
    today: date
    groups: tuple[GroupBudget, ...]
    """Every group with a limit, as :func:`repository.category_groups` orders them."""

    @property
    def closed(self) -> bool:
        """Whether the month is over: it counts whole and is not projected."""
        return self.month < month_of(self.today)

    @property
    def total_limit(self) -> Decimal:
        return sum((entry.limit for entry in self.groups), ZERO)

    @property
    def total_spent(self) -> Decimal:
        """The spending of the groups with a limit only."""
        return sum((entry.spent for entry in self.groups), ZERO)

    @property
    def total_used(self) -> Decimal | None:
        total = self.total_limit
        return self.total_spent / total if total > 0 else None

    @property
    def total_balance(self) -> Decimal:
        return self.total_limit - self.total_spent


def project(spent: Decimal, today: date) -> Decimal:
    """The month's end at the pace so far: the spending times the month's days over the days gone (today included), in cents."""
    return (spent * month_end(month_of(today)).day / today.day).quantize(CENT, rounding=ROUND_HALF_UP)


def _checked_month(month: date | None, today: date) -> date:
    """The month asked for (the running one by default); refused when it has not started."""
    target = month_of(month or today)
    if target > month_of(today):
        raise ValidationError(f"Mês {month_label(target)} ainda não começou.")
    return target


def _until(month: date, today: date) -> date:
    """The last day that counts: the month's end when it is closed, else ``today``."""
    return month_end(month) if month < month_of(today) else today


def evaluate(
    limits: Sequence[tuple[CategoryGroup, Decimal]],
    lines: Iterable[ExpenseLine],
    coverage: Coverage,
    *,
    today: date,
    month: date | None = None,
) -> BudgetStatus:
    """Each group of ``limits`` against its spending in ``month`` (the running one by default).

    The running month counts up to ``today`` and is projected; a closed one counts whole and is not.
    """
    month = _checked_month(month, today)
    closed = month < month_of(today)
    until = _until(month, today)
    spent: dict[int, Decimal] = defaultdict(Decimal)
    for line in lines:
        if month <= line.local_date <= until and coverage.counts(line.account_id, line.local_date):
            spent[line.group.id] += line.value
    groups = tuple(
        GroupBudget(
            group=group,
            limit=limit,
            spent=spent[group.id],
            projection=None if closed or group.nature == GroupNature.FIXED else project(spent[group.id], today),
        )
        for group, limit in limits
    )
    return BudgetStatus(month=month, today=today, groups=groups)


def budget_status(conn: Connection, today: date, *, month: date | None = None) -> BudgetStatus:
    """``month`` (the running one by default) of every group with a limit (``today`` is Sao Paulo's)."""
    target = _checked_month(month, today)
    limits = repository.budget_limits(conn)
    if not limits:
        return BudgetStatus(month=target, today=today, groups=())
    accounts = repository.accounts(conn)
    lines = repository.expense_lines(conn, [account.id for account in accounts], target, _until(target, today))
    return evaluate(limits, lines, Coverage.of(accounts), today=today, month=target)


# ----------------------------------------------------------------- avisos


def _figures(entry: GroupBudget) -> str:
    if entry.band == OVER_BAND:
        return f"Orçamento de {entry.group.name} estourado: {fmt.money(entry.spent)} de {fmt.money(entry.limit)}"
    return f"Orçamento de {entry.group.name} em {fmt.pct(entry.used)}: {fmt.money(entry.spent)} de {fmt.money(entry.limit)}"


def budget_warnings(status: BudgetStatus, *, values: bool) -> list[str]:
    """One line per group over the limit, near it or off pace.

    ``values`` puts the figures in the line, for a screen that does not show the
    budget table (``spending summary``); without it the line only names what
    happened, the table beside it has the numbers.
    """
    lines: list[str] = []
    for entry in status.groups:
        band = entry.band
        if band is None and not entry.off_pace:
            continue
        name = entry.group.name
        if values:
            projection = fmt.money(entry.projection)
            if band is None:
                lines.append(
                    f"Orçamento de {name}: no ritmo atual, o mês fecha em {projection}, acima de {fmt.money(entry.limit)}"
                )
                continue
            line = _figures(entry)
            if entry.off_pace:
                line += f"; no ritmo atual, o mês fecha em {projection}"
        else:
            if band is None:
                lines.append(f"{name}: a projeção passa do limite")
                continue
            line = f"{name}: limite estourado" if band == OVER_BAND else f"{name}: passou de {NEAR_BAND}% do limite"
            if entry.off_pace:
                line += "; a projeção passa do limite"
        lines.append(line)
    return lines


# ------------------------------------------------------------ bogle check


@dataclass(frozen=True, slots=True)
class BudgetAlert:
    """A band a group reached this month that ``bogle check`` has not reported yet."""

    entry: GroupBudget
    month: date
    band: int
    records: tuple[int, ...]
    """The bands to record once it is reported: reaching 100 records 80 as well."""

    @property
    def line(self) -> str:
        return alert_line(self.entry)


def alert_line(entry: GroupBudget) -> str:
    """The line of ``bogle check`` for the band the group is in (the pace is not reported there)."""
    return _figures(entry)


def alerts_due(status: BudgetStatus, sent: set[tuple[int, int]]) -> list[BudgetAlert]:
    """The bands reached and not yet reported (``sent``: the ``(group id, band)`` already reported this month)."""
    due: list[BudgetAlert] = []
    for entry in status.groups:
        band = entry.band
        if band is None or (entry.group.id, band) in sent:
            continue
        records = (NEAR_BAND, OVER_BAND) if band == OVER_BAND else (NEAR_BAND,)
        due.append(BudgetAlert(entry=entry, month=status.month, band=band, records=records))
    return due


def pending_alerts(conn: Connection, today: date) -> list[BudgetAlert]:
    """What ``bogle check`` has to report about the budget today; nothing is recorded here."""
    status = budget_status(conn, today)
    if not status.groups:
        return []
    return alerts_due(status, repository.budget_alerts_sent(conn, status.month))


def record_alerts(conn: Connection, alerts: Iterable[BudgetAlert]) -> None:
    """Record the alerts as reported, once they went out."""
    with conn.transaction():
        repository.record_budget_alerts(
            conn, ((alert.entry.group.id, alert.month, band) for alert in alerts for band in alert.records)
        )


# ----------------------------------------------------------------- limites


def checked_limit(value: Decimal) -> Decimal:
    """The limit as stored, in cents; refused when not above zero or too large."""
    too_large = ValidationError(f"Limite grande demais: o máximo é {fmt.typed_money(MAX_LIMIT)}.")
    # Antes de arredondar: ``quantize`` estoura (InvalidOperation) com valores enormes.
    if value <= 0:
        raise ValidationError("O limite precisa ser maior que zero.")
    if value > MAX_LIMIT + CENT:
        raise too_large
    rounded = value.quantize(CENT, rounding=ROUND_HALF_UP)
    if rounded <= 0:  # 0.004
        raise ValidationError("O limite precisa ser maior que zero.")
    if rounded > MAX_LIMIT:  # 999999999999.995
        raise too_large
    return rounded


def set_limit(conn: Connection, name: str, limit: Decimal) -> tuple[CategoryGroup, Decimal]:
    """Give the group ``limit`` a month, from the running month on; returns it and the limit as stored."""
    stored = checked_limit(limit)
    with conn.transaction():
        group = find_group(conn, name)
        repository.set_budget(conn, group.id, stored)
    return group, stored


def remove_limit(conn: Connection, name: str, *, today: date) -> CategoryGroup:
    """Take the group out of the budget, forgetting the bands reported for it this month.

    A limit set again later in the month is a new one: its bands are reported again.
    """
    with conn.transaction():
        group = find_group(conn, name)
        if not repository.delete_budget(conn, group.id):
            raise ValidationError(f"O grupo '{group.name}' não tem limite.")
        repository.delete_budget_alerts(conn, group.id, month_of(today))
    return group


@dataclass(frozen=True, slots=True)
class Suggestion:
    value: Decimal
    """The median of the months, in cents."""
    months: int


def suggestion_months(coverage: Coverage, today: date, accounts: Collection[int] | None = None) -> list[date]:
    """The whole months before the running one that ``accounts`` all compare, the latest first, up to six.

    The sample stops at the first month some of the ``accounts`` is not compared; ``None`` takes the months that
    any account compares. As in the summary's average, an account's first month (usually partial) is left out: it
    compares from the next.
    """
    months: list[date] = []
    month = add_months(month_of(today), -1)
    while len(months) < SUGGEST_MONTHS and (
        any(coverage.compares(account, month) for account in coverage.starts)
        if accounts is None
        else all(coverage.compares(account, month) for account in accounts)
    ):
        months.append(month)
        month = add_months(month, -1)
    return months


def median_spending(
    lines: Iterable[ExpenseLine], coverage: Coverage, group: CategoryGroup, *, today: date
) -> Suggestion | None:
    """The median of the group's monthly spending (see the module's rules); ``None`` with too few months.

    Only the accounts with spending in the group within the six months before the running one hold the sample
    back: an account that never spent there does not shorten it.
    """
    current = month_of(today)
    first = add_months(current, -SUGGEST_MONTHS)
    mine = [line for line in lines if line.group.id == group.id and first <= month_of(line.local_date) < current]
    months = suggestion_months(coverage, today, {line.account_id for line in mine} or None)
    if len(months) < SUGGEST_MIN_MONTHS:
        return None
    totals = dict.fromkeys(months, ZERO)
    for line in mine:
        month = month_of(line.local_date)
        if month in totals:
            totals[month] += line.value
    return Suggestion(value=median(totals.values()).quantize(CENT, rounding=ROUND_HALF_UP), months=len(months))


def suggest_limit(conn: Connection, name: str, today: date) -> tuple[CategoryGroup, Suggestion]:
    """The group and its suggested limit; refused when there is none to suggest."""
    group = find_group(conn, name)
    accounts = repository.accounts(conn)
    coverage = Coverage.of(accounts)
    current = month_of(today)
    lines = repository.expense_lines(
        conn, [account.id for account in accounts], add_months(current, -SUGGEST_MONTHS), current - timedelta(days=1)
    )
    found = median_spending(lines, coverage, group, today=today)
    usage = f"Informe o valor: bogle spending budget set '{group.name}' <valor>."
    if found is None:
        raise ValidationError(
            f"Sem {SUGGEST_MIN_MONTHS} meses completos de dados para sugerir um limite para {group.name}. {usage}"
        )
    if found.value <= 0:
        raise ValidationError(
            f"A mediana do gasto de {group.name} nos últimos {found.months} meses é {fmt.money(found.value)}: "
            f"não serve de limite. {usage}"
        )
    return group, found
