"""Blocking data access for the TUI (issue #73).

Every function here is synchronous and slow on purpose: it opens a connection,
talks to the database (and sometimes to the price APIs) and closes it again —
the same open-per-operation pattern the CLI commands use, which avoids an
App-held connection going stale after an idle period. The screens are
responsible for calling them inside a Textual worker thread.

This module is also the seam the tests use: screens call ``services.load_x()``
through the module, never through a direct import, so a fake can be patched in
and the interface tested without a database or a network.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import gettempdir
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import DictRow

from bogle import annual_rebalance as annual
from bogle import charts
from bogle import glide_path as glide
from bogle.backup import BackupResult, create_backup
from bogle.closeout import ClearedTarget, clear_closed_target, is_closed
from bogle.data import default_dispatcher
from bogle.db import DEFAULT_TIMEZONE, get_connection, migrate_if_pending
from bogle.domain.assets import Asset, AssetType, Indexer
from bogle.domain.errors import AssetNotFoundError
from bogle.domain.transactions import Transaction, TransactionType
from bogle.domain.validation import validate_asset_metadata, validate_type_change
from bogle.error_messages import message_for
from bogle.glide_path import (
    GlideEdit,
    GlideView,
    application_notice,
    apply_glide_path_if_due,
    check_manual_target,
    failure_notice,
)
from bogle.imports.b3 import read_statement
from bogle.imports.plan import ImportPlan, apply_import, plan_import
from bogle.position import Position, get_allocation_summary, get_portfolio_summary
from bogle.rebalancing import (
    AnnualRebalance,
    AnnualRebalanceState,
    AporteSuggestion,
    WithdrawalSuggestion,
    annual_rebalance_notice,
    next_evaluation_date,
    overdue_notice,
    suggest_allocation,
)
from bogle.reports.compare import CompareReport, compute_compare
from bogle.reports.dividends import (
    MonthlyIncome,
    TickerIncome,
    income_by_month,
    income_by_ticker,
    income_window_start,
)
from bogle.reports.history import HistoryReport, compute_history
from bogle.reports.overview import PortfolioOverview, compute_current_overview
from bogle.reports.profit import ProfitReport, compute_profit
from bogle.reports.returns import ReturnsReport, compute_returns
from bogle.reports.snapshot import PortfolioSnapshot, compute_snapshot
from bogle.repositories.assets import AssetRepository
from bogle.repositories.holdings import HoldingRepository
from bogle.repositories.transactions import TransactionRepository
from bogle.sales import remove_transaction, resolve_sale_shares
from bogle.settings import (
    DECIMAL_SEPARATOR,
    DEFAULT_COMPARE_INDICES,
    DEFAULT_DECIMAL_SEPARATOR,
    DEFAULT_THEME,
    HIDE_VALUES,
    LAST_REBALANCE_DATE,
    REBALANCE_PERIOD_MONTHS,
    SPENDING_LAST_SYNC_AT,
    THEME,
    SettingEntry,
    get_setting,
    list_settings,
    set_setting,
    set_value,
    unset_setting,
)
from bogle.spending import repository as spending_repository
from bogle.spending.analysis import Coverage, MonthSummary, month_of, month_summary
from bogle.spending.bills import bills_overview
from bogle.spending.budget import BudgetStatus, budget_status
from bogle.spending.models import AutoSync, StoredAccount
from bogle.spending.sync import not_synced, sync_if_due
from bogle.tesouro_title import check_tesouro_title as _check_tesouro_title
from bogle.withdrawal import plan_withdrawal

_ZERO = Decimal("0")


def _today(today: date | None) -> date:
    return today if today is not None else date.today()


@dataclass(frozen=True, slots=True)
class Preferences:
    """How the interface should open, from ``user_settings``."""

    decimal_separator: str = DEFAULT_DECIMAL_SEPARATOR
    hide_amounts: bool = False
    theme: str = DEFAULT_THEME


def update_schema() -> list[str]:
    """Apply pending migrations before the first screen queries anything.

    Synchronous like :func:`load_preferences`, and for the same reason: the
    workers that follow read the schema this leaves behind. A database that is
    down is not this function's problem — the app opens anyway and the Home screen
    reports it, as it always did — so that case answers "nothing applied". Any
    other database error (a migration that did not apply) propagates to the CLI
    shim: opening the interface over a half-migrated schema would only move the
    error to a worse moment.
    """
    try:
        return migrate_if_pending()
    except psycopg.OperationalError:
        return []


def apply_glide_path(*, today: date | None = None) -> str | None:
    """Apply the year's targets of the glide path, and say what changed.

    Synchronous like :func:`update_schema`, and for the same reason: the Home's
    workers read the targets this leaves behind. Returns the notice for the Home,
    or ``None`` when there is nothing to say. A failure never keeps the interface
    from opening: the year is not recorded, the next start tries again, and the
    notice says it failed. A database that is down is the Home's to report.
    """
    try:
        conn = get_connection()
    except psycopg.OperationalError:
        return None
    try:
        return application_notice(apply_glide_path_if_due(conn, _today(today)))
    except Exception as exc:
        return failure_notice(message_for(exc))
    finally:
        conn.close()


def load_preferences() -> Preferences:
    """Read the display preferences, falling back to the defaults.

    Read synchronously before the app opens: it is a single local query, and
    doing it in a worker would race with the first screen's rendering — a screen
    that renders amounts before the privacy mode lands would show exactly what it
    was asked to hide. Best-effort, like the CLI's: a database that is down opens
    with the defaults, and the Home screen reports the failure anyway.
    """
    try:
        conn = get_connection()
        try:
            return Preferences(
                decimal_separator=get_setting(conn, DECIMAL_SEPARATOR),
                hide_amounts=get_setting(conn, HIDE_VALUES),
                theme=get_setting(conn, THEME),
            )
        finally:
            conn.close()
    except Exception:
        return Preferences()


def save_hide_amounts(hidden: bool) -> None:
    """Remember the privacy mode, so the next session opens the same way."""
    conn = get_connection()
    try:
        set_value(conn, HIDE_VALUES, hidden)
    finally:
        conn.close()


def save_theme(theme: str) -> None:
    """Remember the theme picked in the command palette."""
    conn = get_connection()
    try:
        set_value(conn, THEME, theme)
    finally:
        conn.close()


def load_overview(*, today: date | None = None) -> PortfolioOverview:
    """The four headline numbers: D-0 with brapi's quote of today, or the last close.

    See :func:`~bogle.reports.overview.compute_current_overview` for when it is
    which.
    """
    conn = get_connection()
    try:
        return compute_current_overview(conn, default_dispatcher(), today=_today(today))
    finally:
        conn.close()


def load_snapshot(*, with_prices: bool, refresh: bool = False, today: date | None = None) -> PortfolioSnapshot:
    """The current position. ``with_prices=False`` is the ``--no-prices`` view.

    ``refresh=True`` is the screen's "Atualizar": it asks the provider again
    instead of reusing a quote cached in the last five minutes.
    """
    dispatcher = default_dispatcher(ignore_cached_quotes=refresh) if with_prices else None
    conn = get_connection()
    try:
        return compute_snapshot(conn, dispatcher, today=_today(today))
    finally:
        conn.close()


def list_tickers() -> list[str]:
    """Registered tickers, for the forms' autocomplete."""
    conn = get_connection()
    try:
        return [asset.ticker for asset in AssetRepository(conn).list()]
    finally:
        conn.close()


