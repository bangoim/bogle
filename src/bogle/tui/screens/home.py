"""Home screen: logo, headline summary and the menu (issue #73).

The summary is deliberately minimal — four numbers, all measured at the same
point: today, with brapi's D-0 quote on top of the stored closes, or the previous
close (D-1) when there is no quote from today (see
:func:`~bogle.reports.overview.compute_current_overview`). The panel title says
which. It loads in a worker thread with a placeholder in place while it computes,
and an expected failure (database down, provider unreachable) becomes an inline
message plus a toast instead of a crash.
"""

from __future__ import annotations

from typing import ClassVar, override

from rich.markup import escape
from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.widgets import Footer, Header, Static
from textual.worker import get_current_worker

from bogle import format as fmt
from bogle.error_messages import HANDLED, message_for
from bogle.reports.overview import PortfolioOverview
from bogle.reports.valuation import RETRIABLE, with_reasons
from bogle.tui import services
from bogle.tui.screens.assets import AssetsScreen
from bogle.tui.screens.config import ConfigScreen
from bogle.tui.screens.glide import GlidePathScreen
from bogle.tui.screens.menu import Entries, MenuScreen, items_of
from bogle.tui.screens.position import PositionScreen
from bogle.tui.screens.rebalance import RebalanceScreen
from bogle.tui.screens.register import RegisterScreen
from bogle.tui.screens.reports import ReportsScreen
from bogle.tui.screens.status import StatusScreen
from bogle.tui.screens.suggest import SuggestScreen
from bogle.tui.screens.transactions import TransactionsScreen
from bogle.tui.screens.withdraw import WithdrawScreen
from bogle.tui.widgets.menu import Menu, MenuItem, menu_bindings
from bogle.tui.widgets.metric import Metric

# Letras de 4x6 pixels desenhadas com meio-bloco, duas linhas de pixels por
# linha de texto. Em duas linhas de texto — 4 pixels de altura — nao cabem a
# barra do meio nem uma cauda, e o logo saia lido como "bodlc".
LOGO = r"""
█▀▀▄ ▄▀▀▄ ▄▀▀▀ █    █▀▀▀
█▀▀▄ █  █ █ ▀█ █    █▀▀
█▄▄▀ ▀▄▄▀ ▀▄▄▀ █▄▄▄ █▄▄▄
""".strip("\n")

# Status e Config viraram atalhos do rodape (`s` e `c`): sao as duas telas que se
# consulta de vez em quando, e o menu e o que decide a altura da Home — com elas
# dentro, o resumo empurrava o logo para fora do scroll em terminais de altura
# normal. A Trajetoria (#79) entrou como setimo item, o Saque (#80) como oitavo e
# o Rebalancear (#81) como nono: em duas colunas sao cinco linhas, e a Home ainda
# cabe em 80x24 sem scroll (ali o menu e uma coluna so, de nove linhas, e a linha
# que ele ganhou saiu da margem de cima, em app.tcss; o logo sai abaixo de 24).
_ENTRIES: Entries = (
    (MenuItem("1", "position", "Posição", "preços ao vivo, pesos e drift"), PositionScreen),
    (MenuItem("2", "register", "Registrar", "compra, venda, provento ou importação"), RegisterScreen),
    (MenuItem("3", "transactions", "Transações", "listar e remover lançamentos"), TransactionsScreen),
    (MenuItem("4", "suggest", "Aporte", "como dividir para reduzir o drift"), SuggestScreen),
    (MenuItem("5", "reports", "Relatórios", "rentabilidade, histórico, proventos"), ReportsScreen),
    (MenuItem("6", "assets", "Ativos", "cadastrar, atualizar e remover"), AssetsScreen),
    (MenuItem("7", "glide", "Trajetória", "alvos por idade, ano a ano"), GlidePathScreen),
    (MenuItem("8", "withdraw", "Saque", "o que vender na aposentadoria"), WithdrawScreen),
    (MenuItem("9", "rebalance", "Rebalancear", "venda anual na aposentadoria"), RebalanceScreen),
)

