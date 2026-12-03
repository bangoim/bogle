"""Base screen of the Gastos mode: the month at a glance (issue #120).

One panel, read top to bottom in the order of the questions someone asks: how
much is left (the headline), what came in and went out (the month in one line),
how the budget is going (table, then the warnings), what is on the open card
bill, and where the month's spending went (by group). Every block that has
nothing to say is dropped, so the panel is as short as the data.

The headline is the one number the screen is about. With limits on some group it
is the budget's balance (what still fits); without any, it is the month's
leftover (income minus spending). Either way it is shown once: the line of the
month leaves out the leftover when it is the headline, and the budget table
leaves its Total balance empty when it is.

The data loads in a worker thread (:func:`bogle.tui.services.load_spending_overview`).
The automatic sync of Meu Pluggy runs once, when the screen first mounts — which
is the first time the mode is entered in the session. ``r`` rereads the database
only. The month shown (``[`` and ``]``) lives in the mode's state, not here, so
the next screens of the mode will read the same one.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import ClassVar, override

from rich.markup import escape
from rich.table import Table
from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import Footer, Header, Static
from textual.worker import get_current_worker

from bogle import format as fmt
from bogle.error_messages import HANDLED, message_for
from bogle.spending.analysis import MonthSummary, add_months, change, month_label, month_of, printable
from bogle.spending.budget import BudgetStatus, budget_warnings
from bogle.spending.models import AutoSync, GroupNature
from bogle.spending.sync import NO_ACCOUNTS, stamp
from bogle.tui import services
from bogle.tui.modes import spending_mode
from bogle.tui.widgets.metric import Metric

_FITS = "Cabe no orçamento"
_OVER = "Passou do orçamento"
_BALANCE = "Saldo do orçamento"
_LEFTOVER = "Sobra do mês"
_NO_TRANSACTIONS = "Nenhuma transação nas contas de gastos ainda."

_BUDGET_HEADERS = ("Grupo", "Limite", "Gasto", "% usado", "Saldo")
_PROJECTION = "Projeção"

_BLOCKS = ("spending-month", "spending-budget", "spending-warnings", "spending-bills", "spending-groups")

_HELP_NOTES = (
    "Cabe no orçamento: soma dos limites dos grupos menos o gasto do mês nesses grupos. "
    "Estourado, vira Passou do orçamento, com o quanto passou. "
    "Sem nenhum limite, o número é a sobra: o que entrou menos o que saiu. Os limites são "
    "definidos com 'bogle spending budget set <grupo> <valor>'.\n\n"
    "Mês fechado: julgado pelo limite atual (o limite não tem histórico) e sem projeção.\n\n"
    "Projeção: o gasto até hoje no ritmo dos dias corridos, levado ao fim do mês. "
    "Grupos fixos não têm.\n\n"
    "Média: dos 3 meses anteriores, conta a conta. No mês corrente, até o mesmo dia e sem "
    "os grupos fixos.\n\n"
    "Dados até: último sync com o Meu Pluggy que gravou alguma conta. O automático roda ao "
    "abrir o modo, no máximo uma vez a cada 24 h.\n\n"
    "[ e ] trocam o mês, do primeiro com dados até o corrente. A fatura aberta só aparece no "
    "mês corrente."
)
"""How to read the panel, in the help (f1): the same explanation every time, which
would only take lines from the panel itself."""


class SpendingHomeScreen(Screen[None]):
    # O painel nasce com o foco: ele rola com as setas e nao tem campo que consuma
    # as teclas de uma letra (r, m, q).
    AUTO_FOCUS = "#spending"
    HELP_NOTES: ClassVar[str] = _HELP_NOTES
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("q", "app.quit", "Sair"),
        Binding("r", "reload", "Atualizar"),
        Binding("left_square_bracket", "shift_month(-1)", "Mês", key_display="[ ]"),
        Binding("right_square_bracket", "shift_month(1)", "Mês", show=False),
        Binding("m", "app.toggle_mode", "Investimentos"),
        # O apelido da App com a mesma descricao: a ajuda junta as duas teclas numa linha.
        Binding("f2", "app.toggle_mode", "Investimentos", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.overview: services.SpendingOverview | None = None
        """Last loaded month; ``None`` until the worker finishes (or after a failure)."""
        self.note = ""
        self.month_line = ""
        self.warnings = ""
        self.bills = ""
        """Plain text of the blocks (read by the tests)."""
        self.budget_rows: list[tuple[str, ...]] = []
        self.group_headers: tuple[str, ...] = ()
        self.group_rows: list[tuple[str, ...]] = []
        """Plain text of the two tables (read by the tests)."""
        self._may_be_stale = False
        """True once a screen that can write has been opened from this one."""
        self._generation = 0
        """Counts the loads asked for; a result from an older one is dropped."""

    @override
    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll(id="spending"), Vertical(id="spending-summary"):
            yield Metric(_FITS, id="spending-headline")
            yield Static(id="spending-month")
            yield Static(id="spending-budget")
            yield Static(id="spending-warnings")
            yield Static(id="spending-bills")
            yield Static(id="spending-groups")
            yield Static(id="spending-note")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#spending-summary").border_title = "Gastos"
        for block in (*_BLOCKS, "spending-note"):
            self.query_one(f"#{block}").display = False
        self._start_load()
        # So aqui, e nao no resume: o resume vem dobrado na primeira entrada de um
        # modo, e voltar de outra tela nao e motivo para falar com a Pluggy.
        self._auto_sync()

    def on_screen_resume(self) -> None:
        # Voltando de uma tela aberta daqui (um lancamento, uma regra) os numeros
        # podem estar velhos. A ajuda tambem suspende a tela, mas nao escreve nada.
        if self._may_be_stale:
            self._may_be_stale = False
            self._reload()

    def render_amounts(self) -> None:
        """Redraw the panel after the privacy toggle (see ``BogleApp``)."""
        # So redesenha: o mes do modo pode ja apontar para uma carga em andamento.
        if self.overview is not None:
            self._show(self.overview)

    # --- navegacao ------------------------------------------------------

    def _open(self, screen: Screen[None]) -> None:
        """Open a screen that may write; the panel reloads when it comes back."""
        self._may_be_stale = True
        self.app.push_screen(screen)

    def action_reload(self) -> None:
        self._reload()

    def action_shift_month(self, delta: int) -> None:
        """Move the month by ``delta``, inside the range from the first month with data to the running one."""
        overview = self.overview
        if overview is None or overview.first_month is None:
            return
        current = month_of(overview.today)
        shown = spending_mode(self.app).month or current
        target = add_months(shown, delta)
        if not overview.first_month <= target <= current:
            return
        spending_mode(self.app).month = None if target == current else target
        self._reload()

    def _reload(self) -> None:
        headline = self.query_one("#spending-headline", Metric)
        headline.reset()
        # Depois de um painel vazio o numero estava escondido: sem isto, a carga
        # (o primeiro sync que baixa tudo, por exemplo) nao teria o "..." na tela.
        headline.display = True
        self._start_load()

    def _start_load(self) -> None:
        self._generation += 1
        self._load(spending_mode(self.app).month, self._generation)

    # --- carga ----------------------------------------------------------

    @work(thread=True, exclusive=True, group="spending-overview")
    def _load(self, month: date | None, generation: int) -> None:
        worker = get_current_worker()
        try:
            overview = services.load_spending_overview(month)
        except HANDLED as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, message_for(exc), generation)
            return
        # Uma carga cancelada (`[` duas vezes seguidas) nao pode sobrescrever a nova.
        if not worker.is_cancelled:
            self.app.call_from_thread(self._loaded, overview, generation)

    def _loaded(self, overview: services.SpendingOverview, generation: int) -> None:
        # O resultado pode ter entrado na fila antes do cancelamento: a geracao
        # e o que garante que so a ultima carga pedida chega a tela.
        if generation != self._generation:
            return
        self.overview = overview
        # O mes pode ter sido ajustado a faixa do seletor: o estado segue o que a tela mostra.
        spending_mode(self.app).month = None if overview.month == month_of(overview.today) else overview.month
        self._show(overview)

    def _failed(self, message: str, generation: int) -> None:
        if generation == self._generation:
            self._show_failure(message)

    @work(thread=True, group="spending-sync")
    def _auto_sync(self) -> None:
        worker = get_current_worker()
        outcome = services.auto_sync_spending()
        # Sair do bogle com a Pluggy ainda respondendo cancela o worker: nao ha
        # mais app para receber o resultado.
        if not worker.is_cancelled:
            self.app.call_from_thread(self._synced, outcome)

    def _synced(self, outcome: AutoSync) -> None:
        if outcome.notice:
            # O titulo diz de onde vem: o aviso pode chegar com o outro modo na tela.
            self.notify(outcome.notice, title="gastos", severity="warning", timeout=10, markup=False)
        # Um sync que rodou sem gravar nenhuma conta nao mudou nada no banco.
        if outcome.ran and (outcome.report is None or outcome.report.applied):
            self._reload()

    # --- desenho --------------------------------------------------------

    def _show(self, overview: services.SpendingOverview) -> None:
        """Draw ``overview``; touches no state, so a redraw is safe while another load runs."""
        self.query_one("#spending-summary").border_title = _title(overview)
        summary, budget = overview.summary, overview.budget
        if summary is None or budget is None:
            self._show_empty(NO_ACCOUNTS if not overview.has_accounts else _NO_TRANSACTIONS)
            return
        headline = self.query_one("#spending-headline", Metric)
        caption, value = _headline(summary, budget)
        headline.set_caption(caption)
        headline.show(value)
        headline.display = True
        self.month_line = self._fill("spending-month", _month_line(summary, with_leftover=bool(budget.groups)))
        budget_headers, budget_markup = _budget_markup(budget)
        self.budget_rows = [_plain(row) for row in budget_markup]
        self._fill_table("spending-budget", budget_headers, self.budget_rows, budget_markup)
        self.warnings = self._fill("spending-warnings", fmt.attention(_warning_lines(budget)))
        self.bills = self._fill(
            "spending-bills", "\n".join(_bill_line(bill, overview.today) for bill in overview.open_bills)
        )
        group_markup = _group_markup(summary)
        self.group_rows = [_plain(row) for row in group_markup]
        self.group_headers = _group_headers(summary) if group_markup else ()
        self._fill_table("spending-groups", self.group_headers, self.group_rows, group_markup)
        self.note = self._fill("spending-note", "")

    def _show_empty(self, markup: str) -> None:
        """No month to show: no accounts yet, or no transaction in them."""
        self.query_one("#spending-headline", Metric).display = False
        self.month_line = self.warnings = self.bills = ""
        self.budget_rows = []
        self.group_headers = ()
        self.group_rows = []
        for block in _BLOCKS:
            self.query_one(f"#{block}").display = False
        self.note = self._fill("spending-note", f"[yellow]{escape(markup)}[/yellow]")

    def _show_failure(self, message: str) -> None:
        # Sem mes guardado: um redraw (o toggle de privacidade) nao pode
        # ressuscitar numeros que a tela acabou de dizer que nao tem.
        self.overview = None
        headline = self.query_one("#spending-headline", Metric)
        headline.show(fmt.DASH)
        headline.display = True
        self.month_line = self.warnings = self.bills = ""
        self.budget_rows = []
        self.group_headers = ()
        self.group_rows = []
        for block in _BLOCKS:
            self.query_one(f"#{block}").display = False
        self.note = self._fill("spending-note", f"[red]{escape(message)}[/red]")
        self.notify(message, title="erro", severity="error", timeout=10, markup=False)

    def _fill(self, block: str, markup: str) -> str:
        """Put ``markup`` in the block (hidden when empty) and return its plain text."""
        rendered = Text.from_markup(markup)
        widget = self.query_one(f"#{block}", Static)
        widget.update(rendered)
        widget.display = bool(rendered.plain)
        return rendered.plain

    def _fill_table(
        self, block: str, headers: tuple[str, ...], plain: list[tuple[str, ...]], markup: list[tuple[str, ...]]
    ) -> None:
        widget = self.query_one(f"#{block}", Static)
        widget.display = bool(plain)
        widget.update(_table(headers, markup) if plain else "")


# --- funcoes puras ------------------------------------------------------


def _title(overview: services.SpendingOverview) -> str:
    """What the panel measures: the month (up to which day, when running) and how fresh the data is."""
    summary = overview.summary
    title = "Gastos"
    if summary is not None:
        title += f" de {month_label(summary.month)}"
        if summary.partial:
            title += f" até o dia {summary.until.day}"
    if overview.last_synced_at is not None:
        title += f" - dados até {stamp(overview.last_synced_at)}"
    return title


def _headline(summary: MonthSummary, budget: BudgetStatus) -> tuple[str, str]:
    """The caption and the Rich markup of the one number: the budget's balance, or the leftover without limits."""
    if budget.groups:
        balance = budget.total_balance
        if not summary.partial:
            return _BALANCE, fmt.shortfall(balance)
        # Estourado, o numero diz quanto passou: "cabe -200" leria ao contrario.
        if balance < 0:
            return _OVER, _over(-balance)
        return _FITS, fmt.money(balance)
    return _LEFTOVER, fmt.signed(summary.leftover, percent=False)