def list_open_positions(*, refresh: bool = False) -> list[Position]:
    """The positions a sale can come out of — the rows of the sell picker.

    ``get_portfolio_summary`` and not ``get_allocation_summary``: a target with
    no position competes for a contribution, but there is nothing in it to sell.
    Priced, because the quote next to the average price is what the sale is being
    decided against; ``refresh`` skips the quote cache, as in :func:`load_snapshot`.
    """
    conn = get_connection()
    try:
        return get_portfolio_summary(conn, default_dispatcher(ignore_cached_quotes=refresh)).positions
    finally:
        conn.close()


def load_transactions() -> list[Transaction]:
    """The whole ledger. The Transactions screen filters it client-side, so that
    typing in the filter never waits on a round trip."""
    conn = get_connection()
    try:
        return TransactionRepository(conn).list()
    finally:
        conn.close()


def delete_transaction(transaction_id: int) -> None:
    """Remove a ledger row, refused when a sale depends on it (see :mod:`bogle.sales`)."""
    conn = get_connection()
    try:
        remove_transaction(conn, transaction_id)
    finally:
        conn.close()


def record_buy(*, ticker: str, when: datetime, shares: Decimal, unit_price: Decimal, fees: Decimal) -> Transaction:
    conn = get_connection()
    try:
        return TransactionRepository(conn).add_buy(ticker, when, shares=shares, unit_price=unit_price, fees=fees)
    finally:
        conn.close()