MENU_ITEMS = items_of(_ENTRIES)

_COLUMNS = 2
"""O menu e servido em duas colunas: cada item ocupa meia largura e o bloco
inteiro cabe em cinco linhas. Num terminal estreito as duas empilham (app.tcss),
o que devolve a lista de uma coluna sem mudar nada aqui."""

_LEFT = MENU_ITEMS[: (len(MENU_ITEMS) + 1) // _COLUMNS]
_RIGHT = MENU_ITEMS[(len(MENU_ITEMS) + 1) // _COLUMNS :]

_LABEL_WIDTH = max(len(item.label) for item in MENU_ITEMS)
"""A mesma coluna de rotulos nas duas listas: empilhadas (uma coluna so), elas
leem como um menu, e "Rebalancear" (#81), o mais largo, fica so na da direita."""

_HELP_NOTES = (
    '"Cotação de": preço de hoje (D-0) da brapi, que no plano gratuito atualiza a '
    'cada 30 minutos. "Fechamento de": último fechamento, antes do pregão, em fim '
    "de semana ou feriado, ou com a brapi fora do ar.\n\n"
    "Variação: patrimônio menos o custo médio das posições abertas, só o ganho não "
    "realizado. O ganho das vendas fica em Relatórios > Lucro.\n\n"
    "TWR: exclui o efeito de aportes e retiradas e considera proventos. Ativos já "
    "vendidos entram pelo tempo em que estiveram na carteira. Com menos de 12 "
    "meses de carteira, a janela de 12m começa na primeira transação, e as duas "
    "rentabilidades coincidem.\n\n"
    "Tesouro Direto: PU de venda da manhã publicado pelo Tesouro Transparente, do dia "
    "útil anterior. Só aparece na nota de preço atrasado quando o último PU é mais "
    "antigo que isso."
)
"""Como ler o resumo, na ajuda (f1) e nao embaixo dos numeros: e a mesma
explicacao toda vez, e no painel ela ocupava as linhas das notas que mudam."""

_PATRIMONY = "Patrimônio total"
_PATRIMONY_PARTIAL = "Patrimônio parcial"
_VARIATION = "Variação"
_VARIATION_PARTIAL = "Variação parcial"


class HomeScreen(MenuScreen):
    AUTO_FOCUS = "#menu-left"
    ENTRIES = _ENTRIES
    HELP_NOTES: ClassVar[str] = _HELP_NOTES
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("q", "app.quit", "Sair"),
        Binding("r", "reload", "Atualizar"),
        Binding("s", "status", "Status"),
        Binding("c", "config", "Config"),
        Binding("m", "app.toggle_mode", "Gastos"),
        # O apelido da App com a mesma descricao: a ajuda junta as duas teclas numa linha.
        Binding("f2", "app.toggle_mode", "Gastos", show=False),
        # Setas entre as colunas: a lista consome cima/baixo, esquerda/direita nao.
        Binding("left", "focus_column(-1)", "Coluna", show=False),
        Binding("right", "focus_column(1)", "Coluna", show=False),
        *menu_bindings(MENU_ITEMS),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.overview: PortfolioOverview | None = None
        """Last loaded summary; ``None`` until the worker finishes (or after a failure)."""
        self.note = ""
        """Plain text of the note under the metrics (read by the tests)."""
        self._may_be_stale = False
        """True once a screen that can write has been opened from the menu."""

    @override
    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll(id="home"):
            yield Static(LOGO, id="logo")
            with Vertical(id="summary"):
                with Grid(id="metrics"):
                    yield Metric(_PATRIMONY, id="patrimony")
                    yield Metric(_VARIATION, id="variation")
                    yield Metric("Rentabilidade 12m (TWR)", id="twr-12m")
                    yield Metric("Rentabilidade total (TWR)", id="twr-total")
                yield Static(id="summary-note")
            with Horizontal(id="menu"):
                yield Menu(_LEFT, id="menu-left", label_width=_LABEL_WIDTH)
                yield Menu(_RIGHT, id="menu-right", label_width=_LABEL_WIDTH)
        yield Footer()

    @override
    def on_mount(self) -> None:
        super().on_mount()
        self._load_overview()
        self._check_rebalance()

    def render_amounts(self) -> None:
        """Redraw the summary after the privacy toggle (see ``BogleApp``)."""
        if self.overview is not None:
            self._show_overview(self.overview)

    def on_screen_resume(self) -> None:
        # Voltando de uma tela do menu (um lancamento novo, por exemplo) o resumo
        # pode estar velho. A ajuda tambem suspende a Home, mas nao escreve nada:
        # recarregar por causa dela custaria um recalculo D-1 inteiro por consulta.
        if self._may_be_stale:
            self._may_be_stale = False
            self.action_reload()

    # --- navegacao ------------------------------------------------------

    @override
    def action_open(self, item_id: str) -> None:
        self._may_be_stale = True
        super().action_open(item_id)

    def action_status(self) -> None:
        self._open(StatusScreen())

    def action_config(self) -> None:
        self._open(ConfigScreen())

    def _open(self, screen: StatusScreen | ConfigScreen) -> None:
        # Pelo mesmo caminho do menu: a Config grava, entao o resumo pode mudar.
        self._may_be_stale = True
        self.app.push_screen(screen)

    def action_focus_column(self, direction: int) -> None:
        """Move between the two columns of the menu, keeping the row in mind."""
        columns = list(self.query(Menu))
        current = next((index for index, menu in enumerate(columns) if menu.has_focus), 0)
        target = columns[max(0, min(len(columns) - 1, current + direction))]
        # A linha acompanha: sair da terceira da esquerda e cair na primeira da
        # direita seria uma volta ao topo sem motivo.
        row = columns[current].highlighted
        target.focus()
        if row is not None and target.option_count:
            target.highlighted = min(row, target.option_count - 1)

    def action_reload(self) -> None:
        for metric in self.query(Metric):
            metric.reset()
        self._load_overview()

    # --- carga ----------------------------------------------------------

    @work(thread=True, exclusive=True, group="overview")
    def _load_overview(self) -> None:
        worker = get_current_worker()
        try:
            overview = services.load_overview()
        except HANDLED as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._show_failure, message_for(exc))
            return
        # Uma carga cancelada (`r` durante outra) nao pode sobrescrever a nova.
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_overview, overview)

    @work(thread=True, group="rebalance")
    def _check_rebalance(self) -> None:
        # O aviso de ciclo vencido e o do rebalanceamento anual (#81) viraram
        # toasts (na CLI sao linhas em stderr).
        for notice in (services.rebalance_notice(), services.annual_notice()):
            if notice is not None:
                self.app.call_from_thread(
                    self.notify, notice, title="rebalanceamento", severity="warning", timeout=12, markup=False
                )

    def _show_overview(self, overview: PortfolioOverview) -> None:
        self.overview = overview
        self.query_one("#summary").border_title = _summary_title(overview)
        # Com ticker excluido o numero e um subconjunto da carteira: o rotulo diz
        # isso, em vez de deixar so a nota explicando um "total" que nao e total.
        # So estes dois ganham "parcial": em "Rentabilidade total" o total e o
        # periodo (desde a primeira transacao), e "total parcial" leria como se
        # fossem a mesma coisa. Quem esta fora das rentabilidades a nota nomeia.
        patrimony = self.query_one("#patrimony", Metric)
        variation = self.query_one("#variation", Metric)
        patrimony.set_caption(_PATRIMONY_PARTIAL if overview.is_partial else _PATRIMONY)
        variation.set_caption(_VARIATION_PARTIAL if overview.is_partial else _VARIATION)
        patrimony.show(fmt.money(overview.patrimony))
        variation.show(_variation(overview))
        self.query_one("#twr-12m", Metric).show(fmt.signed(overview.twr_12m, percent=True))
        self.query_one("#twr-total", Metric).show(fmt.signed(overview.twr_total, percent=True))
        self._show_note(_note_for(overview))

    def _show_failure(self, message: str) -> None:
        # Sem resumo guardado: um redraw (o toggle de privacidade) nao pode
        # ressuscitar numeros que a tela acabou de dizer que nao tem.
        self.overview = None
        for metric in self.query(Metric):
            metric.show(fmt.DASH)
        self._show_note(f"[red]{escape(message)}[/red]")
        self.notify(message, title="erro", severity="error", timeout=10, markup=False)

    def _show_note(self, markup: str) -> None:
        rendered = Text.from_markup(markup)
        self.note = rendered.plain
        note = self.query_one("#summary-note", Static)
        note.update(rendered)
        # Sem nota, sem a linha: o painel termina nos numeros em vez de numa
        # margem vazia.
        note.display = bool(rendered.plain)


