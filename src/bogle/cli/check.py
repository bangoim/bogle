"""``bogle check`` — the portfolio's pendencies, for launchd or cron (issue #108).

Prints one line per pendency (see :mod:`bogle.alerts`) and exits 1 when there is
any, 0 when there is none, 3 when the check itself failed. ``--notify`` also
shows them as a macOS notification, the one channel a scheduled run has: nobody
reads its stdout or stderr.

The connections of Meu Pluggy come last (issue #114): the automatic sync runs
here too, past its 24 h, and the consent, error and stop of each connection
become lines (:mod:`bogle.spending.health`). Without any Pluggy configuration
and nothing stored, that stage is silent and reads nothing.

The budget comes after them (issue #119): a group with a limit that reached
80% or went over it this month (Sao Paulo's month) is a line, once per band:
the band is recorded only after the line went out, the notification included
when ``--notify`` asks for one. A failed notification records nothing, so the
next run says it again. The pace of the budget is not reported here.

The callback in :mod:`bogle.cli` skips this command: the migrations run here,
inside the error handling, and the glide path of 01/01 is left to the next run
someone sees — applied under launchd, its notice would reach nobody.
"""

from __future__ import annotations

import subprocess
import traceback
from collections.abc import Sequence
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import psycopg
import typer

from bogle import format as fmt
from bogle.alerts import CHECK_FAILED, CheckResult, listing, notification_text, settings_alerts, stale_prices_alert
from bogle.data import default_dispatcher
from bogle.db import DEFAULT_TIMEZONE, get_connection, migrate_if_pending, migrated_notice
from bogle.domain.errors import BogleError
from bogle.error_messages import message_for
from bogle.reports.overview import PortfolioOverview, compute_current_overview
from bogle.settings import DECIMAL_SEPARATOR, get_setting
from bogle.spending.budget import BudgetAlert, pending_alerts, record_alerts
from bogle.spending.health import SpendingCheck, check_spending

NOTIFY_SCRIPT = (
    "on run argv",
    'display notification (item 1 of argv) with title "bogle"',
    "end run",
)
"""O texto vai como argumento do ``run``, nunca dentro do script: um ticker ou
uma mensagem de erro com aspas nao tem como virar AppleScript."""

_LOCAL_TZ = ZoneInfo(DEFAULT_TIMEZONE)


def load_overview(today: date) -> PortfolioOverview:
    """The Home summary, with the same prices and the same notion of stale."""
    conn = get_connection()
    try:
        return compute_current_overview(conn, default_dispatcher(), today=today)
    finally:
        conn.close()


def load_spending_alerts(now: datetime) -> SpendingCheck:
    """The connections of Meu Pluggy, after the automatic sync."""
    return check_spending(now)


def load_budget_alerts(now: datetime) -> list[BudgetAlert]:
    """The budget bands reached this month and not yet reported; ``now`` gives Sao Paulo's day."""
    conn = get_connection()
    try:
        return pending_alerts(conn, now.astimezone(_LOCAL_TZ).date())
    finally:
        conn.close()


def record_budget_alerts(alerts: Sequence[BudgetAlert]) -> None:
    """Record the bands as reported, once their lines went out."""
    conn = get_connection()
    try:
        record_alerts(conn, alerts)
    finally:
        conn.close()


def _describe(exc: Exception) -> str:
    """The failure in the CLI's words; an unexpected one also leaves its traceback."""
    if isinstance(exc, BogleError | psycopg.Error):
        return message_for(exc)
    # Bug ou falha de rede de algum cliente: o traceback vai para o stderr (o log
    # do agendador), e a linha curta para a saida e a notificacao.
    traceback.print_exception(exc)
    return f"{type(exc).__name__}: {exc}"


def run_check(today: date, now: datetime | None = None) -> tuple[CheckResult, list[BudgetAlert]]:
    """Every pendency that could be checked, and what could not; and the budget's bands among them.

    The database first: without it nothing else can be known. Then prices, the
    spending connections and the budget, each on its own: a provider down hides
    its own lines, never the others'. The budget's bands come back apart, to be
    recorded by :func:`check` once their lines went out.
    """
    moment = now or datetime.now(UTC)
    try:
        applied = migrate_if_pending()
        if applied:
            typer.echo(f"aviso: {migrated_notice(applied)}", err=True)
        conn = get_connection()
        try:
            # O orcamento tem valores: no formato que o usuario escolheu, como nos outros comandos.
            fmt.configure(get_setting(conn, DECIMAL_SEPARATOR))
            alerts = settings_alerts(conn, today)
        finally:
            conn.close()
    except Exception as exc:
        return CheckResult(errors=[_describe(exc)]), []
    errors: list[str] = []
    try:
        stale = stale_prices_alert(load_overview(today))
    except Exception as exc:
        errors.append(f"preços não verificados ({_describe(exc)})")
    else:
        if stale is not None:
            alerts.append(stale)
    try:
        spending = load_spending_alerts(moment)
    except Exception as exc:
        errors.append(f"conexões de gastos não verificadas ({_describe(exc)})")
    else:
        alerts.extend(spending.alerts)
        errors.extend(spending.errors)
    # Depois das conexoes: o sync automatico de la ja trouxe os gastos de hoje.
    budget: list[BudgetAlert] = []
    try:
        budget = load_budget_alerts(moment)
    except Exception as exc:
        errors.append(f"orçamento não verificado ({_describe(exc)})")
    else:
        alerts.extend(alert.line for alert in budget)
    return CheckResult(alerts=alerts, errors=errors), budget


def send_notification(text: str) -> bool:
    """Show ``text`` in a macOS notification; ``False`` when it did not go out."""
    command = ["osascript"]
    for line in NOTIFY_SCRIPT:
        command += ["-e", line]
    command += ["--", text]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def check(
    notify: bool = typer.Option(False, "--notify", help="Também mostrar as pendências numa notificação do macOS."),
) -> None:
    result, budget = run_check(date.today())
    if result.alerts:
        for line in listing(result.alerts):
            typer.echo(line)
    elif not result.errors:
        typer.echo("Nenhuma pendência.")
    for error in result.errors:
        typer.echo(f"erro: {error}", err=True)

    code = result.exit_code
    reported = True
    # Falha tambem notifica: sob o launchd, uma checagem quebrada em silencio
    # seria lida como "nada pendente".
    if notify and (result.alerts or result.errors) and not send_notification(notification_text(result)):
        typer.echo("erro: notificação não enviada (osascript).", err=True)
        code = CHECK_FAILED
        reported = False
    # Uma faixa do orcamento so conta como avisada depois de sair: sem a
    # notificacao pedida, a proxima execucao avisa de novo.
    if budget and reported:
        try:
            record_budget_alerts(budget)
        except Exception as exc:
            typer.echo(f"erro: avisos de orçamento não registrados ({_describe(exc)})", err=True)
            code = CHECK_FAILED
    raise typer.Exit(code)
