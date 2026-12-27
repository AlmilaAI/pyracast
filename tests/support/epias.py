import json
from collections.abc import Callable
from datetime import date, datetime, timedelta

import httpx

from pyracast.epias import TIMEZONE, EpiasPlant

PLANT = EpiasPlant(3154, "40W000005011621Y", "G4-BOR-1 GES", "G4-BOR-1")


USERNAME = "fixture@example.invalid"


PASSWORD = "fixture-password-47"  # noqa: S105


TICKET = "TGT-fixture-ticket"

Answer = Callable[[httpx.Request], httpx.Response]


def hours_of(day: date, *, minute: int = 0) -> list[datetime]:
    start = datetime.combine(day, datetime.min.time(), TIMEZONE)
    return [start + timedelta(hours=hour, minutes=minute) for hour in range(24)]


def meter_rows(
    day: date,
    *,
    settlement: bool = False,
    end_day: date | None = None,
    minute: int = 0,
    **changes: object,
) -> list[dict[str, object]]:
    stamps = [
        stamp
        for offset in range(((end_day or day) - day).days + 1)
        for stamp in hours_of(day + timedelta(days=offset), minute=minute)
    ]
    return [
        {
            "date": stamp.isoformat(),
            "hour": stamp.hour if settlement else f"{stamp.hour:02}:00",
            "total": 1.5,
            **changes,
        }
        for stamp in stamps
    ]


def pages(rows: list[dict[str, object]], *, total_key: str = "total") -> Answer:
    def answer(request: httpx.Request) -> httpx.Response:
        page = json.loads(request.content)["page"]
        number, size = page["number"], page["size"]
        return httpx.Response(
            200,
            json={
                "items": rows[(number - 1) * size : number * size],
                "page": {"number": number, "size": size, total_key: len(rows)},
            },
        )

    return answer
