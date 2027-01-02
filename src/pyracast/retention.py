import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from pyracast.accounts.retention import (
    end_expired_sessions,
    purge_closed_invitations,
    purge_ended_support_visits,
    reclaim_abandoned_signups,
)
from pyracast.links.discovery import expire_disabled_stations
from pyracast.links.installers import expire_installer_links
from pyracast.links.storage import purge_replies
from pyracast.method_forecasts.stop_light import purge_old_light
from pyracast.notifications.outbox import purge_finished_mail
from pyracast.notifications.retention import (
    close_unlisted_addresses,
    purge_closed_unreachable,
    trim_rendered_mail,
)
from pyracast.outreach.comparisons import drop_unused_comparisons
from pyracast.outreach.proof_lifecycle import (
    erase_closed_proof_requests,
    expire_elapsed_proof_links,
    trim_expired_proof_payloads,
)
from pyracast.outreach.queue import forget_notes_of_deleted_workspaces
from pyracast.plants.production_import_jobs import expire_abandoned_production_imports

logger = logging.getLogger(__name__)
# Rows one sweep removes or trims per dispatcher cycle, oldest first; the next cycle continues.
SWEEP_BATCH = 500


@dataclass(frozen=True)
class Retention:
    rows: str
    period: timedelta
    # Removes or trims at most `limit` rows that ended before the cutoff; returns how many.
    sweep: Callable[[datetime, int], int]

    def run(self, now: datetime) -> int:
        count = self.sweep(now - self.period, SWEEP_BATCH)
        if count:
            logger.info("retention_swept rows=%s count=%s", self.rows, count)
        return count


def _erase_proof_requests(cutoff: datetime, limit: int) -> int:
    period = next(entry.period for entry in RETENTION if entry.sweep is _erase_proof_requests)
    return erase_closed_proof_requests(cutoff, limit, closed_period=period)


# How long each kind of row is kept after it ended: the owner's privacy decision, changed only
# with the owner.
RETENTION = (
    Retention("installer_links", timedelta(0), expire_installer_links),
    Retention("station_lists", timedelta(0), expire_disabled_stations),
    Retention("source_replies", timedelta(days=35), purge_replies),
    Retention("abandoned_production_imports", timedelta(0), expire_abandoned_production_imports),
    Retention("sessions", timedelta(0), end_expired_sessions),
    Retention("abandoned_signups", timedelta(days=7), reclaim_abandoned_signups),
    Retention("deleted_workspace_notes", timedelta(0), forget_notes_of_deleted_workspaces),
    Retention("unused_comparisons", timedelta(0), drop_unused_comparisons),
    Retention("expired_proof_links", timedelta(0), expire_elapsed_proof_links),
    Retention("expired_proof_payloads", timedelta(days=30), trim_expired_proof_payloads),
    Retention("closed_proof_requests", timedelta(days=90), _erase_proof_requests),
    Retention("finished_mail", timedelta(days=7), purge_finished_mail),
    Retention("closed_invitations", timedelta(days=90), purge_closed_invitations),
    Retention("rendered_reminder_mail", timedelta(days=90), trim_rendered_mail),
    Retention("unlisted_unreachable_addresses", timedelta(0), close_unlisted_addresses),
    Retention("closed_unreachable_addresses", timedelta(days=90), purge_closed_unreachable),
    Retention("satellite_light", timedelta(days=150), purge_old_light),
    Retention("ended_support_visits", timedelta(days=730), purge_ended_support_visits),
)
