"""Fakes and helpers for the TUI tests (issue #73).

The interface is tested through Textual's ``Pilot``: the app runs headless, keys
are pressed and widgets are inspected. Nothing here touches the database or the
network — :mod:`bogle.tui.services` is patched with the builders below, which is
exactly the seam that module exists for.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import ROUND_DOWN, Decimal
from typing import Any
from zoneinfo import ZoneInfo

from rich.text import Text
from textual.screen import Screen
from textual.widgets import DataTable

from bogle.closeout import ClearedTarget
from bogle.domain.assets import Asset, AssetType, Indexer
from bogle.domain.transactions import Transaction, TransactionType
from bogle.glide_path import ActiveGlidePath, GlideEdit, GlideView, glide_schedule
from bogle.imports.b3 import RowError, Statement, Trade
from bogle.imports.plan import ImportPlan, build_plan
from bogle.position import PortfolioSummary, Position
from bogle.rebalancing import (
    AnnualRebalance,
    AporteSuggestion,
    RebalanceItem,
    Recommendation,
    SaleReason,
    TickerSuggestion,
    TickerWithdrawal,
    WithdrawalStage,
    WithdrawalSuggestion,
)
from bogle.reports.compare import CompareReport, CompareSeries
from bogle.reports.dividends import MonthlyIncome, TickerIncome
from bogle.reports.history import HistoryReport
from bogle.reports.overview import PortfolioOverview
from bogle.reports.profit import ProfitReport
from bogle.reports.returns import PeriodReturn, ReturnsReport
from bogle.reports.snapshot import PortfolioSnapshot
from bogle.reports.valuation import PatrimonyPoint
from bogle.settings import SETTINGS, SettingEntry
from bogle.spending.analysis import CategorySpending, GroupSpending, MonthSummary
from bogle.spending.budget import BudgetStatus, GroupBudget
from bogle.spending.models import AutoSync, CategoryGroup
from bogle.tui import services
from bogle.tui.app import BogleApp
from bogle.tui.modes import INVESTMENTS
from tests.tesouro_fakes import OfflineTitles

TODAY = date(2026, 8, 12)
AS_OF = date(2026, 8, 11)
QUOTED_AT = datetime(2026, 8, 11, 18, 28, tzinfo=UTC)
TICKERS = ["AUVP11", "MXRF11", "PETR4"]
INDICES = ("IBOV", "CDI")
GRID = [date(2025, 8, 12), date(2025, 12, 31), date(2026, 4, 30), TODAY]
SPENDING_TODAY = date(2026, 11, 20)
SPENDING_SYNCED_AT = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)  # 08:00 em Sao Paulo
HOUSING = CategoryGroup(1, "Moradia", "fixo")
FOOD = CategoryGroup(4, "Alimentação", "variavel")


def stub_services(monkeypatch: Any) -> None:
    """Patch every service with a working default, so any screen can mount.

    Tests override the one they are about; without this, the Home screen (always
    mounted first) would call the real database on its way to the tested screen.
    """
    monkeypatch.setattr(services, "load_overview", lambda **_: make_overview())
    monkeypatch.setattr(services, "load_snapshot", lambda **_: make_snapshot())
    monkeypatch.setattr(services, "rebalance_notice", lambda **_: None)
    monkeypatch.setattr(services, "annual_notice", lambda **_: None)
    # Preferencias: os testes nao escrevem em user_settings sem pedir.
    monkeypatch.setattr(services, "load_preferences", services.Preferences)
    monkeypatch.setattr(services, "save_hide_amounts", lambda hidden: None)
    monkeypatch.setattr(services, "save_theme", lambda theme: None)
    monkeypatch.setattr(services, "list_tickers", lambda: list(TICKERS))
    monkeypatch.setattr(services, "list_open_positions", lambda **_: make_positions())
    monkeypatch.setattr(services, "load_transactions", list)
    # Relatorios (issue #75): idem, para o submenu abrir qualquer tela.
    monkeypatch.setattr(services, "default_indices", lambda: INDICES)
    monkeypatch.setattr(services, "load_returns", lambda **_: make_returns())
    monkeypatch.setattr(services, "load_compare", lambda **_: make_compare())
    monkeypatch.setattr(services, "load_history", lambda **_: make_history())
    monkeypatch.setattr(services, "load_profit", lambda **_: make_profit())
    monkeypatch.setattr(services, "load_income", lambda **_: make_income())
    monkeypatch.setattr(services, "export_chart", lambda **kwargs: kwargs["path"])
    # Ativos, aporte, ciclo e configuracoes (issue #76).
    monkeypatch.setattr(services, "list_assets", make_assets)
    monkeypatch.setattr(services, "held_tickers", set)
    monkeypatch.setattr(services, "add_asset", lambda **kwargs: make_asset(**kwargs))
    monkeypatch.setattr(services, "update_asset", lambda **kwargs: make_asset(**kwargs))
    monkeypatch.setattr(services, "remove_asset", lambda ticker: None)
    # O nome de um TESOURO e conferido na lista do Tesouro Transparente (#93): sem
    # rede nos testes, a lista nao vem e o cadastro segue com aviso. Quem testa o
    # nome troca por `FakeTitles`.
    monkeypatch.setattr("bogle.tesouro_title.default_source", OfflineTitles)
    monkeypatch.setattr(
        services,
        "load_suggestion",
        lambda amount, **kwargs: make_suggestion(
            amount=amount, prices=kwargs.get("prices"), quantities=kwargs.get("quantities"), values=kwargs.get("values")
        ),
    )
    monkeypatch.setattr(services, "load_withdrawal", lambda amount, **_: make_withdrawal(amount=amount))
    monkeypatch.setattr(services, "load_cycle", lambda **_: make_cycle())
    monkeypatch.setattr(services, "load_settings", make_settings)
    monkeypatch.setattr(services, "save_setting", lambda key, raw: raw)
    monkeypatch.setattr(services, "reset_setting", lambda key: SETTINGS[key].default)
    monkeypatch.setattr(services, "delete_transaction", lambda transaction_id: None)
    monkeypatch.setattr(services, "record_buy", lambda **kwargs: make_transaction(TransactionType.BUY, **kwargs))
    monkeypatch.setattr(services, "record_sell", lambda **kwargs: make_sale(**kwargs))
    monkeypatch.setattr(
        services,
        "record_income",
        lambda **kwargs: make_transaction(kwargs.pop("income_type"), **kwargs),
    )
    # Importar (issue #34).
    monkeypatch.setattr(services, "preview_import", lambda path, **kwargs: make_import_plan(**kwargs))
    monkeypatch.setattr(services, "run_import", lambda plan: plan)
    # Trajetoria (issue #79).
    monkeypatch.setattr(services, "load_glide", lambda **_: make_glide_state())
    monkeypatch.setattr(services, "save_glide_point", lambda age, weights, **_: GlideEdit(None, True, 3))
    monkeypatch.setattr(services, "remove_glide_point", lambda age, **_: GlideEdit(None, True, 2))
    monkeypatch.setattr(services, "clear_glide_path", lambda: 3)
    # Rebalanceamento anual (issue #81).
    monkeypatch.setattr(services, "load_annual_rebalance", lambda **_: make_annual_rebalance())
    monkeypatch.setattr(services, "record_annual_rebalance", lambda **_: 2061)
    # Modo Gastos (issue #120): sem banco e sem Pluggy.
    monkeypatch.setattr(services, "load_spending_overview", lambda *_, **__: make_spending_overview())
    monkeypatch.setattr(services, "auto_sync_spending", lambda: AutoSync(ran=False))


async def settle(pilot: Any) -> None:
    """Let the worker threads finish and the UI process their updates.

    Loops because a worker's callback can start another one (removing a
    transaction reloads the ledger), and ``wait_for_complete`` only awaits the
    workers that existed when it was called.
    """
    for _ in range(5):
        await pilot.app.workers.wait_for_complete()
        await pilot.pause()
        if not list(pilot.app.workers):
            return


async def open_screen[S: Screen[None]](pilot: Any, screen: S) -> S:
    """Push ``screen``, let its workers finish and hand it back on top of the stack."""
    await pilot.app.push_screen(screen)
    await settle(pilot)
    assert pilot.app.screen is screen
    return screen


def table_columns(screen: Any) -> list[str]:
    return [str(column.label) for column in screen.query_one(DataTable).columns.values()]


def table_rows(screen: Any) -> list[list[str]]:
    """Every row of the screen's table as plain text."""
    table = screen.query_one(DataTable)
    return [
        [cell.plain if isinstance(cell, Text) else str(cell) for cell in table.get_row_at(index)]
        for index in range(table.row_count)
    ]


