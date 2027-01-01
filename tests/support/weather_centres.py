import gzip
import json
import sys
from base64 import b64decode
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from itertools import chain
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from pyracast.method_forecasts.weather_requests import centre_run_meter
from pyracast.plants.models import Plant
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
from tests.support.domain import make_system
from tests.support.method_issues import open_point_feed
from tests.support.plant_operations import add_plant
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
_OTHER_ROADS: dict[str, tuple[str, ...]] = {
    roads.ADDRESSES[Source.ENSEMBLE, Road.GOOGLE]: (
        roads.ADDRESSES[Source.ENSEMBLE, Road.AWS],
        roads.ADDRESSES[Source.ENSEMBLE, Road.AZURE],
    ),
    f"{roads.ADDRESSES[Source.MET_OFFICE, Road.AWS]}/global-deterministic-10km": (
        f"{roads.ADDRESSES[Source.MET_OFFICE, Road.AZURE]}/global/near-surface",
    ),
}
_AZURE_HOSTS = {
    httpx.URL(roads.ADDRESSES[source, road]).host: (source, road)
    for source, road in roads.TOKEN_ADDRESSES
}
_TOKEN_HOSTS = {
    url.removeprefix("https://"): httpx.URL(roads.ADDRESSES[place]).host
    for place, url in roads.TOKEN_ADDRESSES.items()
}


def live_plant(latitude: float, longitude: float) -> Plant:
    label = f"centre-{Plant.objects.count()}"
    system = make_system(approved=True, label=label)
    system.region.latitude = latitude
    system.region.longitude = longitude
    system.region.save(update_fields=("latitude", "longitude"))
    with pytest.MonkeyPatch.context() as clock:
        return add_plant(clock, system, "", label, "tracking")


def live_point_feed(latitude: float, longitude: float, zone: str, at: datetime) -> None:
    live_plant(latitude, longitude)
    open_point_feed(latitude, longitude, zone, at)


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
    """The sources' stores with the same files on every road, each with its own refusals."""

    def __init__(self) -> None:
        self.objects: dict[str, StoredObject] = {}
        self.requests: list[httpx.Request] = []
        self.busy = 0
        self.down: set[str] = set()
        self.status_by_host: dict[str, int] = {}
        self.most_requests = 10_000
        self.token_lifetime = timedelta(hours=1)
        self.token_answer: Callable[[str], httpx.Response] | None = None
        self.refused_tokens: set[str] = set()
        self.clock: Callable[[], datetime] = lambda: datetime.now(UTC)
        self._issued_tokens: dict[str, dict[str, datetime]] = {host: {} for host in _AZURE_HOSTS}
        self._token_serial = 0
        for url, held in chain(
            json.loads(gzip.decompress(FIXTURE.read_bytes())).items(), ICON["objects"].items()
        ):
            pieces = tuple((at, b64decode(piece)) for at, piece in held["pieces"])
            if same := self.objects.get(_key(url)):
                pieces += same.pieces
            stored = StoredObject(held["size"], pieces, held["etag"], held["changed"])
            for first, others in _OTHER_ROADS.items():
                if url.startswith(first):
                    for other in others:
                        self.objects[_key(url.replace(first, other))] = stored
            self.objects[_key(url)] = stored

    def _issue_token(self, host: str) -> httpx.Response:
        self._token_serial += 1
        now = self.clock().astimezone(UTC)
        expiry = (now + self.token_lifetime).replace(microsecond=0)
        expiry_text = expiry.strftime("%Y-%m-%dT%H:%M:%SZ")
        sig = f"sig-{host.split('.')[0]}-{self._token_serial}+secret="
        token = f"sv=2021-06-08&se={quote(expiry_text, safe='')}&sig={quote(sig, safe='')}"
        self._issued_tokens[host][token] = expiry
        return httpx.Response(200, json={"token": token, "msft:expiry": expiry_text})

    def revoke_tokens(self, host: str | None = None) -> None:
        targets = (host,) if host is not None else tuple(self._issued_tokens)
        for target in targets:
            self.refused_tokens.update(self._issued_tokens[target])

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = request.url.path.removeprefix("/")
        host = key.partition("/")[0]
        if host in self.down or len(self.requests) > self.most_requests:
            return refusal(403, "AccessDenied")
        if status := self.status_by_host.get(host):
            if status == 302:
                return httpx.Response(302, headers={"Location": "https://evil.example/redirected"})
            return refusal(status, "ServiceUnavailable" if status == 503 else "Error")
        if token_host := _TOKEN_HOSTS.get(key):
            if self.token_answer is not None:
                return self.token_answer(token_host)
            return self._issue_token(token_host)
        if self.busy:
            self.busy -= 1
            return refusal(503, "SlowDown")
        if host in _AZURE_HOSTS:
            query = request.url.query.decode()
            if not query:
                return refusal(409, "PublicAccessNotPermitted")
            expiry = self._issued_tokens[host].get(query)
            if expiry is None or query in self.refused_tokens or self.clock() >= expiry:
                return refusal(403, "AuthenticationFailed")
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

    def reach_the_day_of_the_start(self) -> None:
        """Met Office's run as if it had written the same light a day earlier too."""
        stamp, earlier = (
            int((MET_OFFICE_RUN.starts_at + timedelta(hours=lead)).timestamp()).to_bytes(
                8, "little"
            )
            for lead in (29, 5)
        )
        for key in [key for key in self.objects if "/20261219T0500Z-PT0029H00M-" in key]:
            held = self.objects[key]
            body = held.read(0, held.size).replace(stamp, earlier)
            name = key.replace("20261219T0500Z-PT0029H00M", "20261218T0500Z-PT0005H00M")
            self.objects[name] = replace(whole(body), changed=held.changed)

    def publish(self, at: datetime) -> None:
        self.change("", changed=format_datetime(at.astimezone(UTC), usegmt=True))

    def lose(self, ending: str) -> None:
        for key in self.named(ending):
            del self.objects[key]


def _key(url: str) -> str:
    return url.removeprefix("https://")


def _addresses(
    address: str, mapping: dict[tuple[Source, Road], str]
) -> dict[tuple[Source, Road], str]:
    return {place: f"{address}/{_key(url)}" for place, url in mapping.items()}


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
        addresses = _addresses(address, roads.ADDRESSES)
        tokens = _addresses(address, roads.TOKEN_ADDRESSES)
        plain_addresses = {
            (int(source), str(road)): url for (source, road), url in addresses.items()
        }
        plain_tokens = {(int(source), str(road)): url for (source, road), url in tokens.items()}
        hold_few_hours(patch)
        patch.setattr(cloud_layers, "STREAMS", 1)
        patch.setattr(roads, "ADDRESSES", addresses)
        patch.setattr(roads, "TOKEN_ADDRESSES", tokens)
        patch.setattr(
            child,
            "PROGRAM",
            (
                sys.executable,
                "-I",
                "-c",
                f"import runpy; from {package} import ensemble, icon, met_office, roads; "
                f"{HELD_HOURS}; "
                f"roads.ADDRESSES = {plain_addresses!r}; "
                f"roads.TOKEN_ADDRESSES = {plain_tokens!r}; "
                f"runpy.run_module({package!r}, run_name='__main__')",
            ),
        )
        yield
