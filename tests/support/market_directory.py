from datetime import datetime, timedelta

from django.utils import timezone

from pyracast.background.deadlines import ACTORS
from pyracast.epias import EpiasClient, EpiasPlant
from pyracast.metering.directory_models import DirectoryRefresh, DirectoryScope
from pyracast.metering.directory_reconcile import reconcile_market_directory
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