@dataclass(frozen=True, slots=True)
class SaleOutcome:
    """A recorded sale, plus the target it may have closed along with itself."""

    transaction: Transaction
    cleared: ClearedTarget | None
    """``None`` unless this sale emptied the position (see :mod:`bogle.closeout`)."""


def record_sell(
    *,
    ticker: str,
    when: datetime,
    shares: Decimal,
    unit_price: Decimal,
    fees: Decimal,
    tax_withheld: Decimal,
) -> SaleOutcome:
    """Record a sale and, when it empties the position, clear the target with it.

    The two go together on purpose: leaving the target behind would send the next
    contribution to a ticker the user just walked away from. The form reports it
    and offers to undo — same policy the command prints.

    One transaction for all of it, so a failure in any part takes the sale down
    with it: a sale that is recorded and reported as failed is a sale the user
    records a second time. That includes the quantity check
    (:func:`~bogle.sales.resolve_sale_shares`), which the form has already run as
    the number was typed — this is the same rule read against the ledger at the
    moment of writing, which is the only reading that can be trusted.
    """
    conn = get_connection()
    try:
        with conn.transaction():
            quantity = resolve_sale_shares(conn, ticker, shares, when=when)
            transaction = TransactionRepository(conn).add_sale(
                ticker, when, shares=quantity, unit_price=unit_price, fees=fees, tax_withheld=tax_withheld
            )
            return SaleOutcome(transaction, clear_closed_target(conn, transaction.ticker))
    finally:
        conn.close()


def record_income(
    *,
    ticker: str,
    income_type: TransactionType,
    when: datetime,
    amount: Decimal,
    tax_withheld: Decimal | None = None,
) -> Transaction:
    """Record an income event, routing to the repository method for its type.

    The rule the CLI enforces with flags (JCP always has tax withheld at source,
    RENDIMENTO is exempt for individuals) is enforced by the form, which enables
    or disables the field per type.
    """
    tax = tax_withheld if tax_withheld is not None else _ZERO
    conn = get_connection()
    try:
        repo = TransactionRepository(conn)
        if income_type is TransactionType.DIVIDEND:
            return repo.add_dividend(ticker, when, amount, tax_withheld=tax)
        if income_type is TransactionType.JCP:
            return repo.add_jcp(ticker, when, amount, tax)
        if income_type is TransactionType.RENDIMENTO:
            return repo.add_rendimento(ticker, when, amount)
        if income_type is TransactionType.INTEREST:
            return repo.add_interest(ticker, when, amount, tax_withheld=tax)
        raise ValueError(f"tipo de provento inválido: {income_type}")
    finally:
        conn.close()


def preview_import(path: Path, *, fee_rate: Decimal | None = None, replace: bool = False) -> ImportPlan:
    """``bogle import --dry-run``: the B3 statement read and planned, nothing written.

    The file is read before connecting, as in the command: a file that is not a
    statement is refused without a database. ``replace`` is ``--replace``.
    """
    statement = read_statement(path)
    conn = get_connection()
    try:
        return plan_import(conn, statement, fee_rate=fee_rate, replace=replace)
    finally:
        conn.close()


