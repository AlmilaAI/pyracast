"""Results by hour taken over from the last calculation as far as both read the same bits."""

from collections import OrderedDict
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Any

import numpy as np
import numpy.typing as npt

type Arrays = tuple[npt.NDArray[Any], ...]


@dataclass(frozen=True)
class Read:
    """Arrays whose first axis is `starts`; no hour reads a row of a later start."""

    starts: npt.NDArray[np.datetime64]
    arrays: Arrays


@dataclass(frozen=True)
class _Kept:
    rests_on: object
    read: Read
    made: Arrays


def _is_same_memory(left: npt.NDArray[Any], right: npt.NDArray[Any]) -> bool:
    return (
        not (left.flags.writeable or right.flags.writeable)
        and left.ctypes.data == right.ctypes.data
        and left.strides == right.strides
    )


def rows_alike(kept: Arrays, asked: Arrays) -> int:
    """How many rows from the first on hold the same bits in every array."""
    rows = min(len(kept[0]), len(asked[0]))
    for left, right in zip(kept, asked, strict=True):
        if not rows or left.dtype != right.dtype or left.shape[1:] != right.shape[1:]:
            return 0
        if _is_same_memory(left, right):
            continue
        bits = f"u{left.dtype.itemsize}"
        differs = left[:rows].view(bits) != right[:rows].view(bits)
        if differs.ndim > 1:
            differs = differs.reshape(rows, -1).any(axis=1)
        if differs.any():
            rows = int(differs.argmax())
    return rows


class AlikeHours:
    """The last result of each calculation that takes no hour from another day.

    What a day read is compared, never its date: a day is taken over only where it and all days
    before it read the same bits as last time. One result a name, and few names, bound the memory.
    """

    def __init__(self, most_names: int = 32) -> None:
        self._most_names = most_names
        self._kept: OrderedDict[Hashable, _Kept] = OrderedDict()

    def made(
        self,
        name: Hashable,
        rests_on: object,
        day_index: npt.NDArray[np.intp],
        read: Read,
        since: Callable[[int], Arrays],
        *,
        days: int | None = None,
    ) -> Arrays:
        """`since` computes from a day on, and `day_index` says the day of each hour of `read`.
        The results have a row for each hour or, with `days`, for each day."""
        kept = self._kept.pop(name, None)
        alike = 0
        if kept is not None and kept.rests_on == rests_on:
            alike = rows_alike((kept.read.starts, *kept.read.arrays), (read.starts, *read.arrays))
        if kept is not None and alike and alike == len(day_index):
            made = tuple(array[: len(day_index) if days is None else days] for array in kept.made)
        elif kept is not None and alike and (day := int(day_index[alike])):
            before = int(day_index.searchsorted(day)) if days is None else day
            made = tuple(
                np.concatenate([held[:before], later])
                for held, later in zip(kept.made, since(day), strict=True)
            )
        else:
            made = since(0)
        for array in (*read.arrays, *made):
            array.flags.writeable = False
        self._kept[name] = _Kept(rests_on, read, made)
        while len(self._kept) > self._most_names:
            self._kept.popitem(last=False)
        return made


def by_hour(
    alike: AlikeHours | None,
    name: Hashable,
    rests_on: object,
    day_index: npt.NDArray[np.intp],
    read: Callable[[], Read],
    since: Callable[[int], Arrays],
) -> Arrays:
    """Every hour of what `since` computes from a day on; without `alike`, all of it anew."""
    if alike is None:
        return since(0)
    return alike.made(name, rests_on, day_index, read(), since)