def make_overview(**overrides: Any) -> PortfolioOverview:
    fields: dict[str, Any] = {
        "as_of": AS_OF,
        "inception": date(2024, 3, 1),
        "invested": Decimal("7350"),
        "patrimony": Decimal("7866.20"),
        "twr_12m": Decimal("0.1275"),
        "twr_total": Decimal("0.1840"),
        "twr_12m_start": date(2025, 8, 11),
        "excluded": [],
    }
    fields.update(overrides)
    return PortfolioOverview(**fields)


def empty_overview() -> PortfolioOverview:
    return make_overview(
        inception=None, invested=Decimal("0"), patrimony=None, twr_12m=None, twr_total=None, twr_12m_start=None
    )


def make_position(ticker: str, asset_type: AssetType, **overrides: Any) -> Position:
    fields: dict[str, Any] = {
        "ticker": ticker,
        "asset_type": asset_type,
        "quantity": Decimal("100"),
        "total_invested": Decimal("3750"),
        "target_weight": Decimal("0.5"),
        "dividends": Decimal("145"),
        "average_price": Decimal("37.50"),
        "price": Decimal("41.15"),
        "market_value": Decimal("4115"),
        "current_weight": Decimal("0.5230"),
        "drift": Decimal("0.0230"),
        "pnl": Decimal("365"),
        "pnl_percent": Decimal("0.0974"),
        "twr": Decimal("0.1275"),
        "price_source": "brapi",
        "as_of": QUOTED_AT,
    }
    fields.update(overrides)
    return Position(**fields)