def _month_line(summary: MonthSummary, *, with_leftover: bool) -> str:
    """The month in one line; the leftover only when it is not already the headline."""
    line = (
        f"O mês em uma conta: entrou {fmt.money(summary.income)}; fixos {fmt.money(summary.fixed)}; "
        f"variável {fmt.money(summary.variable)}"
    )
    if with_leftover:
        line += f"; sobra {fmt.signed_money(summary.leftover)}"
    return line + "."


def _name(name: str, nature: str) -> str:
    """A group's name as Pluggy-side text can be shown: printable, escaped, ``(fixo)`` when fixed."""
    return escape(printable(name)) + (" (fixo)" if nature == GroupNature.FIXED else "")


def _over(value: Decimal) -> str:
    """How much the budget was passed by: red like any shortfall, uncolored while hidden."""
    return fmt.money(value) if fmt.amounts_hidden() else f"[red]{fmt.money(value)}[/red]"


def _budget_markup(budget: BudgetStatus) -> tuple[tuple[str, ...], list[tuple[str, ...]]]:
    """The headers and the rows; the Projeção column only when some group has one (not in a closed month)."""
    if not budget.groups:
        return _BUDGET_HEADERS, []
    projected = any(entry.projection is not None for entry in budget.groups)
    rows: list[tuple[str, ...]] = []
    for entry in budget.groups:
        cells = [
            _name(entry.group.name, entry.group.nature),
            fmt.money(entry.limit),
            fmt.money(entry.spent),
            fmt.pct(entry.used),
            fmt.shortfall(entry.balance),
        ]
        if projected:
            cells.append(fmt.money(entry.projection) if entry.projection is not None else "")
        rows.append(tuple(cells))
    # O saldo do total e o numero principal da tela: aqui ele ficaria dito duas vezes.
    total = ["[bold]Total[/bold]", fmt.money(budget.total_limit), f"[bold]{fmt.money(budget.total_spent)}[/bold]"]
    total += [fmt.pct(budget.total_used), ""]
    if projected:
        total.append("")
    rows.append(tuple(total))
    headers = (*_BUDGET_HEADERS, _PROJECTION) if projected else _BUDGET_HEADERS
    return headers, rows


