from datetime import datetime

from django.utils import timezone

from pyracast.epias import EpiasClient, EpiasPlant
from pyracast.metering.directory_models import DirectoryRefresh, DirectoryScope
from pyracast.metering.directory_reconcile import reconcile_market_directory
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_directory import (
    request_directory_refresh,
    run_market_directory_refresh,
)
from pyracast.metering.market_priority import DIRECTORY
from pyracast.metering.models import PlantCodeProposal

UNRELATED = EpiasPlant(90567, "40W000000000788C", "Unrelated", "Other")


def publish(scope: DirectoryScope, client: EpiasClient, now: datetime) -> DirectoryRefresh:
    request_directory_refresh([scope], now)
    work = reserve(now, DIRECTORY)
    assert work is not None
    refresh = DirectoryRefresh.objects.get(pk=work[1])
    assert refresh.scope == scope
    run_market_directory_refresh(refresh.pk, client=client, now=now, require_reservation=True)
    refresh.refresh_from_db()
    return refresh


def check_proposal(proposal_id: int, *, client: EpiasClient, now: datetime | None = None) -> None:
    at = now or timezone.now()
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