def make_unpriced_position(ticker: str, asset_type: AssetType, **overrides: Any) -> Position:
    """A position whose market fields are all unavailable (an unpriced ticker)."""
    unpriced: dict[str, Any] = {
        "price": None,
        "market_value": None,
        "current_weight": None,
        "drift": None,
        "pnl": None,
        "pnl_percent": None,
        "twr": None,
        "price_source": None,
        "as_of": None,
    }
    unpriced.update(overrides)
    return make_position(ticker, asset_type, **unpriced)


def snapshot_of(*positions: Position, **overrides: Any) -> PortfolioSnapshot:
    """A snapshot over explicit positions, with the totals derived from them."""
    zero = Decimal("0")
    summary = PortfolioSummary(
        positions=list(positions),
        total_value=sum((p.market_value for p in positions if p.market_value is not None), zero),
        total_invested=sum((p.total_invested for p in positions if p.total_invested is not None), zero),
        total_pnl=sum((p.pnl for p in positions if p.pnl is not None), zero),
        total_dividends=sum((p.dividends for p in positions), zero),
    )
    fields: dict[str, Any] = {
        "summary": summary,
        "month_profit": Decimal("82.40"),
        "income_12m": Decimal("145"),
        "excluded": [],
    }
    fields.update(overrides)
    return PortfolioSnapshot(**fields)


def make_snapshot(**overrides: Any) -> PortfolioSnapshot:
    petr4 = make_position("PETR4", AssetType.STOCK)
    cdb = make_position(
        "CDB-XP-2027",
        AssetType.CDB,
        quantity=Decimal("1"),
        total_invested=Decimal("800"),
        target_weight=Decimal("0.1"),
        dividends=Decimal("0"),
        average_price=Decimal("800"),
        price=Decimal("811.20"),
        market_value=Decimal("811.20"),
        current_weight=Decimal("0.1031"),
        drift=Decimal("0.0031"),
        pnl=Decimal("11.20"),
        pnl_percent=Decimal("0.014"),
        twr=Decimal("0.014"),
        price_source="calculado",
        as_of=None,
    )
    return snapshot_of(petr4, cdb, **overrides)


def empty_snapshot() -> PortfolioSnapshot:
    return snapshot_of(month_profit=None, income_12m=Decimal("0"))


def make_positions() -> list[Position]:
    """The open positions, as the sell picker lists them."""
    return list(make_snapshot().summary.positions)


def sale_position(ticker: str = "AUVP11", shares: str = "8", **overrides: Any) -> Position:
    """A position to open the sale form from, as the picker would hand it over."""
    return make_position(ticker, AssetType.FII, quantity=Decimal(shares), **overrides)


def make_returns(**overrides: Any) -> ReturnsReport:
    """The three windows, with a resolvable index and one that failed."""
    fields: dict[str, Any] = {
        "rows": [
            PeriodReturn(
                period="total",
                start=date(2024, 3, 1),
                end=TODAY,
                twr=Decimal("0.184"),
                index_returns={"IBOV": Decimal("0.11"), "CDI": Decimal("0.205")},
            ),
            PeriodReturn(
                period="12m",
                start=date(2025, 8, 12),
                end=TODAY,
                twr=Decimal("0.1275"),
                index_returns={"IBOV": Decimal("0.09"), "CDI": Decimal("0.1")},
            ),
            PeriodReturn(
                period="1m",
                start=date(2026, 7, 12),
                end=TODAY,
                twr=Decimal("-0.012"),
                index_returns={"IBOV": Decimal("0.004"), "CDI": Decimal("0.009")},
            ),
        ],
        "excluded": [],
        "index_errors": {},
    }
    fields.update(overrides)
    return ReturnsReport(**fields)


