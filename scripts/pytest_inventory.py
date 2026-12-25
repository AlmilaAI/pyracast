import json
import os
from pathlib import Path
from zlib import crc32

import pytest


def pytest_ignore_collect(collection_path: Path) -> bool | None:
    index, count = map(int, os.environ["PYRACAST_TEST_INVENTORY_SLICE"].split("/"))
    if collection_path.is_dir() or crc32(os.fsencode(collection_path)) % count == index - 1:
        return None
    return True


def pytest_collection_finish(session: pytest.Session) -> None:
    path = Path(os.environ["PYRACAST_TEST_INVENTORY"])
    nodes = sorted(item.nodeid for item in session.items)
    if len(set(nodes)) != len(nodes):
        raise pytest.UsageError("The full collection contains repeated test IDs")
    path.write_text(json.dumps(nodes), encoding="utf-8")
