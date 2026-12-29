import json
import logging
import logging.config
import math
import os
import re
import sys
import threading
import weakref
from collections.abc import Iterator, Mapping, MutableMapping
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, TextIO, cast, override
from uuid import UUID

import structlog

from pyracast.log_redact import is_sensitive_key, safe_token, sanitize_text, summarize_error

# Every record of the application and of Gunicorn starts with this; the security log filter in
# infra/terraform/monitoring.tf matches the start of its first line.
LINE_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
# Every physical line of a record but the first starts with it, so only a record's own start
# reaches column 0 whatever its message or traceback carries.
CONTINUATION = "    "
# The processes of a container share its stdout and stderr pipes, and a pipe keeps a write whole
# only up to PIPE_BUF, 4096 bytes on Linux. So every physical line is one write of at most that
# many bytes: UTF-8 text, its continuation and a line break of up to two bytes ("\r\n").
PIPE_BUF = 4096
PIECE_BYTES = PIPE_BUF - len("\r\n") - len(CONTINUATION)
LINE_BREAK = re.compile(r"\r\n|\r|\n")
# Handlers writing to one stream share one lock, so the lines of two threads never wait in its
# buffer together. It is each handler's own lock, which logging renews in a forked child.
STREAM_LOCKS: weakref.WeakKeyDictionary[TextIO, threading.RLock] = weakref.WeakKeyDictionary()
PLAIN = logging.Formatter(LINE_FORMAT)

MAX_FOREIGN_MESSAGE_CHARS = 512
MAX_CONTAINER_DEPTH = 4
MAX_LOGGER_NAME_CHARS = 128
MAX_LEVEL_CHARS = 16
MAX_TIME_CHARS = 32
_HEADER_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]+")
_TIME_UNSAFE = re.compile(r"[^0-9:, T-]+")
_TRIMMED_FRAME_EDGE = 2
_INTERNAL_KEYS = frozenset({"_record", "_from_structlog", "level"})
_MANDATORY_KEYS = frozenset(
    {
        "event",
        "message",
        "request_id",
        "job_id",
        "message_id",
        "actor",
        "tenant_id",
        "plant_id",
        "error_type",
        "origin",
        "truncated",
    }
)
_PROTECTED_STRINGS = frozenset(
    {
        "event",
        "request_id",
        "job_id",
        "message_id",
        "actor",
        "tenant_id",
        "plant_id",
        "error_type",
        "origin",
    }
)


def physical_lines(text: str) -> Iterator[str]:
    for line in LINE_BREAK.split(text):
        encoded = line.encode(errors="surrogatepass")
        while len(encoded) > PIECE_BYTES:
            end = PIECE_BYTES
            while encoded[end] & 0xC0 == 0x80:  # a UTF-8 continuation byte
                end -= 1
            yield encoded[:end].decode(errors="surrogatepass")
            encoded = encoded[end:]
        yield encoded.decode(errors="surrogatepass")


def one_record(text: str) -> str:
    first, *rest = physical_lines(text)
    return "\n".join([first, *(CONTINUATION + line for line in rest)])


def _type_placeholder(obj: object) -> str:
    return f"<{safe_token(type(obj).__name__, 'object')}>"


def _dumps_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(
        payload,
        sort_keys=False,
        ensure_ascii=True,
        allow_nan=False,
        separators=(", ", ": "),
        default=_type_placeholder,
    )


def _safe_header(asctime: str, levelname: str, name: str) -> str:
    safe_time = _TIME_UNSAFE.sub("", asctime)[:MAX_TIME_CHARS].strip() or "0000-00-00 00:00:00,000"
    safe_level = _HEADER_UNSAFE.sub("_", levelname)[:MAX_LEVEL_CHARS] or "LOG"
    safe_name = _HEADER_UNSAFE.sub("_", name)[:MAX_LOGGER_NAME_CHARS] or "app"
    return f"{safe_time} {safe_level} {safe_name} "