def _warning_lines(budget: BudgetStatus) -> list[str]:
    return [printable(line) for line in budget_warnings(budget, values=False)]


def _month_count(count: int) -> str:
    return "1 mês" if count == 1 else f"{count} meses"


def _change(value: Decimal, base: Decimal | None) -> str:
    return fmt.signed_pct(change(value, base))


def _group_headers(summary: MonthSummary) -> tuple[str, ...]:
    if not summary.compared:
        return ("Grupo", "No mês")
    average = (
        f"Média até o dia {summary.until.day}" if summary.partial else f"Média de {_month_count(len(summary.compared))}"
    )
    return ("Grupo", "No mês", average, "Variação")


def _group_markup(summary: MonthSummary) -> list[tuple[str, ...]]:
    """One line per group, then the total; the categories stay in the CLI's summary.

    No group, no table: a lone "Total 0.00" would repeat the line of the month.
    """
    if not summary.groups:
        return []
    compared = bool(summary.compared)
    rows: list[tuple[str, ...]] = []
    for entry in summary.groups:
        cells = [f"[bold]{_name(entry.group.name, entry.group.nature)}[/bold]", fmt.money(entry.value)]
        if compared:
            cells += [fmt.money(entry.average), _change(entry.value, entry.average)]
        rows.append(tuple(cells))
    total = ["[bold]Total[/bold]", f"[bold]{fmt.money(summary.total)}[/bold]"]
    if compared:
        total += [fmt.money(summary.total_average), _change(summary.total, summary.total_average)]
    rows.append(tuple(total))
    return rows


def _purchases(count: int) -> str:
    return "1 compra" if count == 1 else f"{fmt.count(count)} compras"


def _in_days(closing: date, today: date) -> str:
    days = (closing - today).days
    return "amanhã" if days == 1 else f"em {days} dias"


def _bill_line(bill: services.OpenBill, today: date) -> str:
    estimated = " (datas estimadas)" if bill.estimated else ""
    return (
        f"Fatura aberta de {escape(printable(bill.card))}: {fmt.money(bill.total)} em {_purchases(bill.purchases)}; "
        f"fecha {_in_days(bill.closing, today)} ({bill.closing.isoformat()}), "
        f"vence em {bill.due.isoformat()}{estimated}."
    )


def _plain(row: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(Text.from_markup(cell).plain for cell in row)


def _table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> Table:
    table = Table(box=None, padding=(0, 2, 0, 0), show_edge=False, pad_edge=False, header_style="bold")
    table.add_column(headers[0])
    for header in headers[1:]:
        table.add_column(header, justify="right", no_wrap=True)
    for row in rows:
        table.add_row(*row)
    return table