def run_import(plan: ImportPlan) -> ImportPlan:
    """Write a previewed plan, all or nothing, and hand it back for the report.

    Refused (:class:`~bogle.domain.errors.ImportStaleError`) when the ledger
    changed since the preview: what was confirmed is the plan that was shown.
    """
    conn = get_connection()
    try:
        apply_import(conn, plan)
        return plan
    finally:
        conn.close()


def rebalance_notice(*, today: date | None = None) -> str | None:
    """The overdue evaluation-cycle reminder, or ``None`` when nothing is due.

    Best-effort, like the CLI's reminder: a failure here (database down,
    migrations pending) must never keep the interface from opening.
    """
    try:
        conn = get_connection()
        try:
            period = get_setting(conn, REBALANCE_PERIOD_MONTHS)
            last = get_setting(conn, LAST_REBALANCE_DATE)
        finally:
            conn.close()
    except Exception:
        return None
    return overdue_notice(last, period, today=_today(today))


ANNUAL_REBALANCE_WHERE = "menu 9"
"""Onde fica o plano na TUI: o lembrete aponta para a tela, nao para o comando."""


def annual_notice(*, today: date | None = None) -> str | None:
    """The pending annual-rebalance reminder (issue #81), or ``None``.

    Best-effort, like :func:`rebalance_notice`.
    """
    try:
        conn = get_connection()
        try:
            state = annual.load_annual_state(conn, _today(today))
        finally:
            conn.close()
    except Exception:
        return None
    return annual_rebalance_notice(state, where=ANNUAL_REBALANCE_WHERE)


# ------------------------------------------------------------------ relatorios


@dataclass(frozen=True, slots=True)
class IncomeReport:
    """Income over one window, in both groupings the screen switches between.

    One ledger read serves both: whether to look at income per month or per
    ticker is a display choice, and it must not cost a round trip.
    """

    start: date | None
    """``None`` = since inception."""
    end: date
    by_month: list[MonthlyIncome]
    by_ticker: list[TickerIncome]


def default_indices() -> tuple[str, ...]:
    """The indices ``bogle compare`` uses without ``--index``."""
    conn = get_connection()
    try:
        return tuple(get_setting(conn, DEFAULT_COMPARE_INDICES))
    finally:
        conn.close()


def load_returns(*, indices: tuple[str, ...] = (), today: date | None = None) -> ReturnsReport:
    """TWR over the three windows at once — the ``bogle return`` panel."""
    conn = get_connection()
    try:
        return compute_returns(conn, default_dispatcher(), indices=indices, today=_today(today))
    finally:
        conn.close()


def load_compare(*, period: str, indices: tuple[str, ...], today: date | None = None) -> CompareReport:
    """Portfolio vs indices, base 100 at the start of the window."""
    conn = get_connection()
    try:
        return compute_compare(conn, default_dispatcher(), period=period, indices=indices, today=_today(today))
    finally:
        conn.close()


def load_history(*, period: str, today: date | None = None) -> HistoryReport:
    """Patrimony sampled over the window's grid."""
    conn = get_connection()
    try:
        return compute_history(conn, default_dispatcher(), period=period, today=_today(today))
    finally:
        conn.close()


def load_profit(*, period: str, today: date | None = None) -> ProfitReport:
    """Capital gain (always since inception) plus income over ``period``."""
    now = _today(today)
    conn = get_connection()
    try:
        summary = get_portfolio_summary(conn, default_dispatcher())
        transactions = TransactionRepository(conn).list()
    finally:
        conn.close()
    return compute_profit(summary, transactions, income_start=income_window_start(period, now), income_end=now)


def load_income(*, period: str, today: date | None = None) -> IncomeReport:
    """Income received over ``period``, grouped both ways."""
    now = _today(today)
    start = income_window_start(period, now)
    conn = get_connection()
    try:
        transactions = TransactionRepository(conn).list()
    finally:
        conn.close()
    return IncomeReport(
        start=start,
        end=now,
        by_month=income_by_month(transactions, start=start, end=now),
        by_ticker=income_by_ticker(transactions, start=start, end=now),
    )