def _sanitize_mapping_args(
    args: tuple[object, ...] | Mapping[str, object] | None,
) -> tuple[object, ...] | Mapping[str, object] | None:
    if isinstance(args, Mapping):
        return cast(Mapping[str, object], _sanitize_value(args))
    if isinstance(args, tuple) and any(isinstance(item, Mapping) for item in args):
        return tuple(_sanitize_value(item) if isinstance(item, Mapping) else item for item in args)
    return args


def _sanitize_value(value: object, *, depth: int = 0) -> object:
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, date | datetime):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, str):
        return sanitize_text(value)
    if depth >= MAX_CONTAINER_DEPTH:
        return _type_placeholder(value)
    if isinstance(value, list | tuple):
        return [_sanitize_value(item, depth=depth + 1) for item in value]
    if isinstance(value, Mapping):
        sanitized: dict[str, object] = {}
        for key, item in value.items():
            raw_key = str(key)
            clean_key = sanitize_text(raw_key)
            sanitized[clean_key] = (
                "[redacted]"
                if is_sensitive_key(raw_key)
                else _sanitize_value(item, depth=depth + 1)
            )
        return sanitized
    return _type_placeholder(value)


def _exception_from(exc_info: object) -> BaseException | None:
    if isinstance(exc_info, BaseException):
        return exc_info
    if (
        isinstance(exc_info, tuple)
        and len(exc_info) == 3
        and isinstance(exc_info[1], BaseException)
    ):
        return exc_info[1]
    if exc_info is True:
        current = sys.exc_info()[1]
        return current
    return None