def make_compare(**overrides: Any) -> CompareReport:
    fields: dict[str, Any] = {
        "grid": list(GRID),
        "series": [
            CompareSeries("Carteira", [Decimal("100"), Decimal("104"), Decimal("109.5"), Decimal("112.75")]),
            CompareSeries("IBOV", [Decimal("100"), Decimal("101"), Decimal("98"), Decimal("105")]),
        ],
        "excluded": [],
        "index_errors": {},
        "data_as_of": AS_OF,
    }
    fields.update(overrides)
    return CompareReport(**fields)


def make_history(**overrides: Any) -> HistoryReport:
    values = ("7000", "7350", "7600", "7866.20")
    fields: dict[str, Any] = {
        "points": [PatrimonyPoint(date=on, value=Decimal(v)) for on, v in zip(GRID, values, strict=True)],
        "granularity": "monthly",
        "excluded": [],
    }
    fields.update(overrides)
    return HistoryReport(**fields)


def make_profit(**overrides: Any) -> ProfitReport:
    fields: dict[str, Any] = {
        "since": date(2024, 3, 1),
        "realized": Decimal("120.50"),
        "unrealized": Decimal("395.70"),
        "income_by_type": {
            TransactionType.DIVIDEND: Decimal("45.50"),
            TransactionType.JCP: Decimal("17"),
            TransactionType.RENDIMENTO: Decimal("82.40"),
            TransactionType.INTEREST: Decimal("0"),
        },
        "income_start": None,
        "unpriced": [],
    }
    fields.update(overrides)
    return ProfitReport(**fields)


def make_income(**overrides: Any) -> services.IncomeReport:
    fields: dict[str, Any] = {
        "start": date(2025, 9, 1),
        "end": TODAY,
        "by_month": [
            MonthlyIncome(
                month=date(2026, 7, 1),
                dividend=Decimal("45.50"),
                jcp=Decimal("17"),
                rendimento=Decimal("82.40"),
                interest=Decimal("0"),
            ),
            MonthlyIncome(
                month=date(2026, 8, 1),
                dividend=Decimal("0"),
                jcp=Decimal("0"),
                rendimento=Decimal("30"),
                interest=Decimal("12.10"),
            ),
        ],
        "by_ticker": [
            TickerIncome(ticker="MXRF11", income_type=TransactionType.RENDIMENTO, total=Decimal("112.40")),
            TickerIncome(ticker="PETR4", income_type=TransactionType.DIVIDEND, total=Decimal("45.50")),
        ],
    }
    fields.update(overrides)
    return services.IncomeReport(**fields)


def empty_income() -> services.IncomeReport:
    return make_income(by_month=[], by_ticker=[])


def make_asset(**overrides: Any) -> Asset:
    """A registered asset, as the repository would return it.

    Takes the same keyword arguments as ``add_asset``/``update_asset``, so a fake
    can echo back what a form asked to write.
    """
    fields: dict[str, Any] = {"ticker": "PETR4", "target_weight": Decimal("0.2"), "asset_type": AssetType.STOCK}
    fields.update({key: value for key, value in overrides.items() if value is not None})
    return Asset(**fields)


def make_assets() -> list[Asset]:
    """A portfolio with one of each shape: variable income, Tesouro, private CDB."""
    return [
        make_asset(ticker="AUVP11", asset_type=AssetType.FII, target_weight=Decimal("0.3")),
        make_asset(
            ticker="CDB-XP-2027",
            asset_type=AssetType.CDB,
            target_weight=Decimal("0.1"),
            issuer="XP Investimentos",
            indexer=Indexer.CDI,
            rate=Decimal("1.10"),
            is_prefixed=False,
            daily_liquidity=False,
            purchase_date=datetime(2026, 4, 1, tzinfo=UTC),
            maturity_date=datetime(2027, 4, 1, tzinfo=UTC),
        ),
        make_asset(ticker="PETR4", target_weight=Decimal("0.2")),
        make_asset(
            ticker="TESOURO-IPCA-2035",
            asset_type=AssetType.TESOURO,
            target_weight=Decimal("0.2"),
            indexer=Indexer.IPCA_PLUS,
            rate=Decimal("0.065"),
            is_prefixed=False,
            purchase_date=datetime(2026, 1, 10, tzinfo=UTC),
            maturity_date=datetime(2035, 5, 15, tzinfo=UTC),
        ),
    ]


