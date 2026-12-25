"""How a version makes a day, as an issue records it: an update or a replay follows the record."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from pyracast.shared_correction.centre_version import CENTRE_VERSIONS, Fit, WithheldError


@dataclass(frozen=True)
class Calculation:
    version: str
    # A version with the weather centres' runs also stands for its base alone, without them.
    corrected: bool = True
    # The digests of the recorded fit; without them the target day chooses.
    fit: Mapping[str, str] | None = None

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

    def record(self, day: date) -> dict[str, object]:
        if not self.corrected:
            return {"corrected": False}
        return {"corrected": True, "fit": self.fit_on(day).digests}


def recorded_calculation(version: str, inputs: Mapping[str, Any]) -> Calculation:
    """An issue from before the record was corrected, by the fit of its day."""
    recorded = inputs.get("calculation")
    if recorded is None or version not in CENTRE_VERSIONS:
        return Calculation(version)
    if not recorded["corrected"]:
        return Calculation(version, corrected=False)
    return Calculation(version, fit=recorded["fit"])
