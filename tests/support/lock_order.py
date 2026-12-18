import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from django.db import connection
from psycopg.pq import TransactionStatus

PERSON = "auth_user"
WORKSPACE = frozenset({"accounts_tenant", "regions_region", "plants_plant"})
CALIBRATION_LOCK_ORDER = (
    "accounts_tenant",
    "regions_region",
    "plants_plant",
    "plants_calibrationrun",
)
CALIBRATION_ROW_LOCK = re.compile(
    rf'\bFROM "({"|".join(CALIBRATION_LOCK_ORDER)})" .*\bFOR (?:NO KEY )?UPDATE\b'
)
GUARDED = WORKSPACE | {PERSON}
GUARDED_TABLE = re.compile(
    r"(?<![\w$])(auth_user|accounts_tenant|regions_region|plants_plant)(?![\w$])"
)
ESCAPED_NAME = 'u&"'
ACQUIRING_WORD = re.compile(
    r"(?<![\w$])(?:insert|update|delete|merge|truncate|copy|lock|share)(?![\w$])"
)
LATER_STATEMENT = re.compile(r";\s*\S")
SAVEPOINT_WORD = re.compile(r"(?<![\w$])(?:savepoint|release|rollback)(?![\w$])")
SAVEPOINT_CONTROL = re.compile(
    r"\s*(?P<verb>savepoint|release(?:\s+savepoint)?"
    r"|rollback(?:\s+(?:work|transaction))?\s+to(?:\s+savepoint)?)"
    r'\s+(?:"(?P<quoted>[^"]+)"|(?P<plain>\w+))\s*;?\s*',
    re.IGNORECASE,
)
PERSON_ROW_STATEMENTS = (
    re.compile(
        r'SELECT (?:%s AS "a"|"auth_user"\."\w+"(?: AS "\w+")?'
        r'(?:, "auth_user"\."\w+"(?: AS "\w+")?)*) FROM "auth_user" WHERE (?P<rows>.+?)'
        r'(?: ORDER BY (?:1|"auth_user"\."id") ASC)?(?: LIMIT \d+)?'
        r' FOR (?:NO KEY )?UPDATE(?: OF "auth_user")?'
    ),
    re.compile(r'UPDATE "auth_user" SET "\w+" = %s(?:, "\w+" = %s)* WHERE (?P<rows>.+)'),
    re.compile(r'DELETE FROM "auth_user" WHERE (?P<rows>.+)'),
)
MEMBERSHIP_ONLY_LOCK = re.compile(
    r'SELECT "accounts_membership"\."\w+"(?:, "accounts_membership"\."\w+")*'
    r' FROM "accounts_membership" INNER JOIN "auth_user"'
    r' ON \("accounts_membership"\."user_id" = "auth_user"\."id"\)'
    r' WHERE \((?:"accounts_membership"\."\w+" = %s|"auth_user"\."is_active")'
    r'(?: AND (?:"accounts_membership"\."\w+" = %s|"auth_user"\."is_active"))*\)'
    r'(?: ORDER BY "accounts_membership"\."id" ASC)?(?: LIMIT \d+)?'
    r' FOR UPDATE OF "accounts_membership"'
)
PERSON_ROWS = re.compile(
    r'"auth_user"\."id" = %s|"auth_user"\."id" IN \(%s(?:, %s)*\)'
    r'|\((?:"auth_user"\."\w+" AND )*"auth_user"\."id" = %s(?: AND "auth_user"\."\w+")*\)'
)


def acquired_tables(sql: str) -> frozenset[str]:
    text = sql.casefold()
    if ACQUIRING_WORD.search(text) is None or MEMBERSHIP_ONLY_LOCK.fullmatch(sql):
        return frozenset()
    if ESCAPED_NAME in text:
        return GUARDED
    return frozenset(GUARDED_TABLE.findall(text))


