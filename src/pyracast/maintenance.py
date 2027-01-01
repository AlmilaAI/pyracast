import json
import os
from http.cookies import SimpleCookie
from typing import TYPE_CHECKING

from whitenoise import WhiteNoise  # type: ignore[import-untyped]

from pyracast.languages import LANGUAGE_COOKIE, Language, negotiated_language

if TYPE_CHECKING:
    from _typeshed.wsgi import StartResponse, WSGIEnvironment

PORT = 8080
RETRY_AFTER_SECONDS = 60
CODE = "maintenance"
TOO_LARGE_CODE = "request_too_large"
# The API catalog carries the same texts for ErrorCode.MAINTENANCE; a test keeps them equal.
MESSAGES: dict[Language, str] = {
    "en": "Pyracast is being updated. Try again in a minute; your data is safe.",
    "tr": "Pyracast güncelleniyor. Bir dakika sonra yeniden deneyin; verileriniz güvende.",
}
# The gateway's refusal of a body over its limit, catalogued as ErrorCode.REQUEST_TOO_LARGE.
TOO_LARGE_MESSAGES: dict[Language, str] = {
    "en": "Something went wrong. Try again.",
    "tr": "Bir sorun oluştu. Tekrar deneyin.",
}
PAGE = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="{RETRY_AFTER_SECONDS}">
<title>Pyracast maintenance</title>
<style>
body {{ margin: 0; font-family: system-ui, sans-serif; background: #f9f7f2; color: #1d2430; }}
main {{ max-width: 34rem; margin: 15vh auto; padding: 0 1rem; }}
section + section {{ margin-top: 2rem; padding-top: 2rem; border-top: 1px solid #d6dae1; }}
@media (prefers-color-scheme: dark) {{ body {{ background: #051e1f; color: #f4f2e8; }} }}
</style>
</head>
<body>
<main>
<section lang="en">
<h1>Pyracast is being updated</h1>
<p>The service is back in a few minutes. Your data is safe; this page reloads by itself.</p>
</section>
<section lang="tr">
<h1>Pyracast güncelleniyor</h1>
<p>Hizmet birkaç dakika içinde geri gelecek. Verileriniz güvende; bu sayfa kendini yeniler.</p>
</section>
</main>
</body>
</html>
""".encode()


def api_body(language: Language) -> bytes:
    return json.dumps(
        {"code": CODE, "message": MESSAGES[language], "retry_after": RETRY_AFTER_SECONDS}
    ).encode()


def too_large_body(language: Language) -> bytes:
    return json.dumps({"code": TOO_LARGE_CODE, "message": TOO_LARGE_MESSAGES[language]}).encode()


def cookie_language(header: str) -> str | None:
    # Django's parse_cookie: every ;-separated pair counts, the last of a name wins, values are
    # unquoted alike.
    language = None
    for chunk in header.split(";"):
        key, separator, value = chunk.partition("=")
        if separator and key.strip() == LANGUAGE_COOKIE:
            language, _coded = SimpleCookie().value_decode(value.strip())
    return language


def notice(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
    path = environ["PATH_INFO"]
    if path == "/health":
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"ok"]

    language = negotiated_language(
        cookie_language(environ.get("HTTP_COOKIE", "")),
        environ.get("HTTP_ACCEPT_LANGUAGE", ""),
        environ.get("HTTP_CF_IPCOUNTRY"),
    )
    status = "503 Service Unavailable"
    headers = [("Cache-Control", "no-store")]
    content_type = "application/json"
    if path == "/api/413" and environ["REQUEST_METHOD"] == "GET":
        status = "413 Content Too Large"
        body = too_large_body(language)
    else:
        headers.append(("Retry-After", str(RETRY_AFTER_SECONDS)))
        # A lost upstream answer also produces a notice, but Traefik fetches it with GET.
        # Only a write received here directly is known never to have reached the API.
        if environ["REQUEST_METHOD"] not in {"GET", "HEAD"}:
            headers.append(("X-Pyracast-Write", "refused"))
        if (
            path == "/page"
            or path.split("/", 2)[1] in {"app", "admin"}
            or "text/html" in environ.get("HTTP_ACCEPT", "")
        ):
            content_type = "text/html; charset=utf-8"
            body = PAGE
        else:
            body = api_body(language)
    start_response(
        status, [*headers, ("Content-Type", content_type), ("Content-Length", str(len(body)))]
    )
    return [body]


# The backend image holds collectstatic's files even when Django is stopped.
static_root = os.environ.get("PYRACAST_STATIC_ROOT", "")
application = WhiteNoise(
    notice,
    root=static_root if os.path.isdir(static_root) else None,
    prefix="static/",
    max_age=60,
    immutable_file_test=r"\.[0-9a-f]{12}\.",
)