QUOTE_TIME = datetime(2026, 8, 11, 17, 7, tzinfo=UTC)
"""Timestamp da cotacao nas sugestoes de teste. Em UTC, como os provedores mandam:
as telas mostram 14:07, o horario local (America/Sao_Paulo)."""


def make_suggestion(
    *,
    amount: Decimal | None = None,
    prices: Mapping[str, Decimal] | None = None,
    quantities: Mapping[str, Decimal] | None = None,
    values: Mapping[str, Decimal] | None = None,
    **overrides: Any,
) -> AporteSuggestion:
    """A suggestion for the screen tests, honoring manual ``prices`` and pins.

    ``prices`` reprices the variable-income line the way the engine does — shares
    from the informed price — and ``quantities`` / ``values`` pin AUVP11 / the
    CDB, so the screen can be tested against a table that really changed, and not
    only against the call it made. Where the rest of the money goes is the
    engine's business (``tests/test_suggest.py``): here the other line stays put.
    """
    value = amount if amount is not None else Decimal("1500")
    manual = {ticker.upper(): price for ticker, price in (prices or {}).items()}
    auvp_price = manual.get("AUVP11", Decimal("126.25"))
    auvp_shares = (Decimal("1010.00") / auvp_price).to_integral_value(rounding=ROUND_DOWN)
    auvp_pin = (quantities or {}).get("AUVP11")
    if auvp_pin is not None:
        auvp_shares = auvp_pin
    cdb_pin = (values or {}).get("CDB-XP-2027")
    fields: dict[str, Any] = {
        "amount": value,
        "items": [
            TickerSuggestion(
                ticker="AUVP11",
                asset_type=AssetType.FII,
                price=auvp_price,
                allocation=Decimal("1010.00"),
                quantity=auvp_shares,
                effective_cost=auvp_shares * auvp_price,
                is_pinned=auvp_pin is not None,
                target_weight=Decimal("0.3"),
                weight_after=Decimal("0.2840"),
                current_weight=Decimal("0.2610"),
                quoted_price=Decimal("126.25"),
                is_manual_price="AUVP11" in manual,
                price_source="brapi",
                as_of=QUOTE_TIME,
            ),
            TickerSuggestion(
                ticker="CDB-XP-2027",
                asset_type=AssetType.CDB,
                price=Decimal("811.20"),
                allocation=cdb_pin if cdb_pin is not None else Decimal("489.50"),
                quantity=None,  # renda fixa vai por valor, nao por cota
                effective_cost=cdb_pin if cdb_pin is not None else Decimal("489.50"),
                is_pinned=cdb_pin is not None,
                target_weight=Decimal("0.1"),
                weight_after=Decimal("0.0980"),
                current_weight=Decimal("0.0710"),
                quoted_price=Decimal("811.20"),
                price_source="calculado",
            ),
        ],
        "total_allocated": Decimal("1499.50"),
        "estimated_fees": Decimal("0.33"),  # 0.032% do AUVP11, para cima; o CDB nao paga
        "leftover": Decimal("0.17"),
        "warnings": [],
    }
    fields.update(overrides)
    return AporteSuggestion(**fields)


def make_withdrawal(*, amount: Decimal | None = None, **overrides: Any) -> WithdrawalSuggestion:
    """A withdrawal for the screen tests: NB1011 on its way out, then the CDB by value.

    The order and the numbers are the engine's business (``tests/test_withdraw.py``);
    here they only have to be something the screen can be checked against.
    """
    fields: dict[str, Any] = {
        "amount": amount if amount is not None else Decimal("5000"),
        "items": [
            TickerWithdrawal(
                ticker="NB1011",
                asset_type=AssetType.ETF,
                price=Decimal("98.40"),
                allocation=Decimal("4500.00"),
                quantity=Decimal("46"),
                gross=Decimal("4526.40"),
                income_tax=Decimal("120.96"),
                target_weight=Decimal("0.1"),
                current_weight=Decimal("0.1520"),
                weight_after=Decimal("0.1280"),
                stages=(WithdrawalStage.EXITING,),
                price_source="brapi",
                as_of=QUOTE_TIME,
            ),
            TickerWithdrawal(
                ticker="CDB-XP-2027",
                asset_type=AssetType.CDB,
                price=Decimal("811.20"),
                allocation=Decimal("500.00"),
                quantity=None,  # renda fixa sai por valor, nao por cota
                gross=Decimal("500.00"),
                income_tax=Decimal("15.30"),
                target_weight=Decimal("0.1"),
                current_weight=Decimal("0.1100"),
                weight_after=Decimal("0.1050"),
                stages=(WithdrawalStage.EXCESS,),
                price_source="calculado",
            ),
        ],
        "retired": True,
        "warnings": ["NB1011 em saída na trajetória: vendido primeiro"],
    }
    fields.update(overrides)
    return WithdrawalSuggestion(**fields)