def _variation(overview: PortfolioOverview) -> str:
    """``+516.20  (+7.02%)`` — the percentage is dropped when there is no base."""
    absolute = fmt.signed(overview.variation, percent=False)
    percent = overview.variation_percent
    return absolute if percent is None else f"{absolute}  ({fmt.signed(percent, percent=True)})"


def _listed(tickers: list[str], reasons: dict[str, str]) -> str:
    return escape(with_reasons(tickers, reasons))


def _excluded_note(overview: PortfolioOverview) -> str:
    """Which tickers are out of which numbers, and why each one is.

    Two lists, because they are two different situations: a ticker nothing can
    price is out of all four numbers, while one whose series merely starts after
    the position still counts in the patrimony (its close at D-1 exists) and only
    misses the returns. Saying "out of everything" for the second would hide real
    money and make the Home disagree with the Position screen.

    A third for the tickers sold before the reference date (issue #84): they are
    in the returns for the time they were held, so one that cannot be priced is
    missing from them — but "inside the patrimony" would be false for a position
    worth zero, so the clause says it was sold instead.

    The reason matters too: "no price history" reads like a fact about the asset,
    but two of the four causes are the provider having a bad minute — and those
    the user can do something about, which is why the retry line only shows up
    then. A series that is simply short is not one of them: the provider was
    already asked for everything it has.
    """
    clauses = []
    if overview.excluded:
        clauses.append(
            "fora do patrimônio, da variação e das rentabilidades: "
            f"{_listed(overview.excluded, overview.excluded_reasons)}"
        )
    if overview.excluded_from_returns:
        clauses.append(
            "fora das rentabilidades, mas dentro do patrimônio: "
            f"{_listed(overview.excluded_from_returns, overview.returns_reasons)}"
        )
    if overview.sold_excluded:
        clauses.append(
            f"vendidos, fora das rentabilidades: {_listed(overview.sold_excluded, overview.returns_reasons)}"
        )
    # A primeira clausula continua a frase do "Nota:"; as seguintes viram frase
    # propria, e so por isso ganham maiuscula.
    body = ". ".join([clauses[0], *(clause[0].upper() + clause[1:] for clause in clauses[1:])])
    note = f"[yellow]Nota:[/yellow] {body}."
    if RETRIABLE & set(overview.all_reasons.values()):
        note += " [dim]'r' pede de novo; se insistir, feche e abra o bogle.[/dim]"
    return note


