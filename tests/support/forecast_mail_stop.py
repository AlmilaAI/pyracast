from urllib.parse import parse_qs, urlsplit

from django.core.mail import EmailMultiAlternatives
from django.test import Client

STOP = "/api/forecast-email/stop/"


def stop_token(message: EmailMultiAlternatives) -> str:
    url = next(line.split()[-1] for line in message.body.splitlines() if "#token=" in line)
    return parse_qs(urlsplit(url).fragment)["token"][0]


def confirmed_post(client: Client, url: str, data: dict[str, str]) -> int:
    csrf = client.get("/api/session/").json()["csrf_token"]
    return client.post(
        url, data, content_type="application/json", HTTP_X_CSRFTOKEN=csrf
    ).status_code