def make_annual_rebalance(**overrides: Any) -> AnnualRebalance:
    """An annual rebalance for the screen tests: NB1011 on its way out sells, the CDB
    sells above the band, B5P211 buys and MUND11 holds.

    The numbers are the engine's business (``tests/test_annual_rebalance.py``); here
    they only have to be something the screen can be checked against.
    """
    fields: dict[str, Any] = {
        "year": 2061,
        "threshold": Decimal("0.05"),
        "items": [
            RebalanceItem(
                ticker="NB1011",
                asset_type=AssetType.ETF,
                recommendation=Recommendation.SELL,
                price=Decimal("98.40"),
                quantity=Decimal("46"),
                value=Decimal("4526.40"),
                income_tax=Decimal("120.96"),
                target_weight=Decimal("0.1"),
                current_weight=Decimal("0.1520"),
                weight_after=Decimal("0.1000"),
                sale_reason=SaleReason.EXITING,
                price_source="brapi",
                as_of=QUOTE_TIME,
            ),
            RebalanceItem(
                ticker="CDB-XP-2027",
                asset_type=AssetType.CDB,
                recommendation=Recommendation.SELL,
                price=Decimal("811.20"),
                quantity=None,  # renda fixa sai por valor, nao por cota
                value=Decimal("500.00"),
                income_tax=Decimal("15.30"),
                target_weight=Decimal("0.1"),
                current_weight=Decimal("0.1600"),
                weight_after=Decimal("0.1500"),
                sale_reason=SaleReason.DRIFT,
                price_source="calculado",
            ),
            RebalanceItem(
                ticker="B5P211",
                asset_type=AssetType.ETF,
                recommendation=Recommendation.BUY,
                price=Decimal("101.50"),
                quantity=Decimal("47"),
                value=Decimal("4770.50"),
                income_tax=None,
                target_weight=Decimal("0.5"),
                current_weight=Decimal("0.4380"),
                weight_after=Decimal("0.4870"),
                price_source="brapi",
                as_of=QUOTE_TIME,
            ),
            RebalanceItem(
                ticker="MUND11",
                asset_type=AssetType.ETF,
                recommendation=Recommendation.HOLD,
                price=Decimal("120.00"),
                quantity=None,
                value=Decimal("0"),
                income_tax=None,
                target_weight=Decimal("0.3"),
                current_weight=Decimal("0.2500"),
                weight_after=Decimal("0.2630"),
                price_source="brapi",
                as_of=QUOTE_TIME,
            ),
        ],
        "estimated_fees": Decimal("1.53"),
        "warnings": ["NB1011 em saída na trajetória: vendido até o alvo"],
    }
    fields.update(overrides)
    return AnnualRebalance(**fields)


def make_cycle(**overrides: Any) -> services.CycleStatus:
    fields: dict[str, Any] = {
        "period_months": 12,
        "last_evaluation": date(2026, 2, 10),
        "next_evaluation": date(2027, 2, 10),
        "days": 182,
    }
    fields.update(overrides)
    return services.CycleStatus(**fields)


def make_settings(**changed: Any) -> list[SettingEntry]:
    """Every supported key at its default, except the ones passed in as set."""
    return [
        SettingEntry(
            key=key,
            value=changed.get(key, spec.default),
            type_name=spec.type_name,
            description=spec.description,
            is_default=key not in changed,
            updated_at=None if key not in changed else datetime(2026, 8, 12, 9, 30, tzinfo=UTC),
        )
        for key, spec in sorted(SETTINGS.items())
    ]


def make_transaction(kind: TransactionType, **entry: Any) -> Transaction:
    """A persisted transaction, as a repository would return it.

    Takes the same keyword arguments as the ``record_*`` services, so a fake can
    echo back what the form asked to write.
    """
    zero = Decimal("0")
    shares = entry.get("shares", zero)
    unit_price = entry.get("unit_price", zero)
    fees = entry.get("fees", zero)
    amount = entry.get("amount")
    gross = amount if amount is not None else shares * unit_price
    return Transaction(
        id=entry.get("id", 7),
        ticker=entry.get("ticker", "PETR4"),
        transaction_type=kind,
        date=entry.get("when", datetime(2026, 8, 12, tzinfo=UTC)),
        shares=shares,
        unit_price=unit_price,
        total_investment=gross,
        fees=fees,
        total_cost=gross + fees if kind is TransactionType.BUY else fees,
        tax_withheld=entry.get("tax_withheld") or zero,
    )


