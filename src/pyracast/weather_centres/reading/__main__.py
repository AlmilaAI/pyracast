import json
import sys

from pyracast.background.child import limit_child
from pyracast.weather_centres.reading.child import MOST_SECONDS
from pyracast.weather_centres.reading.order import answered

# A reading has taken at most 190 MB of memory; the libraries reserve more addresses than that.
_ADDRESS_SPACE_BYTES = 1024 * 1024 * 1024

limit_child(address_space_bytes=_ADDRESS_SPACE_BYTES, cpu_seconds=int(MOST_SECONDS), nice=True)
json.dump(answered(json.load(sys.stdin)), sys.stdout)