def _summary_title(overview: PortfolioOverview) -> str:
    """What the numbers are measured at: today's quote (D-0), or a past close.

    The time of the quote, and not only the day, because brapi's free plan
    refreshes every 30 minutes: "14:07" says how far behind the market the
    summary may be, which "hoje" would not.
    """
    if overview.quote_time is not None:
        return f"Carteira - cotação de {overview.quote_time:%d-%m-%Y %H:%M}"
    return f"Carteira - fechamento de {overview.as_of:%d-%m-%Y}"


def _quote_failed_note(overview: PortfolioOverview) -> str:
    """Why a weekday summary is a close behind: brapi gave no quote from today."""
    listed = ", ".join(escape(ticker) for ticker in overview.quote_failed)
    return (
        f"[yellow]Nota:[/yellow] sem cotação de hoje na brapi para {listed}; "
        f"resumo do fechamento de {overview.as_of.isoformat()}. [dim]'r' pede de novo.[/dim]"
    )


def _stale_note(overview: PortfolioOverview) -> str:
    """Which tickers are priced before the reference close, and at which one.

    The provider publishes each session's bar on its own schedule: asked for a
    date it has not reached, the valuator answers with the last close it has and
    says nothing. So the panel announces one fechamento while part of the
    portfolio sits on an earlier one — and the user finds the Position screen,
    whose live quote already has the missing day, showing a different patrimony.

    Names the ticker and the date, like the exclusion note does, instead of a
    single "os dados estao atrasados": with both, the difference against the
    Position screen is checkable line by line, which is what turns a number that
    looks wrong into a number that is merely older.

    On a D-0 summary the missing piece is a quote, not a close: the ticker brapi
    did not quote today sits on its last stored close, and the note says so.
    """
    listed = ", ".join(
        f"{escape(ticker)} ({when.isoformat()})" for ticker, when in sorted(overview.stale_prices.items())
    )
    missing = "cotação de hoje" if overview.is_live else f"fechamento de {overview.as_of.isoformat()}"
    return f"[yellow]Nota:[/yellow] sem {missing} para {listed}; avaliados no último fechamento disponível."