def chart_path(name: str) -> Path:
    """Where an exported chart is written: a stable name in the temp directory.

    A stable name (instead of a timestamped one) means asking twice overwrites
    the file rather than littering, and the toast can always say where it went.
    """
    return Path(gettempdir()) / f"bogle-{name}.html"


def export_chart(
    *,
    title: str,
    x_values: Sequence[object],
    series: charts.Series,
    path: Path,
    y_title: str = "",
    y_suffix: str = "",
) -> Path:
    """Write the interactive HTML chart and open it in the browser.

    Same output as ``--output`` on ``bogle compare``/``history``: it is the same
    function underneath. Blocking (a file write plus spawning a browser), hence
    a service and not something a screen does on the event loop.
    """
    charts.export_line_chart_html(title, list(x_values), series, str(path), y_title=y_title, y_suffix=y_suffix)
    charts.open_in_browser(str(path))
    return path


# ---------------------------------------------------------------------- ativos


def list_assets() -> list[Asset]:
    """Every registered asset, ticker order — the rows of ``bogle list``."""
    conn = get_connection()
    try:
        return AssetRepository(conn).list()
    finally:
        conn.close()


def held_tickers() -> set[str]:
    """Tickers with an open position: what sets a closed asset apart in the list
    (:func:`~bogle.closeout.split_closed`). No quote involved — only whether the
    position exists."""
    conn = get_connection()
    try:
        return {holding.ticker for holding in HoldingRepository(conn).list()}
    finally:
        conn.close()


def add_asset(
    *,
    ticker: str,
    target_weight: Decimal,
    asset_type: AssetType,
    issuer: str | None = None,
    indexer: Indexer | None = None,
    rate: Decimal | None = None,
    is_prefixed: bool | None = None,
    daily_liquidity: bool | None = None,
    purchase_date: datetime | None = None,
    maturity_date: datetime | None = None,
) -> Asset:
    """Register an asset, validating the field combination for its type first.

    The domain validator runs here, not in the form: it is the same last line of
    defense ``bogle add`` uses, and its aggregated message mentions CLI flags. The
    form aims to never reach it — it only shows the fields the type accepts and
    marks the required ones as it is typed.
    """
    metadata = validate_asset_metadata(
        asset_type,
        issuer=issuer,
        indexer=indexer,
        rate=rate,
        is_prefixed=is_prefixed,
        daily_liquidity=daily_liquidity,
        purchase_date=purchase_date,
        maturity_date=maturity_date,
    )
    conn = get_connection()
    try:
        return AssetRepository(conn).add(
            ticker,
            target_weight,
            asset_type=asset_type,
            issuer=metadata.issuer,
            indexer=metadata.indexer,
            rate=metadata.rate,
            is_prefixed=metadata.is_prefixed,
            daily_liquidity=metadata.daily_liquidity,
            purchase_date=metadata.purchase_date,
            maturity_date=metadata.maturity_date,
        )
    finally:
        conn.close()


def check_tesouro_title(ticker: str, maturity_date: datetime) -> str | None:
    """Refuse a TESOURO ticker that is not a published title; a warning when unchecked.

    The same check ``bogle add`` runs (:func:`bogle.tesouro_title.check_tesouro_title`).
    It is a service of its own, called by the form before :func:`add_asset`, so the
    warning of an unchecked name reaches the screen without changing what
    ``add_asset`` returns.
    """
    return _check_tesouro_title(ticker, maturity_date)


