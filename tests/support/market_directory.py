import hashlib
from collections.abc import Iterable
from datetime import datetime, timedelta

from django.utils import timezone

from pyracast.background.deadlines import ACTORS
from pyracast.epias import EpiasClient, EpiasPlant
from pyracast.metering.directory_models import (
    DirectoryContent,
    DirectoryEdition,
    DirectoryEntry,
    DirectoryHead,
    DirectoryRefresh,
    DirectoryScope,
)
from pyracast.metering.directory_reconcile import reconcile_market_directory
from pyracast.metering.eic_directory import directory_match_key
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_directory import (
    request_directory_refresh,
    run_market_directory_refresh,
)
from pyracast.metering.market_priority import DIRECTORY, METER
from pyracast.metering.models import PlantCodeProposal
from pyracast.update_clock import update_windows

UNRELATED = EpiasPlant(90567, "40W000000000788C", "Unrelated", "Other")


def _admitted_at(moment: datetime) -> datetime:
    # Reserve and claim after any overlapping quiet window while keeping evidence at wall clock.
    duration = ACTORS[METER].longest_run
    candidate = moment
    while windows := update_windows(candidate, duration):
        candidate = windows[-1][1] + timedelta(seconds=1)
    return candidate


def publish(scope: DirectoryScope, client: EpiasClient, now: datetime) -> DirectoryRefresh:
    admitted = _admitted_at(now)
    request_directory_refresh([scope], now)
    work = reserve(admitted, DIRECTORY)
    assert work is not None
    refresh = DirectoryRefresh.objects.get(pk=work[1])
    assert refresh.scope == scope
    run_market_directory_refresh(refresh.pk, client=client, now=admitted, require_reservation=True)
    refresh.refresh_from_db()
    return refresh


def check_proposal(proposal_id: int, *, client: EpiasClient, now: datetime | None = None) -> None:
    at = timezone.now() if now is None else now
    proposal = PlantCodeProposal.objects.get(pk=proposal_id)
    refresh = publish(DirectoryScope.REALTIME, client, at)
    if refresh.published_edition is None:
        return
    rows = refresh.published_edition.content.directoryentry_set.filter(match_eic=proposal.eic)
    choice = getattr(proposal, "verification", None)
    if (
        rows.filter(provider_plant_id=choice.provider_plant_id).exists()
        if choice and choice.action == "connect"
        else rows.count() == 1
    ):
        publish(DirectoryScope.SETTLEMENT, client, at)
    reconcile_market_directory(at)


def hold_directory(
    rows: Iterable[tuple[str, str, str]], scope: DirectoryScope = DirectoryScope.REALTIME
) -> None:
    """Publish a list of (name, short name, code) as the current one."""
    plants = list(rows)
    now = timezone.now()
    content = DirectoryContent.objects.create(
        scope=scope,
        content_sha256=hashlib.sha256(repr(plants).encode()).hexdigest(),
        entry_count=len(plants),
        keyed_entry_count=1,
    )
    DirectoryEntry.objects.bulk_create(
        DirectoryEntry(
            scope=scope,
            content=content,
            provider_plant_id=90000 + index,
            eic=eic,
            match_eic=directory_match_key(eic),
            name=name,
            short_name=short_name,
        )
        for index, (name, short_name, eic) in enumerate(plants)
    )
    head, _ = DirectoryHead.objects.get_or_create(scope=scope)
    head.current_edition = DirectoryEdition.objects.create(
        scope=scope,
        content=content,
        previous_edition=head.current_edition,
        acquired_at=now,
        published_at=now,
        content_changed=True,
    )
    head.save()
