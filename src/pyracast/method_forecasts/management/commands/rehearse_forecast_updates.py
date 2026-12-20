import json
import time
from datetime import date, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction
from django.utils import timezone

from pyracast.accounts.models import Membership
from pyracast.incidents.models import PARTIAL_EFFECTS, IncidentRevision, PlantIncident
from pyracast.incidents.operations import _snapshot
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.plants.capacity import capacity_rows, latest_capacity
from pyracast.plants.models import (
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssueRefusal,
    MethodIssueVersion,
    Plant,
)


class _RehearsalRollbackError(Exception):
    pass


class Command(BaseCommand):
    help = (
        "Benchmark and rehearse automatic forecast updates on a plant's recorded live history "
        "without external provider calls (rolled back by default)."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--plant-id", type=int, required=True, help="Target plant ID.")
        parser.add_argument(
            "--backdate-days",
            type=int,
            default=30,
            help="Rehearse a late return / partial outage starting N days ago (default: 30).",
        )
        parser.add_argument(
            "--panels-mw",
            type=float,
            default=None,
            help="Optional reduced DC capacity (MW) when synthesising a partial outage.",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            dest="as_json",
            help="Emit structured JSON output.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        plant_id: int = options["plant_id"]
        backdate_days: int = options["backdate_days"]
        panels_mw: float | None = options["panels_mw"]
        as_json: bool = options["as_json"]

        plant = (
            Plant.objects.active()
            .select_related("region", "current_configuration")
            .filter(pk=plant_id)
            .first()
        )
        if plant is None or plant.current_configuration is None:
            raise CommandError(f"Active configured plant {plant_id} not found.")

        now = timezone.now()
        zone = plant.region.timezone
        today = now.astimezone(ZoneInfo(zone)).date()
        report: dict[str, Any] = {}

        try:
            with transaction.atomic():
                open_partial = (
                    PlantIncident.objects.filter(
                        plant=plant,
                        cancelled_at__isnull=True,
                        ends_at__isnull=True,
                        effect__in=PARTIAL_EFFECTS,
                    )
                    .order_by("starts_at", "pk")
                    .first()
                )
                rehearsed_action = ""
                if open_partial is not None:
                    return_day = max(
                        today - timedelta(days=1),
                        open_partial.starts_at.astimezone(ZoneInfo(zone)).date()
                        + timedelta(days=1),
                    )
                    return_at, _ = local_day_bounds(return_day, zone)
                    if return_at > now:
                        return_at = now
                    open_partial.ends_at = return_at
                    open_partial.revision += 1
                    open_partial.save(update_fields=("ends_at", "revision"))
                    IncidentRevision.objects.create(
                        incident=open_partial,
                        revision=open_partial.revision,
                        snapshot=_snapshot(open_partial),
                        actor=open_partial.updated_by,
                    )
                    rehearsed_action = f"close_open_partial:{open_partial.pk}"
                else:
                    start_day: date = today - timedelta(days=max(1, backdate_days))
                    start_at, _ = local_day_bounds(start_day, zone)
                    end_at, _ = local_day_bounds(today, zone)
                    dc = panels_mw
                    if dc is None:
                        cap = latest_capacity(plant.pk, as_of=now)
                        if cap is None:
                            raise CommandError(f"Plant {plant_id} has no capacity record.")
                        dc = max(0.1, round(capacity_rows(cap)[-1].dc_capacity_mw * 0.75, 3))
                    actor = (
                        Membership.objects.filter(tenant=plant.region.tenant).order_by("pk").first()
                    )
                    if actor is None:
                        raise CommandError(f"Plant {plant_id} workspace has no members.")
                    synthetic = PlantIncident.objects.create(
                        plant=plant,
                        declared_configuration=plant.current_configuration,
                        kind="panels",
                        title="Rehearsal partial loss",
                        notes="",
                        starts_at=start_at,
                        ends_at=min(end_at, now),
                        effect="reduced_capacity",
                        stations_out=[],
                        available_dc_mw=dc,
                        created_by=actor.user,
                        updated_by=actor.user,
                    )
                    IncidentRevision.objects.create(
                        incident=synthetic,
                        revision=synthetic.revision,
                        snapshot=_snapshot(synthetic),
                        actor=actor.user,
                    )
                    rehearsed_action = f"synthetic_partial:{start_day.isoformat()}"

                Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=now)

                t0 = time.monotonic()
                reconcile_forecast_updates(now)
                sweep_ms = round((time.monotonic() - t0) * 1000, 2)

                states = list(
                    ForecastUpdateState.objects.filter(
                        plant=plant,
                        status__in=(ForecastUpdateStatus.PENDING, ForecastUpdateStatus.RETRY),
                    ).order_by("priority_band", "-focus_date", "due_since", "pk")
                )
                queued_count = len(states)
                forward_queued = sum(1 for s in states if s.lane == "forward")
                background_queued = sum(1 for s in states if s.lane == "background")

                versions_before = MethodIssueVersion.objects.filter(plant=plant).count()
                refusals_before = MethodIssueRefusal.objects.filter(plant=plant).count()

                per_call_ms: list[float] = []
                for state in states:
                    call_start = time.monotonic()
                    deliver_forecast_update(state.pk, bypass_admission=True)
                    per_call_ms.append(round((time.monotonic() - call_start) * 1000, 2))

                versions_written = (
                    MethodIssueVersion.objects.filter(plant=plant).count() - versions_before
                )
                refusals_written = (
                    MethodIssueRefusal.objects.filter(plant=plant).count() - refusals_before
                )
                failed_states = ForecastUpdateState.objects.filter(
                    plant=plant, status=ForecastUpdateStatus.FAILED
                ).count()
                report = {
                    "plant_id": plant.pk,
                    "rehearsed_action": rehearsed_action,
                    "rolled_back": True,
                    "sweep_ms": sweep_ms,
                    "queued_calls": queued_count,
                    "forward_calls": forward_queued,
                    "background_calls": background_queued,
                    "versions_written": versions_written,
                    "refusals_written": refusals_written,
                    "failed_calls": failed_states,
                    "total_replay_ms": round(sum(per_call_ms), 2),
                    "mean_call_ms": round(sum(per_call_ms) / len(per_call_ms), 2)
                    if per_call_ms
                    else 0.0,
                }
                raise _RehearsalRollbackError
        except _RehearsalRollbackError:
            pass

        if as_json:
            self.stdout.write(json.dumps(report, sort_keys=True))
        else:
            self.stdout.write(
                f"Plant {report['plant_id']} ({report['rehearsed_action']}, rolled back): "
                f"sweep={report['sweep_ms']}ms queued={report['queued_calls']} "
                f"(forward={report['forward_calls']}, background={report['background_calls']}) "
                f"versions={report['versions_written']} refusals={report['refusals_written']} "
                f"failed={report['failed_calls']} total_replay={report['total_replay_ms']}ms"
            )
