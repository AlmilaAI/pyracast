from pyracast.log_context import clear_context
from pyracast.log_lines import gunicorn_logging

bind = "0.0.0.0:8000"
workers = 1
worker_class = "gthread"
threads = 2
timeout = 90
graceful_timeout = 90
# Seconds; above Traefik's 90 s reuse of idle backend connections, so the gateway closes them first.
keepalive = 120
control_socket_disable = True
worker_tmp_dir = "/tmp"  # noqa: S108 -- Private container tmpfs, no shared host directory.
accesslog = "-"
errorlog = "-"
logconfig_dict = gunicorn_logging()
# Query strings and referrers can contain authentication tokens; status and duration precede path.
access_log_format = "%(s)s %(L)s %(m)s %(U)s"
# Django validates the immediate proxy and overwrites trusted headers itself.
forwarded_allow_ips = ""
secure_scheme_headers: dict[str, str] = {}


def post_request(worker: object, req: object, environ: object, resp: object) -> None:
    clear_context()
