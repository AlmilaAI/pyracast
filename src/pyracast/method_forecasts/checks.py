from datetime import date

from django.core.checks import CheckMessage, Error

from pyracast.shared_correction.centre_version import (
    CENTRE_VERSIONS,
    centre_net,
    centre_second,
    centre_trees,
)
from pyracast.shared_correction.correction_file import DamagedCorrectionFileError


def check_learnt_files(**_kwargs: object) -> list[CheckMessage]:
    """Before a release takes over: a file that cannot be read would cost every plant its
    correction, whichever day asks for it first."""
    problems: list[CheckMessage] = []
    for version, known in CENTRE_VERSIONS.items():
        for fit in known.fits:
            for read in (centre_trees, centre_net, centre_second):
                try:
                    read(fit)
                except DamagedCorrectionFileError as error:
                    fault = f"A learnt file of {version} from {fit.first_day} is damaged: {error}."
                    problems.append(Error(fault, id="method_forecasts.E001"))
            if date.min < fit.first_day <= fit.learnt_until:
                fault = f"The fit of {version} from {fit.first_day} learnt until a later day."
                problems.append(Error(fault, id="method_forecasts.E001"))
    return problems
