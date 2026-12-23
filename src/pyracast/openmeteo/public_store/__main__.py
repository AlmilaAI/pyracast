import json
import resource
import sys
from datetime import datetime

from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import CHILD_SECONDS
from pyracast.openmeteo.public_store.named_run import read_named_run
from pyracast.openmeteo.public_store.objects import store_client
from pyracast.openmeteo.series import Model, Point

# A reading takes 0.3 GB of address space, of which 70 MB are in use.
_ADDRESS_SPACE_BYTES = 512 * 1024 * 1024

for kind, limit in (
    (resource.RLIMIT_AS, _ADDRESS_SPACE_BYTES),
    (resource.RLIMIT_CPU, CHILD_SECONDS),
    (resource.RLIMIT_CORE, 0),
):
    resource.setrlimit(kind, (limit, limit))
order = json.load(sys.stdin)
try:
    with store_client(order["address"]) as client:
        answer = read_named_run(
            client,
            Model(order["model"]),
            Point(order["latitude"], order["longitude"]),
            datetime.fromisoformat(order["run"]),
            order["hours"],
        )
except OpenMeteoError as error:
    answer = {"failure": error.code}
json.dump(answer, sys.stdout)
