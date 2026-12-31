"""A stored run whose numbers are not those that were read is emptied and read again."""

import logging

from django.db import transaction
from django.db.models import F, Q

from .models import CentreRun
from .runs import Source
from .values import is_whole

logger = logging.getLogger(__name__)
# Forecasts name the row and its digest, so everything but the numbers stays.
EMPTIED = Q(content=b"")
# Where an emptied row goes once another needs its part.
_SET_ASIDE = 1_000_000_000


def empty_damaged_run(pk: int) -> None:
    """One whose numbers are intact stays as it is, whatever its reader makes of it."""
    with transaction.atomic():
        run = CentreRun.objects.select_for_update().filter(~EMPTIED, pk=pk, gap="").first()
        if run is None or is_whole(bytes(run.content or b""), run.sha256):
            return
        run.content = b""
        run.save(update_fields=("content",))
    logger.error(
        "centre_run_damaged id=%s source=%s run=%s",
        pk,
        Source(run.source).name,
        run.starts_at.isoformat(),
    )


def filled_again(row: CentreRun) -> bool:
    """Whether an emptied row had these very numbers, which it has again now. One that had others
    leaves its part to the new row."""
    emptied = CentreRun.objects.filter(
        EMPTIED, source=row.source, starts_at=row.starts_at, day=row.day
    )
    same = emptied.filter(sha256=row.sha256, layout=row.layout)
    if same.filter(part__lt=_SET_ASIDE).update(content=row.content):
        return True
    emptied.filter(part=row.part).update(part=_SET_ASIDE + F("pk"))
    return bool(same.update(content=row.content, part=row.part))
