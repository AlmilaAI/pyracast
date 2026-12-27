"""Logs the application's slow statements. The server cannot do it: psycopg binds values on the
client, so the text and the plan PostgreSQL would log carry them."""

import json
import logging
import re
from collections.abc import Callable
from time import monotonic
from typing import Any

from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.signals import connection_created

logger = logging.getLogger(__name__)

SLOW_SECONDS = 1.0
# The lock limit: a statement this slow also gets the outline of its plan.
PLAN_SECONDS = 5.0
HEAD, TAIL = 300, 1700
QUOTED = re.compile(r"'(?:[^']|'')*'")
EXPLAINABLE = ("SELECT", "(SELECT", "WITH", "INSERT", "UPDATE", "DELETE")
# Only these keys of a plan are logged: its conditions hold the statement's values.
NAMED = (("Join Type", ""), ("Relation Name", "on "), ("Index Name", "using "), ("CTE Name", "of "))


def outline(node: dict[str, Any]) -> str:
    words = [node["Node Type"], *(prefix + node[key] for key, prefix in NAMED if key in node)]
    text = f"{' '.join(words)} rows={node['Plan Rows']}"
    inner = ", ".join(outline(child) for child in node.get("Plans", ()))
    return f"{text} ({inner})" if inner else text


def plan_of(connection: BaseDatabaseWrapper, statement: str, params: Any) -> str:
    # The driver's own connection: no wrapper runs again, and the rollback leaves no trace.
    raw = connection.connection
    with raw.transaction(force_rollback=True), raw.cursor() as cursor:
        cursor.execute("EXPLAIN (FORMAT JSON) " + statement, params)
        (plans,) = cursor.fetchone()
    root = (json.loads(plans) if isinstance(plans, str) else plans)[0]["Plan"]
    return f"cost={root['Total Cost']} {outline(root)}"


def report(
    connection: BaseDatabaseWrapper,
    statement: Any,
    params: Any,
    seconds: float,
    outcome: str,
    explain: bool,
) -> None:
    text = statement if isinstance(statement, str) else statement.as_string(connection.connection)
    shown = " ".join(QUOTED.sub("'?'", text).split())
    # EXPLAIN covers the first statement of a text only: a second one would run again.
    explain = explain and shown.startswith(EXPLAINABLE) and ";" not in shown
    plan = plan_of(connection, text, params) if explain and seconds >= PLAN_SECONDS else "-"
    if len(shown) > HEAD + TAIL:
        shown = f"{shown[:HEAD]} ... {shown[-TAIL:]}"
    logger.warning(
        "slow_statement seconds=%.2f backend=%s outcome=%s statement=%s plan=%s",
        seconds,
        connection.connection.info.backend_pid,
        outcome,
        shown,
        plan,
    )


def timed(
    execute: Callable[..., Any], sql: Any, params: Any, many: bool, context: dict[str, Any]
) -> Any:
    started = monotonic()
    outcome = "ok"
    try:
        return execute(sql, params, many, context)
    except Exception as error:
        outcome = getattr(error.__cause__, "sqlstate", None) or type(error).__name__
        raise
    finally:
        seconds = monotonic() - started
        if seconds >= SLOW_SECONDS:
            try:
                explain = outcome == "ok" and not many
                report(context["connection"], sql, params, seconds, outcome, explain)
            except Exception as error:
                # Its message may quote values, so only the type is written.
                logger.warning("slow_statement_unreported error_type=%s", type(error).__name__)


def watch(*, connection: BaseDatabaseWrapper, **_: object) -> None:
    if timed not in connection.execute_wrappers:
        # First in the list: a `with execute_wrapper` block that connects lazily pops the last one.
        connection.execute_wrappers.insert(0, timed)


def install() -> None:
    connection_created.connect(watch, dispatch_uid=__name__)
