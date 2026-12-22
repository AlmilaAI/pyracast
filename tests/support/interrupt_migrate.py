"""Runs `migrate` against the test database and interrupts it at one statement.

Modes: `ledger` exits 137 at the ledger row of 0002_child, `constraint` exits 137 at the first
foreign key the schema editor deferred, `rejected` sends PostgreSQL a failing statement in place of
that foreign key, `none` interrupts nothing, and `bootstrap <app> <migration_name>` runs full
`migrate` without `ledger_app` and exits 137 on the next ledger insert after that migration
commits, also when it resumes such an interrupted build. Further arguments are passed to migrate.
"""

import os
import sys
from collections.abc import Callable
from typing import Any

import django
from django.conf import settings
from django.core.management import call_command
from django.db import connection

LEDGER_APP = "tests.support.ledger_app"
LEDGER_INSERT = 'INSERT INTO "django_migrations"'


def is_deferred_foreign_key(sql: str) -> bool:
    return sql.startswith("ALTER TABLE") and "ADD CONSTRAINT" in sql and "FOREIGN KEY" in sql


def interrupting(mode: str, *target: str) -> Callable[..., Any]:
    seen_target = False

    def interrupt(
        execute: Callable[..., Any], sql: object, params: Any, many: bool, context: Any
    ) -> Any:
        nonlocal seen_target
        if not isinstance(sql, str):
            return execute(sql, params, many, context)
        if mode == "bootstrap":
            if sql.startswith(LEDGER_INSERT):
                if seen_target:
                    os._exit(137)
                values = tuple(params or ())
                if len(target) == 2 and target[0] in values and target[1] in values:
                    seen_target = True
            return execute(sql, params, many, context)
        if mode == "ledger" and sql.startswith(LEDGER_INSERT) and "0002_child" in (params or ()):
            os._exit(137)
        if mode == "constraint" and is_deferred_foreign_key(sql):
            os._exit(137)
        if mode == "rejected" and is_deferred_foreign_key(sql):
            return execute("SELECT 1/0", None, many, context)
        return execute(sql, params, many, context)

    return interrupt


def main(arguments: list[str]) -> None:
    mode, *target = arguments
    if mode != "bootstrap":
        settings.INSTALLED_APPS = [*settings.INSTALLED_APPS, LEDGER_APP]
    settings.DATABASES["default"]["NAME"] = os.environ["LEDGER_DATABASE"]
    django.setup()
    try:
        with connection.execute_wrapper(interrupting(mode, *target)):
            if mode == "bootstrap":
                call_command("migrate", interactive=False, verbosity=0)
            else:
                call_command("migrate", "ledger_app", *target, verbosity=0)
    finally:
        connection.close()


if __name__ == "__main__":
    main(sys.argv[1:])