def update_asset(*, ticker: str, target_weight: Decimal | None = None, asset_type: AssetType | None = None) -> Asset:
    """Change the target weight and/or the type, exactly as ``bogle update`` does.

    A type change is only sound between variable-income types (they carry no
    metadata); ``validate_type_change`` refuses anything that would leave
    metadata missing or orphaned.
    """
    conn = get_connection()
    try:
        repo = AssetRepository(conn)
        asset = repo.get(ticker)
        if asset is None:
            raise AssetNotFoundError(ticker.upper())
        if target_weight is not None:
            # Mesma recusa do `bogle update`: com trajetoria ativa, o alvo de um
            # ticker dela e da trajetoria.
            check_manual_target(conn, asset.ticker, target_weight, date.today())
        # Os dois numa transacao so: mudar tipo e peso e uma alteracao, e metade
        # dela aplicada seria pior que nenhuma.
        with conn.transaction():
            if asset_type is not None and asset_type != asset.asset_type:
                validate_type_change(asset.ticker, asset.asset_type, asset_type)
                asset = repo.update_type(ticker, asset_type)
            if target_weight is not None:
                asset = repo.update_weight(ticker, target_weight)
        return asset
    finally:
        conn.close()


def remove_asset(ticker: str) -> None:
    conn = get_connection()
    try:
        AssetRepository(conn).remove(ticker)
    finally:
        conn.close()


# ------------------------------------------------------------------ trajetoria


@dataclass(frozen=True, slots=True)
class GlideState:
    """The Trajetoria screen: what ``bogle glide show`` shows, plus the tickers
    the point form asks a weight for (see :func:`load_glide`)."""

    view: GlideView
    tickers: tuple[str, ...]


def load_glide(*, today: date | None = None) -> GlideState:
    """The table, and the tickers of the point form: the ones in the plan plus the
    ones already in a point. A closed asset (no position, no target) stays out
    unless the trajectory still has it — then it is there to be taken out."""
    conn = get_connection()
    try:
        view = glide.load_glide_view(conn, _today(today))
        held = {holding.ticker for holding in HoldingRepository(conn).list()}
        in_points = {ticker for anchor in view.points.values() for ticker in anchor}
        tickers = tuple(
            asset.ticker
            for asset in AssetRepository(conn).list()
            if asset.ticker in in_points or not is_closed(asset, held)
        )
        return GlideState(view=view, tickers=tickers)
    finally:
        conn.close()


def save_glide_point(age: int, weights: Mapping[str, Decimal], *, today: date | None = None) -> GlideEdit:
    """``bogle glide set``: create or replace a point, writing this year's targets if it moved them."""
    conn = get_connection()
    try:
        return glide.set_glide_point(conn, age, weights, _today(today))
    finally:
        conn.close()


def remove_glide_point(age: int, *, today: date | None = None) -> GlideEdit:
    """``bogle glide remove``."""
    conn = get_connection()
    try:
        return glide.remove_glide_point(conn, age, _today(today))
    finally:
        conn.close()


def clear_glide_path() -> int:
    """``bogle glide clear``: every point gone, the targets as they are."""
    conn = get_connection()
    try:
        return glide.clear_glide_path(conn)
    finally:
        conn.close()


# ---------------------------------------------------------------------- aporte


def load_suggestion(
    amount: Decimal,
    *,
    prices: Mapping[str, Decimal] | None = None,
    quantities: Mapping[str, Decimal] | None = None,
    values: Mapping[str, Decimal] | None = None,
    refresh: bool = False,
    today: date | None = None,
) -> AporteSuggestion:
    """How to split ``amount`` to shrink drift, recording the evaluation.

    Suggesting a contribution *is* the rebalance cycle's evaluation (issue #24),
    so it stamps ``last_rebalance_date`` — the same side effect ``bogle suggest``
    has, which is what makes the overdue reminder stop nagging.

    ``prices`` are the prices the user intends to pay, and ``quantities`` /
    ``values`` the purchases they pinned (see
    :func:`~bogle.rebalancing.suggest_allocation`); ``refresh`` skips the quote
    cache, as in :func:`load_snapshot`.
    """
    dispatcher = default_dispatcher(ignore_cached_quotes=refresh)
    conn = get_connection()
    try:
        # get_allocation_summary, e nao a posicao: um ativo com target e sem
        # compra nenhuma tambem concorre ao aporte (o mesmo que `bogle suggest`).
        summary = get_allocation_summary(conn, dispatcher)
        suggestion = suggest_allocation(summary, amount, prices=prices, quantities=quantities, values=values)
        set_value(conn, LAST_REBALANCE_DATE, _today(today))
        return suggestion
    finally:
        conn.close()


