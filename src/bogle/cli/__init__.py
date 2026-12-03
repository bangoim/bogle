from __future__ import annotations

import sys
from datetime import date

import psycopg
import typer
from dotenv import load_dotenv

from bogle import format as fmt
from bogle.annual_rebalance import load_annual_state
from bogle.cli import assets as assets_cli
from bogle.cli import backup as backup_cli
from bogle.cli import check as check_cli
from bogle.cli import compare as compare_cli
from bogle.cli import config as config_cli
from bogle.cli import dividends as dividends_cli
from bogle.cli import glide as glide_cli
from bogle.cli import history as history_cli
from bogle.cli import import_ as import_cli
from bogle.cli import position as position_cli
from bogle.cli import profit as profit_cli
from bogle.cli import rebalance as rebalance_cli
from bogle.cli import returns as returns_cli
from bogle.cli import spending as spending_cli
from bogle.cli import status as status_cli
from bogle.cli import suggest as suggest_cli
from bogle.cli import transactions as transactions_cli
from bogle.cli import withdraw as withdraw_cli
from bogle.db import get_connection, migrate_if_pending, migrated_notice
from bogle.domain.errors import BogleError
from bogle.glide_path import application_notice, apply_glide_path_if_due, failure_notice
from bogle.rebalancing import annual_rebalance_notice, overdue_notice
from bogle.settings import (
    DECIMAL_SEPARATOR,
    DEFAULT_DECIMAL_SEPARATOR,
    LAST_REBALANCE_DATE,
    REBALANCE_PERIOD_MONTHS,
    get_setting,
)

app = typer.Typer(
    help="bogle - CLI tool for passive portfolio rebalancing.",
    # Sem subcomando o bogle abre a TUI (issue #73), entao o help deixa de ser
    # o comportamento default de `bogle` sem argumentos.
    invoke_without_command=True,
)

app.command("add", help="Adicionar um novo ativo à carteira.")(assets_cli.add)
app.command("update", help="Atualizar o peso-alvo e/ou o tipo de um ativo.")(assets_cli.update)
app.command("remove", help="Remover um ativo da carteira.")(assets_cli.remove)
app.command("list", help="Listar todos os ativos cadastrados.")(assets_cli.list_assets)

app.command("buy", help="Registrar uma compra.")(transactions_cli.buy)
app.command("sell", help="Registrar uma venda (parcial ou total).")(transactions_cli.sell)
app.command("income", help="Registrar um provento (dividendo, JCP, rendimento, juros).")(transactions_cli.income)
app.command("transactions", help="Listar transações registradas.")(transactions_cli.list_transactions)

app.command("position", help="Posição atual: tabela por ativo + totais, lucro do mês e proventos (preços ao vivo).")(
    position_cli.position
)
app.command("suggest", help="Sugerir a divisão de um aporte para reduzir o drift.")(suggest_cli.suggest)
app.command("withdraw", help="Sugerir de quais ativos sacar na aposentadoria (só sugere, não vende).")(
    withdraw_cli.withdraw
)
app.command("rebalance", help="Plano da venda anual de rebalanceamento na aposentadoria (só mostra; --done registra).")(
    rebalance_cli.rebalance
)
app.command("status", help="Mostrar em que pé está o ciclo de avaliação de rebalanceamento.")(status_cli.status)
app.command("check", help="Listar as pendências da carteira (para o launchd/cron).")(check_cli.check)
app.command("dividends", help="Proventos recebidos, por mês ou por ticker.")(dividends_cli.dividends)
app.command("return", help="Rentabilidade da carteira (TWR), opcionalmente vs índices.")(returns_cli.return_)
app.command("compare", help="Comparar a carteira com índices (base 100).")(compare_cli.compare)
app.command("history", help="Evolução do patrimônio ao longo do tempo.")(history_cli.history)
app.command("profit", help="Lucro decomposto: ganho de capital + proventos.")(profit_cli.profit)

app.command("backup", help="Gravar um backup do banco (pg_dump), fora do repositório.")(backup_cli.backup)
app.command("restore", help="Substituir o banco por um backup, tudo ou nada, com confirmação.")(backup_cli.restore_)
app.command("import", help="Importar compras e vendas do extrato de Negociação da B3 (.xlsx), com prévia.")(
    import_cli.import_
)

_AS_IS = frozenset({"backup", "restore"})
"""Commands that take the database as it is: no migration before them.

A backup taken after migrating would not be a copy of the database it was asked
of — and when the migration fails (003 refuses bad rows), there would be no backup
at all, at the exact moment it is needed. A restore replaces the database whole,
then migrates the result itself (:func:`bogle.backup.restore`).
"""

transaction_app = typer.Typer(help="Operações sobre uma transação individual.", no_args_is_help=True)
transaction_app.command("remove", help="Remover uma transação pelo ID.")(transactions_cli.remove)
app.add_typer(transaction_app, name="transaction")

