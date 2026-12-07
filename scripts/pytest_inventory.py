import json
import os
from pathlib import Path

import pytest


def pytest_collection_finish(session: pytest.Session) -> None:
    path = Path(os.environ["PYRACAST_TEST_INVENTORY"])
    nodes = sorted(item.nodeid for item in session.items)
    if len(set(nodes)) != len(nodes):
        raise pytest.UsageError("The full collection contains repeated test IDs")
    path.write_text(json.dumps(nodes), encoding="utf-8")
