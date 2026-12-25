import json
import os
from pathlib import Path
from zlib import crc32

import pytest


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    index, count = map(int, os.environ["PYRACAST_TEST_INVENTORY_SLICE"].split("/"))
    if collection_path.is_dir():
        return None
    name = os.path.relpath(collection_path, config.rootpath)
    return None if crc32(name.encode()) % count == index - 1 else True


def pytest_collection_finish(session: pytest.Session) -> None:
    path = Path(os.environ["PYRACAST_TEST_INVENTORY"])
    nodes = sorted(item.nodeid for item in session.items)
    if len(set(nodes)) != len(nodes):
        raise pytest.UsageError("The full collection contains repeated test IDs")
    path.write_text(json.dumps(nodes), encoding="utf-8")


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    # A suite with few modules leaves a slice empty; the slices are only judged together.
    if exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED:
        session.exitstatus = pytest.ExitCode.OK