config_app = typer.Typer(help="Ler e alterar configurações do usuário.", no_args_is_help=True)
config_app.command("get", help="Mostrar o valor de uma configuração.")(config_cli.get)
config_app.command("set", help="Definir o valor de uma configuração.")(config_cli.set_)
config_app.command("unset", help="Reverter uma configuração ao default.")(config_cli.unset)
config_app.command("list", help="Listar todas as configurações.")(config_cli.list_settings)
app.add_typer(config_app, name="config")

glide_app = typer.Typer(help="Trajetória de alvos por idade, aplicada todo 01/01.", no_args_is_help=True)
glide_app.command("set", help="Criar ou substituir o ponto de uma idade (TICKER=PESO; omitido = 0).")(glide_cli.set_)
glide_app.command("remove", help="Remover o ponto de uma idade.")(glide_cli.remove)
glide_app.command("show", help="Alvos ano a ano, do ano corrente até o último ponto.")(glide_cli.show)
glide_app.command("clear", help="Apagar a trajetória; os alvos atuais ficam como estão.")(glide_cli.clear)
app.add_typer(glide_app, name="glide")

spending_app = typer.Typer(
    help="Gastos do Meu Pluggy (sincroniza sozinho depois de 24 h).",
    no_args_is_help=True,
)
spending_app.command("sync", help="Sincronizar agora contas, transações e faturas.")(spending_cli.sync)
spending_app.command("status", help="Último sync, última transação e cobertura de cada conta.")(spending_cli.status)
spending_app.command(
    "mark", help="Marcar o que uma transação é (gasto, transferência própria, ignorada...), acima das regras."
)(spending_cli.mark)
spending_app.command(
    "categorize", help="Trocar a categoria de uma transação, acima da regra e da Pluggy (--rule cria uma regra)."
)(spending_cli.categorize)
spending_app.command("summary", help="Gastos do mês por grupo e categoria, contra a média dos meses anteriores.")(
    spending_cli.summary
)
spending_app.command("trend", help="Gasto mês a mês, total ou de um grupo, em tabela e gráfico.")(spending_cli.trend)
spending_app.command(
    "bills", help="Faturas do cartão: fechadas com conciliação, a aberta e as parcelas a lançar; ou uma fatura."
)(spending_cli.bills)
spending_app.command("installments", help="Compras parceladas em andamento: parcela atual, valor e quanto falta.")(
    spending_cli.installments
)

groups_app = typer.Typer(
    help="Grupos de categorias: sem subcomando, lista os grupos e as categorias sem grupo.",
    invoke_without_command=True,
)
groups_app.callback()(spending_cli.groups)
groups_app.command("create", help="Criar um grupo (natureza: fixo ou variavel).")(spending_cli.create_group_)
groups_app.command("rename", help="Renomear um grupo.")(spending_cli.rename_group_)
groups_app.command("nature", help="Mudar a natureza de um grupo (fixo ou variavel).")(spending_cli.group_nature)
groups_app.command("map", help="Pôr uma categoria (e as filhas dela) num grupo.")(spending_cli.map_category_)
groups_app.command("remove", help="Remover um grupo; --to diz para onde vão as categorias dele.")(
    spending_cli.remove_group_
)
spending_app.add_typer(groups_app, name="groups")

rules_app = typer.Typer(
    help="Regras de categoria: sem subcomando, lista as regras (a mais nova vence).",
    invoke_without_command=True,
)
rules_app.callback()(spending_cli.rules)
rules_app.command("remove", help="Remover uma regra; as transações dela voltam a outra regra ou à Pluggy.")(
    spending_cli.remove_rule_
)
rules_app.command("undo", help="Desfazer a última regra criada: as transações voltam ao que eram.")(
    spending_cli.undo_rule
)
spending_app.add_typer(rules_app, name="rules")

budget_app = typer.Typer(
    help="Orçamento mensal por grupo: sem subcomando, o mês corrente de cada grupo com limite.",
    invoke_without_command=True,
)
budget_app.callback()(spending_cli.budget)
budget_app.command("set", help="Definir o limite mensal de um grupo (sem valor, sugere a mediana dos últimos meses).")(
    spending_cli.set_budget_
)
budget_app.command("remove", help="Tirar um grupo do orçamento.")(spending_cli.remove_budget_)
spending_app.add_typer(budget_app, name="budget")
app.add_typer(spending_app, name="spending")


def _read_preferences() -> tuple[str, str | None, str | None]:
    """The display separator, the overdue-cycle reminder and the annual-rebalance
    reminder (issue #81), in one connection.

    Best-effort by design: any failure (database down, migrations pending) leaves
    the default number format and no reminder, instead of breaking the command
    that follows.
    """
    today = date.today()
    try:
        conn = get_connection()
        try:
            separator = get_setting(conn, DECIMAL_SEPARATOR)
            period = get_setting(conn, REBALANCE_PERIOD_MONTHS)
            last = get_setting(conn, LAST_REBALANCE_DATE)
            annual = load_annual_state(conn, today)
        finally:
            conn.close()
    except Exception:
        return DEFAULT_DECIMAL_SEPARATOR, None, None
    return separator, overdue_notice(last, period, today=today), annual_rebalance_notice(annual)