# ----------------------------------------------------------------------- saque


def load_withdrawal(amount: Decimal, *, refresh: bool = False, today: date | None = None) -> WithdrawalSuggestion:
    """Which tickers to sell for ``amount`` (gross): what ``bogle withdraw`` shows.

    Reads only — unlike :func:`load_suggestion`, nothing is recorded: the sale is
    registered afterwards, and a withdrawal is not the cycle's evaluation.
    ``refresh`` skips the quote cache, as in :func:`load_snapshot`.
    """
    dispatcher = default_dispatcher(ignore_cached_quotes=refresh)
    conn = get_connection()
    try:
        return plan_withdrawal(conn, dispatcher, amount, today=_today(today))
    finally:
        conn.close()


# ------------------------------------------------------- rebalanceamento anual


def load_annual_rebalance(*, refresh: bool = False, today: date | None = None) -> AnnualRebalance:
    """The plan of the year's annual rebalance: what ``bogle rebalance`` shows.

    Reads only — seeing the plan is not doing it; :func:`record_annual_rebalance`
    is. Refused outside the retirement phase. ``refresh`` skips the quote cache,
    as in :func:`load_snapshot`.
    """
    dispatcher = default_dispatcher(ignore_cached_quotes=refresh)
    conn = get_connection()
    try:
        return annual.plan_annual_rebalance(conn, dispatcher, today=_today(today))
    finally:
        conn.close()


def record_annual_rebalance(*, today: date | None = None) -> int:
    """``bogle rebalance --done``: the year recorded as done, and the reminder gone."""
    conn = get_connection()
    try:
        return annual.record_annual_rebalance(conn, today=_today(today))
    finally:
        conn.close()


# ---------------------------------------------------------------------- status


@dataclass(frozen=True, slots=True)
class CycleStatus:
    """Where the rebalance evaluation cycle stands, as ``bogle status`` reports it."""

    period_months: int
    last_evaluation: date | None
    """``None`` = never evaluated; ``bogle suggest`` (or the Aporte screen) records the first."""
    next_evaluation: date | None
    days: int | None
    """Days until the next evaluation; negative means overdue."""
    annual: AnnualRebalanceState | None = None
    """The annual rebalance of the retirement phase (issue #81); ``None`` without ``birth_year``."""


def load_cycle(*, today: date | None = None) -> CycleStatus:
    now = _today(today)
    conn = get_connection()
    try:
        period = get_setting(conn, REBALANCE_PERIOD_MONTHS)
        last = get_setting(conn, LAST_REBALANCE_DATE)
        annual_state = annual.load_annual_state(conn, now)
    finally:
        conn.close()
    if last is None:
        return CycleStatus(
            period_months=period, last_evaluation=None, next_evaluation=None, days=None, annual=annual_state
        )
    next_evaluation = next_evaluation_date(last, period)
    return CycleStatus(
        period_months=period,
        last_evaluation=last,
        next_evaluation=next_evaluation,
        days=(next_evaluation - now).days,
        annual=annual_state,
    )


# --------------------------------------------------------------- configuracoes


def load_settings() -> list[SettingEntry]:
    """Every supported key with its current value — the rows of ``bogle config list``."""
    conn = get_connection()
    try:
        return list_settings(conn)
    finally:
        conn.close()


def save_setting(key: str, raw: str) -> object:
    """Parse and store one setting, returning the typed value it became."""
    conn = get_connection()
    try:
        return set_setting(conn, key, raw)
    finally:
        conn.close()


