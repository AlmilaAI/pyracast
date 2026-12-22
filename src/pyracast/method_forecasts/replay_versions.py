from pyracast.forecast_method import candidates
from pyracast.forecast_method.contract import MethodInput, MethodOutput
from pyracast.shared_correction.version import OPEN_BLEND_V5, open_blend_v5


def replayable_versions() -> dict[str, candidates.Version]:
    return {**candidates.replayable_versions(), OPEN_BLEND_V5: open_blend_v5}


def replay_forecast(version: str, inputs: MethodInput) -> MethodOutput:
    if version == OPEN_BLEND_V5:
        return open_blend_v5(inputs)
    return candidates.replay_forecast(version, inputs)
