import sys
from types import ModuleType

import pytest

from pyracast.background.failures import Deferrals


def loaded_deferrals() -> list[Deferrals]:
    seen: set[int] = set()
    instances: list[Deferrals] = []
    for name, module in list(sys.modules.items()):
        if (name == "pyracast" or name.startswith("pyracast.")) and isinstance(module, ModuleType):
            for value in tuple(vars(module).values()):
                if isinstance(value, Deferrals) and id(value) not in seen:
                    seen.add(id(value))
                    instances.append(value)
    return instances


def reset_deferrals(monkeypatch: pytest.MonkeyPatch) -> list[Deferrals]:
    instances = loaded_deferrals()
    for instance in instances:
        monkeypatch.setattr(instance, "_until", {})
    return instances
