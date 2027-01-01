"""How a version makes a day, as an issue records it: an update or a replay follows the record."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from typing import Any

from pyracast.forecast_method.contract import DatedLayout, FixedMount, SingleAxisMount
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.plants.capacity import Row, covering
from pyracast.plants.models import MountKind
from pyracast.shared_correction.centre_version import CENTRE_VERSIONS, Fit, WithheldError
from pyracast.shared_correction.old_readings import OldReadings

DUAL_AXIS = "dual_axis"


def shared_fit_applies(layouts: Sequence[DatedLayout | Row], day: date) -> bool:
    layout = covering(layouts, day)
    return all(
        array.mount in (MountKind.FIXED, MountKind.SINGLE_AXIS)
        if isinstance(array.mount, str)
        else isinstance(array.mount, FixedMount | SingleAxisMount)
        for array in layout.arrays
    )


@dataclass(frozen=True)
class Calculation:
    version: str
    # A version can also issue its base without a correction.
    corrected: bool = True
    # The digests of the recorded fit; without them the target day chooses.
    fit: Mapping[str, str] | None = None
    # Where the day also asked for the forecast at the level of the year.
    old_readings: OldReadings | None = None
    # The newest day whose readings it learnt from, where the ordinary window ends before it:
    # yesterday for today, or after midnight the day that has just ended for a first forecast.
    read_through: date | None = None

    @property
    def unpinned(self) -> Calculation:
        """As a day that no issue has recorded asks for it."""
        return replace(self, fit=None, old_readings=None, read_through=None)

    @property
    def is_known(self) -> bool:
        """Whether this release holds the recorded fit."""
        return self.fit is None or CENTRE_VERSIONS[self.version].fit_with(self.fit) is not None

    def fit_on(self, day: date) -> Fit:
        known = CENTRE_VERSIONS[self.version]
        fit = known.fit_on(day) if self.fit is None else known.fit_with(self.fit)
        if fit is None:
            raise WithheldError("unknown_fit")
        return fit

    def answers_for_dcac(self, day: date, dcac: float) -> bool:
        return CENTRE_VERSIONS[self.version].answers_for_dcac(self.fit_on(day), dcac)

    def lag_on(self, day: date) -> int:
        if self.read_through is None:
            return METER_LAG_DAYS
        return (day - self.read_through).days

    def record(self, day: date) -> dict[str, object]:
        if not self.corrected:
            return {"corrected": False}
        record: dict[str, object] = {"corrected": True, "fit": self.fit_on(day).digests}
        if (old := self.old_readings) is not None:
            record["old_readings"] = {**vars(old), "last_read": old.last_read.isoformat()}
        if self.read_through is not None:
            record["read_through"] = self.read_through.isoformat()
        return record


def _recorded_old_readings(recorded: Mapping[str, Any] | None) -> OldReadings | None:
    if recorded is None:
        return None
    last_read = date.fromisoformat(recorded["last_read"])
    return OldReadings(last_read, recorded["days"], recorded["share"])


def recorded_calculation(version: str, inputs: Mapping[str, Any]) -> Calculation:
    """An issue from before the record was corrected, by the fit of its day."""
    recorded = inputs.get("calculation")
    if recorded is None or version not in CENTRE_VERSIONS:
        return Calculation(version)
    through = recorded.get("read_through")
    read_through = None if through is None else date.fromisoformat(through)
    if not recorded["corrected"]:
        return Calculation(version, corrected=False, read_through=read_through)
    old = _recorded_old_readings(recorded.get("old_readings"))
    return Calculation(version, fit=recorded["fit"], old_readings=old, read_through=read_through)
