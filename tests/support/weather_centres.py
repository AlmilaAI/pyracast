import gzip
import json
import sys
from base64 import b64decode
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from itertools import chain
from pathlib import Path

import httpx
import pytest

from pyracast.method_forecasts.weather_requests import centre_run_meter
from pyracast.weather_centres import collection
from pyracast.weather_centres.reading import (
    child,
    cloud_layers,
    ensemble,
    icon,
    met_office,
    roads,
)
from pyracast.weather_centres.runs import Road, Run, Source
from tests.support.public_store import StoredObject, part_of, refusal, served, whole

# Parts of the real files. In the ensemble's messages the light outside the box is set to zero,
# which leaves 4 KB of 500; each source is held for the few hours and members set below.
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "weather_centres" / "recorded.json.gz"
ENSEMBLE_RUN = Run(Source.ENSEMBLE, datetime(2026, 12, 17, 18, tzinfo=UTC))
MET_OFFICE_RUN = Run(Source.MET_OFFICE, datetime(2026, 12, 18, tzinfo=UTC))
EARLIER_CLOCK_RUN = Run(Source.MET_OFFICE, datetime(2026, 1, 20, 18, tzinfo=UTC))
CLOUD_RUN = Run(Source.CLOUD_LAYERS, datetime(2026, 12, 19, 12, tzinfo=UTC))
CLOUD_POINTS = [(38.81, 29.94), (37.19, 36.68)]
# Every hour's file of the first hours of two runs, with the values away from the two points set to
# the field's lowest, and what the hosted service's store answers for the finished runs.
ICON = json.loads(gzip.decompress(FIXTURE.with_name("icon.json.gz").read_bytes()))
ICON_POINTS = [(float(latitude), float(longitude)) for latitude, longitude in ICON["points"]]
ICON_FILES = "opendata.dwd.de"
HELD_HOURS = (
    "met_office.HOURS = (5,); ensemble.MEMBERS = (1, 2); ensemble.ENDS = range(6, 13, 3); "
    f"icon.STAMPS = {ICON['runs'][0]['stamps']}"
)
_SECOND_ROADS = {
    roads.ADDRESSES[Source.ENSEMBLE, Road.GOOGLE]: roads.ADDRESSES[Source.ENSEMBLE, Road.AWS],
    f"{roads.ADDRESSES[Source.MET_OFFICE, Road.AWS]}/global-deterministic-10km": (
        f"{roads.ADDRESSES[Source.MET_OFFICE, Road.AZURE]}/global/near-surface"
    ),
}
_TOKEN = "sv=2026&sig=anybody"  # noqa: S105
_AZURE = httpx.URL(roads.ADDRESSES[Source.MET_OFFICE, Road.AZURE]).host
_TOKEN_ADDRESS = roads.TOKEN_ADDRESS.removeprefix("https://")


def deliver(run: Run) -> None:
    """As the job does (`orchestration/kinds.py`)."""
    collection.deliver_centre_run(run.job, paid_meter=centre_run_meter, batch=False)


def paid_cloud_answer(run: Run, points: Sequence[tuple[float, float]]) -> httpx.Response:
    stamps = [
        (run.starts_at + timedelta(hours=hour)).strftime("%Y-%m-%dT%H:%M") for hour in range(72)
    ]
    variables = ("cloud_cover_low", "cloud_cover_mid", "cloud_cover_high")
    answers = [
        {
            "latitude": latitude,
            "longitude": longitude,
            "utc_offset_seconds": 0,
            "hourly_units": {"time": "iso8601", **dict.fromkeys(variables, "%")},
            "hourly": {
                "time": stamps,
                **{name: [hour % 100 for hour in range(72)] for name in variables},
            },
        }
        for latitude, longitude in points
    ]
    return httpx.Response(200, json=answers if len(answers) > 1 else answers[0])