def reset_setting(key: str) -> object:
    """Drop the row so ``key`` goes back to its default, and return that default."""
    conn = get_connection()
    try:
        unset_setting(conn, key)
        return get_setting(conn, key)
    finally:
        conn.close()


def backup() -> BackupResult:
    """``bogle backup`` with no arguments: the default directory, custom format.

    A subprocess plus a file that can take a few seconds on a long price history,
    hence a service the Config screen calls from a worker. Restore has no service:
    the interface runs on the database a restore drops (see :mod:`bogle.backup`).
    """
    return create_backup()


# ---------------------------------------------------------------------- gastos

_SPENDING_TZ = ZoneInfo(DEFAULT_TIMEZONE)


def _spending_today(today: date | None) -> date:
    """Today in Sao Paulo, the day the spending analyses count up to (as the CLI's)."""
    return today if today is not None else datetime.now(_SPENDING_TZ).date()


@dataclass(frozen=True, slots=True)
class OpenBill:
    """A card's open bill, as the summary of the month shows it."""

    card: str
    total: Decimal
    purchases: int
    closing: date
    due: date
    estimated: bool


@dataclass(frozen=True, slots=True)
class SpendingOverview:
    """What the base screen of the Gastos mode shows."""

    today: date
    month: date
    """The month shown, already held to the range the month selector walks."""
    first_month: date | None
    """The selector's lower bound (the first month some account covers); ``None`` without data."""
    last_synced_at: datetime | None
    has_accounts: bool
    summary: MonthSummary | None
    """``None`` without accounts or without transactions."""
    budget: BudgetStatus | None
    """``groups == ()`` when no group has a limit; ``None`` along with ``summary``."""
    open_bills: tuple[OpenBill, ...] = ()
    """Only in the running month."""


def auto_sync_spending() -> AutoSync:
    """The automatic sync of the spending commands, for the first entry in Gastos.

    Never raises: an expected failure comes back as the notice from the domain,
    and so does an unexpected one (a provider value the parser does not survive,
    #150/#151) — it runs in a worker, where an exception would close the app,
    and the screen goes on with what is stored, as the CLI does.
    """
    try:
        return sync_if_due()
    except Exception as exc:
        notice = not_synced(message_for(exc) or type(exc).__name__, None)
        return AutoSync(ran=False, notice=notice, problem=notice)


def load_spending_overview(month: date | None = None, *, today: date | None = None) -> SpendingOverview:
    """The month of the Gastos mode (the running one by default): summary, budget and open bills."""
    day = _spending_today(today)
    current = month_of(day)
    conn = get_connection()
    try:
        last_synced = get_setting(conn, SPENDING_LAST_SYNC_AT)
        accounts = spending_repository.accounts(conn)
        first = Coverage.of(accounts).first
        if first is None or first > current:
            return SpendingOverview(
                today=day,
                month=current,
                first_month=None,
                last_synced_at=last_synced,
                has_accounts=bool(accounts),
                summary=None,
                budget=None,
            )
        shown = min(max(month_of(month) if month is not None else current, first), current)
        return SpendingOverview(
            today=day,
            month=shown,
            first_month=first,
            last_synced_at=last_synced,
            has_accounts=True,
            summary=month_summary(conn, today=day, month=shown),
            budget=budget_status(conn, day, month=shown),
            open_bills=_open_bills(conn, accounts, day) if shown == current else (),
        )
    finally:
        conn.close()


def _open_bills(
    conn: psycopg.Connection[DictRow], accounts: Sequence[StoredAccount], today: date
) -> tuple[OpenBill, ...]:
    """The open bill of each card; a card with no known closing date is left out."""
    # Sem cartao o dominio recusa a chamada: a guarda e por tipo, nao por excecao.
    if not any(account.type == "CREDIT" for account in accounts):
        return ()
    found: list[OpenBill] = []
    for card in bills_overview(conn, today=today).cards:
        opened = card.open
        if opened is None or opened.closing is None:
            continue
        found.append(OpenBill(card.card, opened.total, opened.purchases, opened.closing, opened.due, opened.estimated))
    return tuple(found)
