import hashlib
import resource
import time
from typing import Any

import numpy as np
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from pyracast.chronos.child import ChronosError, ask
from pyracast.chronos.network import HOURS_AHEAD
from pyracast.chronos.weights import Floats

_CHILDREN = 5
_PAST_HOURS = 84 * 24
_MOST_SECONDS = 120


class Command(BaseCommand):
    help = "Tell what Chronos costs on this host, on invented numbers: seconds, memory, its file."

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            with open(settings.PYRACAST_CHRONOS_WEIGHTS, "rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
        except OSError as error:
            raise CommandError(f"The weights cannot be read: {error.strerror}.") from None
        self.stdout.write(f"weights sha256 {digest}")
        for number in range(1, _CHILDREN + 1):
            series = _invented(number)
            started = time.monotonic()
            try:
                ask(series, _MOST_SECONDS)
            except ChronosError as error:
                raise CommandError(f"Child {number} gave no answer: {error}.") from None
            self.stdout.write(f"child {number}: {time.monotonic() - started:.1f} s")
        peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * 1024 / 1e6
        self.stdout.write(f"most memory of a child: {peak:.0f} MB")


def _invented(seed: int) -> Floats:
    """A meter with a gap, five forecasts of it, sun and temperature, until two days ahead."""
    random = np.random.default_rng(seed)
    hour = np.arange(_PAST_HOURS + HOURS_AHEAD)
    sun = np.clip(np.sin((hour % 24 - 3) / 12 * np.pi), 0, None)
    forecasts = sun * random.uniform(0.3, 1, (5, len(hour)))
    meter = np.clip(forecasts[0] * random.uniform(0.7, 1.2, len(hour)), 0, 1)
    meter[100:130] = np.nan
    meter[-HOURS_AHEAD:] = np.nan
    return np.vstack((meter, forecasts, sun, 10 + 8 * sun)).astype(np.float32)
