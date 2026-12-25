"""Shows where a test hung before its parallel worker ends: pytest-timeout writes that to the
worker's terminal, which pytest-xdist discards."""

import faulthandler
import os
from threading import Timer
from typing import Any

import pytest

STDERR = 2
TIME_LIMIT = pytest.StashKey[Timer]()


def end_worker(item: pytest.Item) -> None:
    try:
        item.config.pluginmanager.getplugin("capturemanager").suspend_global_capture(item)
        os.write(STDERR, f"\n{item.nodeid} passed its time limit\n".encode())
        faulthandler.dump_traceback(STDERR)
    finally:
        os._exit(1)


@pytest.hookimpl(optionalhook=True)
def pytest_timeout_set_timer(item: pytest.Item, settings: Any) -> bool | None:
    if not hasattr(item.config, "workerinput"):
        return None
    timer = Timer(settings.timeout, end_worker, (item,))
    item.stash[TIME_LIMIT] = timer
    timer.start()
    return True


@pytest.hookimpl(optionalhook=True)
def pytest_timeout_cancel_timer(item: pytest.Item) -> bool | None:
    timer = item.stash.get(TIME_LIMIT, None)
    if timer is None:
        return None
    timer.cancel()
    timer.join()
    return True