def make_sale(*, cleared: ClearedTarget | None = None, **entry: Any) -> services.SaleOutcome:
    """What ``services.record_sell`` hands back: the sale, plus a target it closed.

    ``cleared`` is what a total sale produces (see :mod:`bogle.closeout`); the
    default is the ordinary case of a sale that leaves the position open.
    """
    return services.SaleOutcome(make_transaction(TransactionType.SELL, **entry), cleared)


def make_cleared_target(ticker: str = "AUVP11", previous: str = "0.3") -> ClearedTarget:
    return ClearedTarget(ticker=ticker, previous_target=Decimal(previous))


def make_ledger() -> list[Transaction]:
    """A small ledger: two tickers, a trade of each kind and an income event."""
    return [
        make_transaction(
            TransactionType.BUY,
            id=1,
            ticker="AUVP11",
            when=datetime(2026, 3, 10, tzinfo=UTC),
            shares=Decimal("3"),
            unit_price=Decimal("126.25"),
            fees=Decimal("0.13"),
        ),
        make_transaction(
            TransactionType.DIVIDEND,
            id=2,
            ticker="PETR4",
            when=datetime(2026, 5, 15, tzinfo=UTC),
            amount=Decimal("45.50"),
        ),
        make_transaction(
            TransactionType.SELL,
            id=3,
            ticker="AUVP11",
            when=datetime(2026, 6, 20, tzinfo=UTC),
            shares=Decimal("1"),
            unit_price=Decimal("130"),
            fees=Decimal("0.13"),
            tax_withheld=Decimal("0.01"),
        ),
    ]


def make_import_plan(*, fee_rate: Decimal | None = None, replace: bool = False, new: bool = True) -> ImportPlan:
    """A preview with one ticker of each kind the table shows.

    AUVP11 goes in (two purchases and the sale that zeroes it, target still at
    30%), VWRA11 differs from the ledger on 2026-01-09, XPTO11 is not registered
    and NB1011 has a row that could not be read. MUND11 has the ledger's quantity
    on 2026-01-09 but another value (18 at 106.68 against 5 + 13), which
    ``replace`` swaps. ``new=False`` puts AUVP11 in the ledger already, so the plan
    adds nothing new.
    """
    zone = ZoneInfo("America/Sao_Paulo")

    def at(month: int, day: int) -> datetime:
        return datetime(2026, month, day, tzinfo=zone)

    def trade(
        row: int,
        ticker: str,
        when: datetime,
        shares: str,
        kind: TransactionType = TransactionType.BUY,
        price: str = "100",
    ) -> Trade:
        return Trade(row=row, when=when, kind=kind, ticker=ticker, shares=Decimal(shares), unit_price=Decimal(price))

    statement = Statement(
        trades=(
            trade(2, "AUVP11", at(9, 2), "9", TransactionType.SELL),
            trade(3, "AUVP11", at(3, 10), "4"),
            trade(4, "AUVP11", at(3, 10), "5"),
            trade(5, "VWRA11", at(1, 9), "72"),
            trade(6, "XPTO11", at(1, 9), "1"),
            trade(9, "MUND11", at(1, 9), "5", price="106.70"),
            trade(10, "MUND11", at(1, 9), "13", price="106.67"),
        ),
        ignored_markets=(("Mercado Fracionário", 1),),
        errors=(RowError(8, "NB1011", "quantidade não numérica"),),
        rows=9,
    )
    hundred = Decimal("100")
    ledger = [
        make_transaction(TransactionType.BUY, ticker="VWRA11", when=at(1, 9), shares=Decimal("70")),
        make_transaction(
            TransactionType.BUY,
            id=8,
            ticker="MUND11",
            when=at(1, 9),
            shares=Decimal("18"),
            unit_price=Decimal("106.68"),
            fees=Decimal("0.63"),
        ),
    ]
    if not new:
        ledger += [
            make_transaction(
                TransactionType.BUY, ticker="AUVP11", when=at(3, 10), shares=Decimal("9"), unit_price=hundred
            ),
            make_transaction(
                TransactionType.SELL, ticker="AUVP11", when=at(9, 2), shares=Decimal("9"), unit_price=hundred
            ),
        ]
    assets = [
        Asset("AUVP11", Decimal("0.3"), AssetType.ETF),
        Asset("MUND11", Decimal("0"), AssetType.ETF),
        Asset("NB1011", Decimal("0.2"), AssetType.ETF),
        Asset("VWRA11", Decimal("0.5"), AssetType.ETF),
    ]
    return build_plan(statement, assets=assets, ledger=ledger, fee_rate=fee_rate, replace=replace)


