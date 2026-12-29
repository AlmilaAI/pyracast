import re
import traceback
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from uuid import UUID

MAX_CAUSE_DEPTH = 5
MAX_FRAMES = 8

_PACKAGE = Path(__file__).resolve().parent

SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "token",
    "cookie",
    "authorization",
    "api_key",
    "apikey",
    "private_key",
    "privatekey",
    "credential",
    "email",
)

_SAFE_SCALARS = (bool, int, float, date, datetime, UUID)
_SQLSTATE = re.compile(r"^[0-9A-Z]{5}$")
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_.$]{0,127}$")
_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_.<>-]+$")
_CAMEL_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])")

_URL_USERINFO = re.compile(r"(://)([^\s/?#]+)@")
_ONE_CLICK_TOKEN = re.compile(r"(/forecast-email/one-click/)[^/?#\s\"'<>]+", re.IGNORECASE)
_CREDENTIAL_ASSIGN = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|private[_-]?key|authorization)"
    r"\s*=\s*[^\s,;\"'<>#]+"
)
_AUTH_SCHEME = re.compile(r"\b(Bearer|Basic)\s+[^\s,;\"'<>]+", re.IGNORECASE)
_EMAIL_STOP = frozenset(" \t\r\n\v\f@\"'<>()[],;:=")
_QUERY_STOP = frozenset("#\"'<>")


@dataclass(frozen=True, slots=True)
class ErrorSummary:
    error_type: str
    origin: str
    cause_types: tuple[str, ...] = ()
    frames: tuple[str, ...] = ()
    sqlstate: str | None = None
    constraint_name: str | None = None


def safe_token(value: str, fallback: str) -> str:
    return value if _SAFE_TOKEN.fullmatch(value) else fallback


def _safe_attr(obj: object, name: str) -> object:
    try:
        return getattr(obj, name, None)
    except Exception:
        return None


def is_sensitive_key(key: str) -> bool:
    normalized = _CAMEL_BOUNDARY.sub(r"\1_\2", key).lower().replace("-", "_")
    return any(token in normalized for token in SENSITIVE_KEY_TOKENS)


def _redact_emails(text: str) -> str:
    if "@" not in text:
        return text
    parts: list[str] = []
    emitted = 0
    cursor = 0
    length = len(text)
    while (at := text.find("@", cursor)) != -1:
        left = at
        while left > emitted and text[left - 1] not in _EMAIL_STOP:
            left -= 1
        right = at + 1
        while right < length and text[right] not in _EMAIL_STOP:
            right += 1
        while right > at + 1 and text[right - 1] == ".":
            right -= 1
        local = text[left:at]
        domain = text[at + 1 : right]
        if local and "." in domain and not domain.startswith(".") and ".." not in domain:
            parts.append(text[emitted:left])
            parts.append("[redacted-email]")
            emitted = right
            cursor = right
            continue
        cursor = right if right > at + 1 else at + 1
    if emitted == 0:
        return text
    parts.append(text[emitted:])
    return "".join(parts)


def _query_end(text: str, start: int) -> int:
    index = start
    length = len(text)
    while index < length and not text[index].isspace() and text[index] not in _QUERY_STOP:
        index += 1
    return index


def _redact_url_queries(text: str) -> str:
    if "?" not in text or "/" not in text:
        return text
    parts: list[str] = []
    emitted = 0
    has_path = False
    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        if ch == "/":
            has_path = True
            index += 1
        elif ch == "?":
            if has_path:
                end = _query_end(text, index + 1)
                if end > index + 1:
                    parts.append(text[emitted:index])
                    parts.append("?[redacted]")
                    emitted = end
                index = end
                has_path = False
            else:
                index += 1
        elif ch == "#" or ch.isspace():
            has_path = False
            index += 1
        else:
            index += 1
    if emitted == 0:
        return text
    parts.append(text[emitted:])
    return "".join(parts)


def _redact_param_queries(text: str) -> str:
    if "?" not in text or "=" not in text:
        return text
    parts: list[str] = []
    emitted = 0
    cursor = 0
    while (start := text.find("?", cursor)) != -1:
        end = _query_end(text, start + 1)
        if text.find("=", start + 1, end) != -1:
            parts.append(text[emitted:start])
            parts.append("?[redacted]")
            emitted = end
        cursor = end
    if emitted == 0:
        return text
    parts.append(text[emitted:])
    return "".join(parts)


def sanitize_text(text: str) -> str:
    """Scrub URL credentials, signed stop tokens, queries, auth tokens, assignments and emails."""
    redacted = _URL_USERINFO.sub(r"\1[redacted]@", text)
    redacted = _ONE_CLICK_TOKEN.sub(r"\1[redacted]", redacted)
    redacted = _redact_url_queries(redacted)
    redacted = _redact_param_queries(redacted)
    redacted = _CREDENTIAL_ASSIGN.sub(r"\1=[redacted]", redacted)
    redacted = _AUTH_SCHEME.sub(r"\1 [redacted]", redacted)
    return _redact_emails(redacted)


