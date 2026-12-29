"""Logs the application's slow statements. The server cannot do it: psycopg binds values on the
client, so the text and the plan PostgreSQL would log carry them. A statement's text is a template
here: values travel as parameters (ruff S608 refuses built SQL)."""

import json
import logging
from collections.abc import Callable
from time import monotonic
from typing import Any

import structlog
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.signals import connection_created
from psycopg import sql

logger = logging.getLogger(__name__)
_events = structlog.stdlib.get_logger(__name__)

SLOW_SECONDS = 1.0
# The lock limit: a statement this slow also gets the outline of its plan.
PLAN_SECONDS = 5.0
SHOWN_START, SHOWN_END = 300, 1700
EXPLAINABLE = ("SELECT", "(SELECT", "WITH", "INSERT", "UPDATE", "DELETE")
# Only these entries of a plan are logged: its conditions hold the statement's values.
PLAN_NAMES = (
    ("Join Type", ""),
    ("Relation Name", "on "),
    ("Index Name", "using "),
    ("CTE Name", "of "),
)


def plan_outline(node: dict[str, Any]) -> str:
    names = (prefix + node[key] for key, prefix in PLAN_NAMES if key in node)
    text = f"{' '.join([node['Node Type'], *names])} rows={node['Plan Rows']}"
    inner = ", ".join(plan_outline(child) for child in node.get("Plans", ()))
    return f"{text} ({inner})" if inner else text


def template_of(statement: sql.Composable, connection: BaseDatabaseWrapper) -> str:
    if isinstance(statement, sql.Composed):
        return "".join(template_of(part, connection) for part in statement)
    if isinstance(statement, sql.Literal):
        return "?"
    return statement.as_string(connection.connection)


def shown_text(connection: BaseDatabaseWrapper, statement: str | sql.Composable) -> str:
    if not isinstance(statement, str):
        statement = template_of(statement, connection)
    text = " ".join(statement.split())
    if len(text) <= SHOWN_START + SHOWN_END:
        return text
    return f"{text[:SHOWN_START]} ... {text[-SHOWN_END:]}"


def plan_of(connection: BaseDatabaseWrapper, statement: str | sql.Composable, params: Any) -> str:
    # The driver's own connection: no wrapper runs again, and the rollback leaves no trace.
    raw = connection.connection
    text = statement if isinstance(statement, str) else statement.as_string(raw)
    # EXPLAIN covers the first statement of a text only: a second one would run again.
    if ";" in text or not text.lstrip().startswith(EXPLAINABLE):
        return "-"
    try:
        with raw.transaction(force_rollback=True), raw.cursor() as cursor:
            cursor.execute("EXPLAIN (FORMAT JSON) " + text, params)
            (plans,) = cursor.fetchone()
    except Exception as error:
        # Its message may quote values, so only the type is written.
        return f"unavailable:{type(error).__name__}"
    root = (json.loads(plans) if isinstance(plans, str) else plans)[0]["Plan"]
    return f"cost={root['Total Cost']} {plan_outline(root)}"


def log_when_slow(
    execute: Callable[..., Any],
    statement: Any,
    params: Any,
    many: bool,
    context: dict[str, Any],
) -> Any:
    started = monotonic()
    outcome = "ok"
    try:
        return execute(statement, params, many, context)
    except Exception as error:
        outcome = getattr(error.__cause__, "sqlstate", None) or type(error).__name__
        raise
    finally:
        seconds = monotonic() - started
        if seconds >= SLOW_SECONDS:
            try:
                connection = context["connection"]
                planned = outcome == "ok" and not many and seconds >= PLAN_SECONDS
                _events.warning(
                    "slow_statement",
                    seconds=round(seconds, 2),
                    backend=connection.connection.info.backend_pid,
                    outcome=outcome,
                    statement=shown_text(connection, statement),
                    plan=plan_of(connection, statement, params) if planned else "-",
                )
            except Exception as error:
                _events.warning("slow_statement_unreported", error_type=type(error).__name__)


def watch_connection(*, connection: BaseDatabaseWrapper, **_: object) -> None:
    if log_when_slow not in connection.execute_wrappers:
        # First in the list: a `with execute_wrapper` block that connects lazily pops the last one.
        connection.execute_wrappers.insert(0, log_when_slow)


def install() -> None:
    connection_created.connect(watch_connection, dispatch_uid=__name__)