GLIDE_POINTS: dict[int, dict[str, Decimal]] = {
    39: {"MUND11": Decimal("0.70"), "NB1011": Decimal("0.25"), "B5P211": Decimal("0.05")},
    59: {"MUND11": Decimal("0.45"), "NB1011": Decimal("0.10"), "B5P211": Decimal("0.45")},
    71: {"MUND11": Decimal("0.30"), "B5P211": Decimal("0.70")},
}
GLIDE_TICKERS = ("B5P211", "MUND11", "NB1011", "PETR4")
"""Registered tickers: the three of the trajectory and one out of it."""


def make_glide_state(
    *, birth_year: int | None = 1986, points: dict[int, dict[str, Decimal]] | None = None
) -> services.GlideState:
    """The trajectory of the issue for someone who is 40 in :data:`TODAY`."""
    points = GLIDE_POINTS if points is None else points
    schedule = None
    if birth_year is not None and points:
        schedule = glide_schedule(ActiveGlidePath(points=points, birth_year=birth_year), TODAY.year)
    return services.GlideState(
        view=GlideView(birth_year=birth_year, points=points, schedule=schedule), tickers=GLIDE_TICKERS
    )


class ToastSpy:
    """Records the toasts a screen raises, via the public ``notify`` API."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def install(self, monkeypatch: Any, *screen_classes: type) -> None:
        def notify(_screen: Any, message: str, **kwargs: Any) -> None:
            self.calls.append((message, kwargs.get("severity", "information")))

        for screen_class in screen_classes:
            monkeypatch.setattr(screen_class, "notify", notify)

    @property
    def messages(self) -> list[str]:
        return [message for message, _ in self.calls]

    def severity_of(self, fragment: str) -> str | None:
        for message, severity in self.calls:
            if fragment in message:
                return severity
        return None


def make_month_summary(**overrides: Any) -> MonthSummary:
    """November up to the 20th: rent 1500 and food 400 (supermarket 300, restaurants 100)."""
    fields: dict[str, Any] = {
        "month": date(2026, 11, 1),
        "until": SPENDING_TODAY,
        "partial": True,
        "compared": (date(2026, 8, 1), date(2026, 9, 1), date(2026, 10, 1)),
        "accounts": (),
        "groups": (
            GroupSpending(
                HOUSING, Decimal("1500"), None, (CategorySpending("17000000", "Aluguel", Decimal("1500"), None),)
            ),
            GroupSpending(
                FOOD,
                Decimal("400"),
                Decimal("350"),
                (
                    CategorySpending("10000000", "Supermercado", Decimal("300"), Decimal("250")),
                    CategorySpending("10001000", "Restaurantes", Decimal("100"), Decimal("100")),
                ),
            ),
        ),
        "total": Decimal("1900"),
        "total_average": None,
        "income": Decimal("5000"),
        "fixed": Decimal("1500"),
        "variable": Decimal("400"),
        "pace": None,
        "fallback": "Outros",
        "fallback_value": Decimal("0"),
        "last_year": None,
        "merchants": (),
        "shorter": (),
    }
    fields.update(overrides)
    return MonthSummary(**fields)


def make_budget_status(**overrides: Any) -> BudgetStatus:
    """Food at 500: 400 spent, 600 projected."""
    fields: dict[str, Any] = {
        "month": date(2026, 11, 1),
        "today": SPENDING_TODAY,
        "groups": (GroupBudget(FOOD, Decimal("500"), Decimal("400"), Decimal("600")),),
    }
    fields.update(overrides)
    return BudgetStatus(**fields)


def make_spending_overview(**overrides: Any) -> services.SpendingOverview:
    fields: dict[str, Any] = {
        "today": SPENDING_TODAY,
        "month": date(2026, 11, 1),
        "first_month": date(2026, 6, 1),
        "last_synced_at": SPENDING_SYNCED_AT,
        "has_accounts": True,
        "summary": make_month_summary(),
        "budget": make_budget_status(),
        "open_bills": (
            services.OpenBill("Cartão", Decimal("305"), 4, date(2026, 12, 3), date(2026, 12, 10), estimated=True),
        ),
    }
    fields.update(overrides)
    return services.SpendingOverview(**fields)


def make_app(start_mode: str = INVESTMENTS) -> BogleApp:
    return BogleApp(start_mode=start_mode)