def sanitize_field(key: str, value: object) -> object:
    if is_sensitive_key(key):
        return "[redacted]"
    if value is None or isinstance(value, _SAFE_SCALARS):
        return value
    if isinstance(value, str):
        return sanitize_text(value)
    return f"<{safe_token(type(value).__name__, 'object')}>"


def _chain(error: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and all(current is not seen for seen in chain):
        chain.append(current)
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return chain


def _frame_location(filename: str, module_name: object, lineno: int, func: str) -> tuple[str, bool]:
    safe_func = safe_token(func, "unknown")
    path = Path(filename).resolve()
    if path.is_relative_to(_PACKAGE):
        module = ".".join(path.relative_to(_PACKAGE.parent).with_suffix("").parts)
        return f"{safe_token(module, 'unknown')}:{lineno}:{safe_func}", True
    raw_module = (
        module_name if isinstance(module_name, str) and module_name else Path(filename).stem
    )
    return f"{safe_token(raw_module, 'unknown')}:{lineno}:{safe_func}", False


def _origin(chain: Sequence[BaseException]) -> str:
    for exception in reversed(chain):
        app_frames = [
            location
            for frame, lineno in traceback.walk_tb(exception.__traceback__)
            for location, is_app in (
                _frame_location(
                    frame.f_code.co_filename,
                    frame.f_globals.get("__name__"),
                    lineno,
                    frame.f_code.co_name,
                ),
            )
            if is_app
        ]
        if app_frames:
            return app_frames[-1]
    return "unknown"


def _frames(chain: Sequence[BaseException]) -> tuple[str, ...]:
    collected = [
        _frame_location(
            frame.f_code.co_filename,
            frame.f_globals.get("__name__"),
            lineno,
            frame.f_code.co_name,
        )
        for exception in reversed(chain)
        for frame, lineno in traceback.walk_tb(exception.__traceback__)
    ]
    if len(collected) <= MAX_FRAMES:
        return tuple(location for location, _is_app in collected)
    app_indices = [index for index, (_loc, is_app) in enumerate(collected) if is_app]
    if len(app_indices) >= MAX_FRAMES:
        selected = set(app_indices[-MAX_FRAMES:])
    else:
        other_indices = [index for index, (_loc, is_app) in enumerate(collected) if not is_app]
        selected = set(app_indices) | set(other_indices[-(MAX_FRAMES - len(app_indices)) :])
    return tuple(
        location for index, (location, _is_app) in enumerate(collected) if index in selected
    )


def _pg_diagnostics(chain: Sequence[BaseException]) -> tuple[str | None, str | None]:
    sqlstate: str | None = None
    constraint_name: str | None = None
    for exception in chain:
        diag = _safe_attr(exception, "diag")
        if sqlstate is None:
            for candidate in (_safe_attr(diag, "sqlstate"), _safe_attr(exception, "sqlstate")):
                if isinstance(candidate, str) and _SQLSTATE.fullmatch(candidate):
                    sqlstate = candidate
                    break
        if constraint_name is None:
            candidate = _safe_attr(diag, "constraint_name")
            if isinstance(candidate, str) and _IDENTIFIER.fullmatch(candidate):
                constraint_name = candidate
        if sqlstate is not None and constraint_name is not None:
            break
    return sqlstate, constraint_name


def failure_origin(error: BaseException) -> str:
    return _origin(_chain(error))


def summarize_error(error: BaseException, *, include_frames: bool = False) -> ErrorSummary:
    """Extract structural metadata from an exception without reading str(error) or locals."""
    chain = _chain(error)
    sqlstate, constraint_name = _pg_diagnostics(chain)
    return ErrorSummary(
        error_type=safe_token(type(error).__name__, "Exception"),
        origin=_origin(chain),
        cause_types=tuple(
            safe_token(type(cause).__name__, "Exception")
            for cause in chain[1 : MAX_CAUSE_DEPTH + 1]
        ),
        frames=_frames(chain) if include_frames else (),
        sqlstate=sqlstate,
        constraint_name=constraint_name,
    )


def format_error_summary(summary: ErrorSummary, *, include_frames: bool = False) -> str:
    parts = [f"error_type={summary.error_type}", f"origin={summary.origin}"]
    if summary.cause_types:
        parts.append(f"cause_types={','.join(summary.cause_types)}")
    if summary.sqlstate is not None:
        parts.append(f"sqlstate={summary.sqlstate}")
    if summary.constraint_name is not None:
        parts.append(f"constraint_name={summary.constraint_name}")
    if include_frames and summary.frames:
        parts.append(f"frames={','.join(summary.frames)}")
    return " ".join(parts)