def proven_persons(sql: str, params: Any, rows: int) -> frozenset[object] | None:
    if "%" in sql.replace("%s", ""):
        return None
    for statement in PERSON_ROW_STATEMENTS:
        if (match := statement.fullmatch(sql)) and PERSON_ROWS.fullmatch(match["rows"]):
            start = sql[: match.start("rows")].count("%s")
            ids = frozenset(params[start : start + match["rows"].count("%s")])
            return ids if rows == len(ids) else None
    return None


@dataclass
class LockOrder:
    row_locks: list[list[str]] = field(default_factory=list)
    locked: set[str] = field(default_factory=set)
    code_locks: list[str] = field(default_factory=list)
    late: list[str] = field(default_factory=list)
    calibration: list[list[str]] = field(default_factory=list)


@dataclass
class _Transaction:
    row_locks: list[str] = field(default_factory=list)
    workspace: bool = False
    open_person_cursor: bool = False
    held_persons: frozenset[object] = frozenset()
    savepoints: list[tuple[str, frozenset[object], bool]] = field(default_factory=list)
    calibration: list[str] = field(default_factory=list)

    def follow_savepoint(self, sql: str) -> None:
        if SAVEPOINT_WORD.search(sql.casefold()) is None:
            return
        if (control := SAVEPOINT_CONTROL.fullmatch(sql)) is None:
            self.forget_held_persons()
            return
        verb = control["verb"].split()[0].lower()
        name = control["quoted"] or control["plain"].lower()
        names = [saved for saved, _held, _workspace in self.savepoints]
        if verb == "savepoint":
            self.savepoints.append((name, self.held_persons, self.workspace))
        elif name not in names:
            self.forget_held_persons()
        else:
            latest = len(names) - 1 - names[::-1].index(name)
            if verb == "rollback":
                # PostgreSQL releases every row lock taken after the savepoint rolled back to.
                _, self.held_persons, self.workspace = self.savepoints[latest]
                latest += 1
            del self.savepoints[latest:]

    def forget_held_persons(self) -> None:
        self.held_persons, self.savepoints = frozenset(), []


# The detector reads the SQL Django sends; cascades, checks and views in the database are unseen.
@contextmanager
def lock_order() -> Iterator[LockOrder]:
    order = LockOrder()
    state = _Transaction()

    def inspect(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        nonlocal state
        if connection.connection.info.transaction_status is TransactionStatus.IDLE:
            state = _Transaction()
        result = execute(sql, params, many, context)
        if "pg_advisory_xact_lock" in sql:
            order.code_locks.append(sql)
        several = LATER_STATEMENT.search(sql) is not None
        rows = -1 if several else context["cursor"].rowcount
        acquired = acquired_tables(sql)
        proven = None if many else proven_persons(sql, params, rows)
        if proven is not None:
            order.locked.add(PERSON)
        if rows > 0:
            if match := re.search(r'\bFROM "(\w+)".*\bFOR (?:NO KEY )?UPDATE\b', sql):
                if not state.row_locks:
                    order.row_locks.append(state.row_locks)
                state.row_locks.append(match[1])
            order.locked |= acquired & WORKSPACE
            if (match := CALIBRATION_ROW_LOCK.search(sql)) and match[1] not in state.calibration:
                if not state.calibration:
                    order.calibration.append(state.calibration)
                state.calibration.append(match[1])
        already_held = proven is not None and proven <= state.held_persons
        workspace = bool(acquired & WORKSPACE)
        late_person = PERSON in acquired and (state.workspace or workspace) and not already_held
        late_workspace = workspace and state.open_person_cursor
        if late_person or late_workspace:
            order.late.append(sql)
        if proven is not None:
            state.held_persons |= proven
        state.workspace = state.workspace or workspace
        state.open_person_cursor = state.open_person_cursor or (rows < 0 and PERSON in acquired)
        state.follow_savepoint(sql)
        return result

    with connection.execute_wrapper(inspect):
        yield order