def _update_schema() -> None:
    """Apply pending migrations before the command touches the database.

    A version that ships a migration cannot depend on the user remembering to
    apply it: before this, the sale that empties a position hit the ``CHECK`` that
    006 relaxes, and the error surfaced on the sale — the wrong moment, in the
    wrong words. The check is one query; the line on stderr only appears when
    something was applied.
    """
    applied = migrate_if_pending()
    if applied:
        typer.echo(f"aviso: {migrated_notice(applied)}", err=True)


def _apply_glide_path() -> None:
    """Write the year's targets of the glide path on the first run of the year.

    Announced on stderr, like the migrations: it changes the user's targets on the
    app's own initiative. A failure never stops the command — the year is not
    recorded, so the next run tries again — but it is said, or the targets would
    stay last year's in silence.
    """
    try:
        conn = get_connection()
        try:
            notice = application_notice(apply_glide_path_if_due(conn, date.today()))
        finally:
            conn.close()
    except Exception as exc:
        typer.echo(f"aviso: {failure_notice(str(exc))}", err=True)
        return
    if notice is not None:
        typer.echo(f"aviso: {notice}", err=True)


def _is_interactive() -> bool:
    """True when both ends are a real terminal, which a full-screen TUI needs.

    Keeps ``bogle | cat`` (and any non-tty invocation) printing the help instead
    of blowing up inside Textual.
    """
    return sys.stdin.isatty() and sys.stdout.isatty()


@app.callback()
def _main(ctx: typer.Context) -> None:
    """Catch-all entry point. Subcommand runs after this returns."""
    if ctx.invoked_subcommand is None:
        # `bogle` sem argumentos abre a interface interativa (issue #73);
        # `bogle --help` e `bogle <comando>` seguem intocados.
        if not _is_interactive():
            # Sem terminal, o comportamento e o mesmo de antes da TUI (quando
            # `no_args_is_help` cuidava disso): help na saida padrao e status 2,
            # que scripts existentes podem estar checando.
            typer.echo(ctx.get_help(), nl=False)
            raise typer.Exit(code=2)
        from bogle.tui import run_tui  # import tardio: comandos diretos nao pagam pelo textual

        run_tui()
        return
    if ctx.invoked_subcommand == "check":
        # O `check` cuida de tudo sozinho (ver bogle.cli.check): migra dentro do
        # proprio tratamento de erro, os avisos sao a saida dele e a trajetoria
        # fica para a proxima execucao que alguem ve.
        return
    if ctx.invoked_subcommand in _AS_IS:
        # So o formato dos numeros: o lembrete de ciclo vencido seria ruido aqui,
        # e migrar e justamente o que estes dois nao podem fazer antes de rodar.
        separator, _, _ = _read_preferences()
        fmt.configure(separator)
        return
    _update_schema()
    separator, notice, annual = _read_preferences()
    fmt.configure(separator)
    # Depois do schema (a tabela da trajetoria pode ter acabado de chegar) e do
    # separador (o aviso tem percentuais).
    _apply_glide_path()
    if ctx.invoked_subcommand == "spending":
        # Os lembretes sao da carteira: num comando de gastos seriam ruido.
        return
    # `status` ja reporta o ciclo por inteiro; avisar de novo seria ruido.
    if notice is not None and ctx.invoked_subcommand != "status":
        typer.echo(f"aviso: {notice}", err=True)
    # Idem para o rebalanceamento anual, e o proprio `rebalance` e a pendencia:
    # avisar antes do `--done` que acabou de resolve-la diria o contrario.
    if annual is not None and ctx.invoked_subcommand not in ("status", "rebalance"):
        typer.echo(f"aviso: {annual}", err=True)


def _run() -> None:
    """Console-script shim: one line on stderr for the failures the app expects.

    A ``BogleError`` is the user's mistake, a connection failure is the database's
    absence, and any other ``psycopg.Error`` — a constraint the schema still
    enforces, a migration that did not apply — is a database state to explain, not
    a bug to dump as a traceback. Anything else *is* a bug and keeps its traceback.
    Same mapping as :func:`bogle.error_messages.message_for`.
    """
    # BRAPI_TOKEN and the PLUGGY_* of the spending sync, from a local .env. A
    # variable already in the environment wins, even empty (`op run` sets them).
    load_dotenv()
    try:
        app()
    except BogleError as exc:
        typer.echo(f"erro: {exc}", err=True)
        sys.exit(1)
    except psycopg.OperationalError:
        typer.echo(
            "erro: não foi possível conectar ao banco de dados. "
            "Verifique BOGLE_DATABASE_URL e se o PostgreSQL está rodando.",
            err=True,
        )
        sys.exit(1)
    except psycopg.Error as exc:
        typer.echo(f"erro no banco de dados: {exc}", err=True)
        sys.exit(1)
