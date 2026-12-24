import json
import os
import resource
import sys

from pyracast.weather_centres.reading.child import MOST_SECONDS
from pyracast.weather_centres.reading.order import answered

# A reading has taken at most 129 MB of memory; the libraries reserve more addresses than that.
_ADDRESS_SPACE_BYTES = 1024 * 1024 * 1024

os.nice(19)
for kind, limit in (
    (resource.RLIMIT_AS, _ADDRESS_SPACE_BYTES),
    (resource.RLIMIT_CPU, int(MOST_SECONDS)),
    (resource.RLIMIT_CORE, 0),
):
    resource.setrlimit(kind, (limit, limit))
json.dump(answered(json.load(sys.stdin)), sys.stdout)