def _pending_note(overview: PortfolioOverview) -> str:
    """What was registered after the reference close, and is therefore not here.

    First line of the note on purpose: it is the answer to the question the user
    has at that exact moment — they registered a purchase, came back, and the
    summary is identical. Without it the only reading left is that 'r' is broken.
    """
    count = overview.pending_entries
    entries = "1 lançamento" if count == 1 else f"{count} lançamentos"
    verb = "ainda não entra" if count == 1 else "ainda não entram"
    # Sem valor quando o movimento e zero: um provento nao muda patrimonio nem
    # capital investido, e um "+0.00" ao lado dele soaria como um erro de conta.
    moved = f" ({fmt.signed_money(overview.pending_invested)})" if overview.pending_invested != 0 else ""
    return (
        f"[yellow]Nota:[/yellow] {entries} depois de {overview.as_of.isoformat()}{moved} {verb}: "
        f"o resumo é do fechamento desse dia."
    )


def _note_for(overview: PortfolioOverview) -> str:
    """The note under the metrics: what is pending, how fresh it is, what it is.

    In that order because it is the order of the questions: what I just
    registered is missing, then why the number does not match the live quote,
    then how to read what is on screen.
    """
    lines = [_pending_note(overview)] if overview.has_pending else []
    if overview.quote_failed and not overview.is_live:
        lines.append(_quote_failed_note(overview))
    if overview.has_stale_prices:
        lines.append(_stale_note(overview))
    lines.append(_summary_note(overview))
    return "\n".join(line for line in lines if line)


def _summary_note(overview: PortfolioOverview) -> str:
    if overview.is_empty:
        return "[yellow]Nenhuma transação registrada ainda.[/yellow]"
    if overview.returns_are_partial:
        return _excluded_note(overview)
    if overview.patrimony is None:
        # Carteira inteira comprada depois da referencia: a linha de cima ja
        # explicou o vazio, e repetir "no fechamento de X" seria dizer a mesma
        # coisa duas vezes, com "Nota:" duas vezes.
        if overview.has_pending:
            return ""
        return f"[yellow]Nota:[/yellow] nenhuma posição avaliável no fechamento de {overview.as_of.isoformat()}."
    # O resto e a legenda de sempre (TWR, janela de 12m), que mora na ajuda (f1).
    return ""
