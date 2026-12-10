from collections.abc import Callable, Mapping
from types import MappingProxyType

from . import method
from .contract import MethodInput, MethodOutput

type Version = Callable[[MethodInput], MethodOutput]

# Versions under evaluation: the replay may run them; the morning never imports or issues them.
CANDIDATES: Mapping[str, Version] = MappingProxyType({"open-blend-v3": method.open_blend_v3})


def replayable_versions() -> dict[str, Version]:
    shared = set(method.VERSIONS) & set(CANDIDATES)
    if shared:
        raise ValueError(f"A version is both issued and a candidate: {', '.join(sorted(shared))}")
    return {**method.VERSIONS, **CANDIDATES}


def replay_forecast(version: str, inputs: MethodInput) -> MethodOutput:
    run = replayable_versions().get(version)
    if run is None:
        raise ValueError(f"Unknown forecast version: {version}")
    return run(inputs)


# A name in both registries is refused when the module loads, before any replay.
replayable_versions()