def _extract_exception(
    _logger: Any, _method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    event_dict.pop("stack_info", None)
    exc_info = event_dict.pop("exc_info", None)
    error = _exception_from(exc_info)
    if error is None:
        return event_dict
    summary = summarize_error(error, include_frames=True)
    event_dict.setdefault("error_type", summary.error_type)
    event_dict.setdefault("origin", summary.origin)
    if summary.cause_types:
        event_dict.setdefault("cause_types", list(summary.cause_types))
    if summary.sqlstate is not None:
        event_dict.setdefault("sqlstate", summary.sqlstate)
    if summary.constraint_name is not None:
        event_dict.setdefault("constraint_name", summary.constraint_name)
    if summary.frames:
        event_dict.setdefault("frames", list(summary.frames))
    return event_dict


def _sanitize_event(
    _logger: Any, _method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    cleaned: dict[str, Any] = {}
    for key, value in event_dict.items():
        if key in _INTERNAL_KEYS:
            cleaned[key] = value
        elif is_sensitive_key(key):
            cleaned[sanitize_text(key)] = "[redacted]"
        elif value is None:
            continue
        else:
            cleaned[sanitize_text(key)] = _sanitize_value(value)
    return cleaned


def _is_app_record(record: logging.LogRecord, event_dict: Mapping[str, Any]) -> bool:
    return bool(event_dict.get("_from_structlog")) or (
        record.name == "pyracast" or record.name.startswith("pyracast.")
    )


def _cap_text(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[: limit - 3] + "...", True


def _ordered_body(
    record: logging.LogRecord, event_dict: Mapping[str, Any]
) -> tuple[dict[str, Any], str]:
    app = _is_app_record(record, event_dict)
    primary_key = "event" if app else "message"
    raw_primary = event_dict.get("event", "")
    primary_text = raw_primary if isinstance(raw_primary, str) else str(raw_primary)
    was_truncated = False
    if not app:
        primary_text, was_truncated = _cap_text(primary_text, MAX_FOREIGN_MESSAGE_CHARS)
    body: dict[str, Any] = {primary_key: primary_text}
    for key, value in event_dict.items():
        if key in _INTERNAL_KEYS or key in {"event", primary_key}:
            continue
        body[key] = value
    if was_truncated:
        body["truncated"] = True
    return body, primary_key


def _trim_frames(body: dict[str, Any], budget: int) -> str | None:
    frames = body.get("frames")
    if isinstance(frames, list) and len(frames) > _TRIMMED_FRAME_EDGE * 2:
        body["frames"] = [*frames[:_TRIMMED_FRAME_EDGE], *frames[-_TRIMMED_FRAME_EDGE:]]
        body["truncated"] = True
        rendered = _dumps_json(body)
        if len(rendered) <= budget:
            return rendered
    return None


def _drop_frames(body: dict[str, Any], budget: int) -> str | None:
    if "frames" in body:
        body.pop("frames")
        omitted = list(body.get("omitted_fields", []))
        omitted.append("frames")
        body["omitted_fields"] = omitted
        body["truncated"] = True
        rendered = _dumps_json(body)
        if len(rendered) <= budget:
            return rendered
    return None


def _truncate_strings(body: dict[str, Any], budget: int) -> str | None:
    while True:
        candidates = [
            (len(value), key)
            for key, value in body.items()
            if isinstance(value, str) and key not in _PROTECTED_STRINGS and len(value) > 16
        ]
        if not candidates:
            return None
        length, key = max(candidates)
        excess = len(_dumps_json(body)) - budget
        keep = max(16, length - excess - 3)
        body[key] = body[key][: keep - 3] + "..."
        body["truncated"] = True
        rendered = _dumps_json(body)
        if len(rendered) <= budget:
            return rendered


def _drop_optional_fields(body: dict[str, Any], budget: int) -> str | None:
    while True:
        optional = [key for key in body if key not in _MANDATORY_KEYS]
        if not optional:
            return None
        key = max(optional, key=lambda name: len(_dumps_json({name: body[name]})))
        body.pop(key)
        body["truncated"] = True
        rendered = _dumps_json(body)
        if len(rendered) <= budget:
            return rendered


def _minimal_json(primary_key: str, text: str, budget: int) -> str:
    candidate: dict[str, Any] = {primary_key: "", "truncated": True}
    empty = _dumps_json(candidate)
    if len(empty) > budget:
        return empty
    lo, hi = 0, len(text)
    best = empty
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate[primary_key] = text[:mid]
        encoded = _dumps_json(candidate)
        if len(encoded) <= budget:
            best = encoded
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def fit_json_budget(body: dict[str, Any], primary_key: str, budget: int) -> str:
    """Serialize `body` as one ASCII JSON object of at most `budget` bytes via tiers A..E."""
    rendered = _dumps_json(body)
    if len(rendered) <= budget:
        return rendered
    original_primary = str(body.get(primary_key, ""))
    for step in (_trim_frames, _drop_frames, _truncate_strings, _drop_optional_fields):
        fitted = step(body, budget)
        if fitted is not None:
            return fitted
    return _minimal_json(primary_key, original_primary, budget)


_CLI_EXIT_EXCEPTIONS = frozenset(
    {
        ("django.core.management.base", "CommandError"),
        ("django.core.exceptions", "ImproperlyConfigured"),
    }
)


class LineFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return one_record(super().format(record))


class StructuredLineFormatter(structlog.stdlib.ProcessorFormatter):
    """Formats app and foreign records as Header + bounded single-line JSON (<= PIECE_BYTES)."""

    def __init__(
        self,
        fmt: str | None = None,
        datefmt: str | None = None,
        style: Literal["%", "{", "$"] = "%",
        *,
        console: bool = False,
        **kwargs: Any,
    ) -> None:
        self._use_console = console
        renderer = self._render_console if console else self._render_bounded_json
        super().__init__(
            foreign_pre_chain=(structlog.contextvars.merge_contextvars,),
            processors=(_extract_exception, _sanitize_event, renderer),
            fmt=(LINE_FORMAT if fmt is None else fmt) if console else "%(message)s",
            datefmt=datefmt,
            style=style if console else "%",
            keep_exc_info=False,
            keep_stack_info=False,
            use_get_message=True,
            **kwargs,
        )
        self._console_renderer = structlog.dev.ConsoleRenderer(
            colors=False,
            sort_keys=False,
        )

    def _render_console(
        self, logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
    ) -> str:
        cleaned = {key: value for key, value in event_dict.items() if key not in _INTERNAL_KEYS}
        return self._console_renderer(logger, method_name, cleaned)

    def _render_bounded_json(
        self, _logger: Any, _method_name: str, event_dict: MutableMapping[str, Any]
    ) -> str:
        record: logging.LogRecord = event_dict["_record"]
        asctime = self.formatTime(record, self.datefmt)
        header = _safe_header(asctime, record.levelname, record.name)
        budget = PIECE_BYTES - len(header.encode("ascii"))
        body, primary_key = _ordered_body(record, event_dict)
        return fit_json_budget(body, primary_key, budget)

    @override
    def format(self, record: logging.LogRecord) -> str:
        if self._use_console:
            return one_record(super().format(record))
        sanitized_record = logging.makeLogRecord(record.__dict__)
        sanitized_record.args = _sanitize_mapping_args(sanitized_record.args)
        header = _safe_header(
            self.formatTime(sanitized_record, self.datefmt),
            sanitized_record.levelname,
            sanitized_record.name,
        )
        return header + super().format(sanitized_record)


def _safe_origin(record: logging.LogRecord) -> str:
    stem = safe_token(Path(record.pathname).stem, "unknown")
    return f"{stem}:{record.lineno}"


def unformattable(record: logging.LogRecord, error: Exception, *, structured: bool = False) -> str:
    """One line in the shape of every record, without the text that could not be formatted."""
    if structured:
        asctime = PLAIN.formatTime(record)
        header = _safe_header(asctime, record.levelname, record.name)
        body = _dumps_json(
            {
                "event": "unformattable_record",
                "error_type": safe_token(type(error).__name__, "Exception"),
                "origin": _safe_origin(record),
            }
        )
        return header + body
    stand_in = logging.makeLogRecord(
        {
            "name": record.name,
            "levelno": record.levelno,
            "levelname": record.levelname,
            "created": record.created,
            "msecs": record.msecs,
            "msg": "unformattable_record error_type=%s origin=%s:%s",
            "args": (type(error).__name__, record.pathname, record.lineno),
        }
    )
    return next(physical_lines(PLAIN.format(stand_in)))


def formatted(handler: logging.Handler, record: logging.LogRecord) -> str:
    try:
        return handler.format(record)
    except RecursionError:
        raise
    except Exception as error:
        structured = isinstance(handler.formatter, StructuredLineFormatter)
        return unformattable(record, error, structured=structured)


def _safe_handle_error(handler: logging.StreamHandler[Any], record: logging.LogRecord) -> None:
    if not logging.raiseExceptions:
        return
    stream = sys.stderr
    if stream is None or stream is handler.stream:
        return
    error = sys.exception()
    error_type = safe_token(type(error).__name__, "Exception") if error is not None else "unknown"
    try:
        asctime = PLAIN.formatTime(record)
        header = _safe_header(asctime, record.levelname, "pyracast.logging")
        body = _dumps_json({"event": "logging_handler_error", "error_type": error_type})
        stream.write(header + body + "\n")
        stream.flush()
    except RecursionError:
        raise
    except Exception:
        return


def write_lines(handler: logging.StreamHandler[Any], record: logging.LogRecord) -> None:
    """Each line in a write call of its own, after any text already waiting on the stream."""
    try:
        text = formatted(handler, record)
        stream = handler.stream
        stream.flush()
        for line in text.split("\n"):
            stream.write(line + handler.terminator)
            stream.flush()
    except RecursionError:
        raise
    except Exception:
        handler.handleError(record)


class LineHandler(logging.StreamHandler[TextIO]):
    def __init__(self, stream: TextIO | None = None, *, raise_errors: bool = False) -> None:
        super().__init__(stream)
        self.raise_errors = raise_errors
        self.lock = STREAM_LOCKS.setdefault(self.stream, threading.RLock())

    @override
    def setStream(self, stream: TextIO) -> TextIO | None:
        previous = super().setStream(stream)
        self.lock = STREAM_LOCKS.setdefault(self.stream, threading.RLock())
        return previous

    @override
    def handleError(self, record: logging.LogRecord) -> None:
        if self.raise_errors and (error := sys.exception()) is not None:
            raise error
        _safe_handle_error(self, record)

    def emit(self, record: logging.LogRecord) -> None:
        write_lines(self, record)


class LineFileHandler(logging.FileHandler):
    def __init__(
        self,
        filename: str | os.PathLike[str],
        mode: str = "a",
        encoding: str | None = None,
        delay: bool = False,
        errors: str | None = None,
        *,
        raise_errors: bool = False,
    ) -> None:
        super().__init__(filename, mode=mode, encoding=encoding, delay=delay, errors=errors)
        self.raise_errors = raise_errors

    @override
    def handleError(self, record: logging.LogRecord) -> None:
        if self.raise_errors and (error := sys.exception()) is not None:
            raise error
        _safe_handle_error(self, record)

    def emit(self, record: logging.LogRecord) -> None:
        if self.stream is None:
            self.stream = self._open()
        write_lines(self, record)


def _excepthook(exc_type: type[BaseException], exc_value: BaseException, exc_tb: Any) -> None:
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_tb)
        return
    if (exc_type.__module__, exc_type.__name__) in _CLI_EXIT_EXCEPTIONS and sys.stderr is not None:
        raw = " ".join(sanitize_text(str(exc_value)).splitlines())
        text, _ = _cap_text(raw, MAX_FOREIGN_MESSAGE_CHARS)
        sys.stderr.write(f"{exc_type.__name__}: {text}\n")
        sys.stderr.flush()
        return
    logging.getLogger("pyracast.uncaught").critical(
        "uncaught_exception",
        exc_info=(exc_type, exc_value, exc_tb),
    )


def _threading_excepthook(args: threading.ExceptHookArgs) -> None:
    if args.exc_type is SystemExit:
        return
    thread_name = safe_token(args.thread.name, "thread") if args.thread is not None else "unknown"
    exc_info = (
        (args.exc_type, args.exc_value, args.exc_traceback) if args.exc_value is not None else None
    )
    logging.getLogger("pyracast.uncaught").error(
        "uncaught_thread_exception thread=%s",
        thread_name,
        exc_info=exc_info,
    )


def _merge_contextvars_except_security(
    logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    if getattr(logger, "name", None) == "pyracast.security":
        return event_dict
    return structlog.contextvars.merge_contextvars(logger, method_name, event_dict)


def configure_structlog() -> None:
    structlog.configure(
        processors=[
            _merge_contextvars_except_security,
            _extract_exception,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )


def configure(settings: dict[str, Any]) -> None:
    """Django's LOGGING_CONFIG: structlog under stdlib, warnings captured, safe excepthooks."""
    configure_structlog()
    logging.config.dictConfig(settings)
    logging.captureWarnings(True)
    sys.excepthook = _excepthook
    threading.excepthook = _threading_excepthook


def gunicorn_logging() -> dict[str, Any]:
    """Gunicorn's logconfig_dict: its error and access records in the application's lines."""

    def handler(stream: str) -> dict[str, str]:
        return {"class": f"{__name__}.LineHandler", "formatter": "line", "stream": stream}

    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {"line": {"class": f"{__name__}.StructuredLineFormatter"}},
        "handlers": {"stdout": handler("ext://sys.stdout"), "stderr": handler("ext://sys.stderr")},
        "root": {"level": "WARNING", "handlers": ["stderr"]},
        "loggers": {
            "gunicorn.error": {"level": "INFO", "handlers": ["stderr"], "propagate": False},
            "gunicorn.access": {"level": "INFO", "handlers": ["stdout"], "propagate": False},
        },
    }