class CentreStores:
    """The sources' stores with the same files on both roads, each with its own refusals."""

    def __init__(self) -> None:
        self.objects: dict[str, StoredObject] = {}
        self.requests: list[httpx.Request] = []
        self.busy = 0
        self.down: set[str] = set()
        self.most_requests = 10_000
        for url, held in chain(
            json.loads(gzip.decompress(FIXTURE.read_bytes())).items(), ICON["objects"].items()
        ):
            pieces = tuple((at, b64decode(piece)) for at, piece in held["pieces"])
            if same := self.objects.get(_key(url)):
                pieces += same.pieces
            stored = StoredObject(held["size"], pieces, held["etag"], held["changed"])
            for first, second in _SECOND_ROADS.items():
                if url.startswith(first):
                    self.objects[_key(url.replace(first, second))] = stored
            self.objects[_key(url)] = stored

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = request.url.path.removeprefix("/")
        host = key.partition("/")[0]
        if host in self.down or len(self.requests) > self.most_requests:
            return refusal(403, "AccessDenied")
        if key == _TOKEN_ADDRESS:
            return httpx.Response(200, json={"token": _TOKEN})
        if self.busy:
            self.busy -= 1
            return refusal(503, "SlowDown")
        if host == _AZURE:
            if request.url.query.decode() != _TOKEN:
                return refusal(409, "PublicAccessNotPermitted")
            if request.headers["Range"].startswith("bytes=-"):
                return refusal(400, "UnsupportedHeader")
        if host == "storage.googleapis.com":
            # It serves the newest object whatever version is asked for.
            request.headers.pop("If-Match", None)
        return part_of(self.objects.get(key), request)

    def named(self, ending: str) -> list[str]:
        return [key for key in self.objects if key.endswith(ending)]

    def change(self, ending: str, **fields: object) -> None:
        for key in self.named(ending):
            self.objects[key] = replace(self.objects[key], **fields)  # type: ignore[arg-type]

    def rewrite(self, ending: str, old: bytes, new: bytes) -> None:
        for key in self.named(ending):
            held = self.objects[key]
            body = held.read(0, held.size).replace(old, new)
            self.objects[key] = replace(whole(body), changed=held.changed)

    def publish(self, at: datetime) -> None:
        self.change("", changed=format_datetime(at.astimezone(UTC), usegmt=True))

    def lose(self, ending: str) -> None:
        for key in self.named(ending):
            del self.objects[key]


def _key(url: str) -> str:
    return url.removeprefix("https://")


def _addresses(address: str) -> dict[tuple[Source, Road], str]:
    return {place: f"{address}/{_key(url)}" for place, url in roads.ADDRESSES.items()}


def hold_few_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(met_office, "HOURS", (5,))
    monkeypatch.setattr(ensemble, "MEMBERS", (1, 2))
    monkeypatch.setattr(ensemble, "ENDS", range(6, 13, 3))
    monkeypatch.setattr(icon, "STAMPS", ICON["runs"][0]["stamps"])


@contextmanager
def opened(stores: CentreStores, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The stores on a loopback address, for a reader in this process and for one of its own."""
    package = "pyracast.weather_centres.reading"
    with served(stores) as address, monkeypatch.context() as patch:
        addresses, token = _addresses(address), f"{address}/{_TOKEN_ADDRESS}"
        plain = {(int(source), str(road)): url for (source, road), url in addresses.items()}
        hold_few_hours(patch)
        patch.setattr(cloud_layers, "STREAMS", 1)
        patch.setattr(roads, "ADDRESSES", addresses)
        patch.setattr(roads, "TOKEN_ADDRESS", token)
        patch.setattr(
            child,
            "PROGRAM",
            (
                sys.executable,
                "-I",
                "-c",
                f"import runpy; from {package} import ensemble, icon, met_office, roads; "
                f"{HELD_HOURS}; "
                f"roads.ADDRESSES = {plain!r}; roads.TOKEN_ADDRESS = {token!r}; "
                f"runpy.run_module({package!r}, run_name='__main__')",
            ),
        )
        yield
