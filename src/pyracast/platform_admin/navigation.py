from urllib.parse import quote, unquote, urlsplit

from django.http import HttpRequest
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

CONSOLE = "/admin/"
APPLICATION = "/app/"
# The application's root sends a platform administrator back to the console; this page does not.
ACCOUNT = "/app/account/"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# The console path a provider sign-in started from, kept in the session that completed it until
# the console's first page follows it.
CONSOLE_RETURN = "pyracast_console_return"


def _plain(text: str) -> bool:
    return "\\" not in text and text.isprintable()


def _console_segments(path: str) -> bool:
    *inner, last = unquote(path).removeprefix("/").split("/")
    return all(inner) and not {".", ".."} & {*inner, last}


def console_path(request: HttpRequest, target: str | None) -> str | None:
    # A return address is only ever a console path on this origin: raw or percent-encoded
    # backslashes, unprintable characters, surrounding spaces, empty or dot segments could leave
    # it once a browser normalises the address.
    if not target or target != target.strip() or not (_plain(target) and _plain(unquote(target))):
        return None
    if not url_has_allowed_host_and_scheme(
        target, {request.get_host()}, require_https=request.is_secure()
    ):
        return None
    parts = urlsplit(target)
    if not parts.path.startswith(CONSOLE) or not _console_segments(parts.path):
        return None
    return parts.path + (f"?{parts.query}" if parts.query else "")


def console_destination(request: HttpRequest, target: str | None) -> str:
    return console_path(request, target) or reverse("admin:index")


def sign_in(target: str) -> str:
    return f"{APPLICATION}?next=" + quote(target, safe="/")
