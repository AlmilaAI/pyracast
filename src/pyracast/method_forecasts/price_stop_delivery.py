from copy import copy
from datetime import datetime, timedelta

from pyracast.plants.capacity import latest_capacity
from pyracast.plants.forecasting import stored_instant
from pyracast.plants.incident_forecasts import UNKNOWN_IMPACT_FLAG, KnownOutages
from pyracast.plants.method_outlook import overlay_method_figure, result_to_act_on
from pyracast.plants.models import MethodIssue, MethodIssueVersion, Plant

from .other_figure import current_outage_figure
from .price_stop_inputs import midnight
from .price_stop_rule import Interval
from .price_stops import Delivery


def stored_delivery(
    plant: Plant,
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    known: KnownOutages,
    *,
    as_of: datetime,
    resolution_minutes: int,
) -> Delivery:
    return StoredReader(plant, as_of).delivery(
        issue, version, known, resolution_minutes=resolution_minutes
    )


class StoredReader:
    """Reuse the cutoff capacity for all issues of one plant in the same snapshot."""

    def __init__(self, plant: Plant, as_of: datetime) -> None:
        capacity = latest_capacity(plant.pk, as_of=as_of)
        if capacity is None:
            raise ValueError("No capacity at cutoff")
        self.plant = copy(plant)
        vars(self.plant)["capacity_version"] = {
            "revision": capacity.revision,
            "rows": vars(capacity)["snapshot_rows"],
        }
        self.as_of = as_of

    def delivery(
        self,
        issue: MethodIssue,
        version: MethodIssueVersion | None,
        known: KnownOutages,
        *,
        resolution_minutes: int,
    ) -> Delivery:
        plant, as_of = self.plant, self.as_of
        config = issue.configuration
        if (
            config is None
            or config.plant_id != plant.pk
            or issue.plant_id != plant.pk
            or issue.issued_at > as_of
            or known.losses is None
            or (
                version
                and (
                    version.issue_id != issue.pk
                    or version.plant_id != plant.pk
                    or version.committed_at > as_of
                )
            )
        ):
            raise ValueError("Issue, version or losses unavailable for this plant at cutoff")
        start = midnight(issue.target_date)
        current = known.during(start, start + timedelta(days=1))
        normal, _, scenario = overlay_method_figure(
            plant,
            issue,
            resolution_minutes,
            as_of,
            current.stops,
            version=version,
            losses=current.losses,
            replay=current_outage_figure,
        )
        result = result_to_act_on(normal, scenario)
        duration = timedelta(minutes=result["resolution_minutes"])
        values = []
        for i, row in enumerate(result["intervals"]):
            left = start + i * duration
            right = left + duration
            if stored_instant(row["start"]) != left or stored_instant(row["end"]) != right:
                raise ValueError("Forecast intervals must tile the Istanbul delivery day")
            flags = tuple(row.get("quality_flags", ()))
            if any(s.effect_unknown and s.overlaps(left, right) for s in current.stops):
                flags += (UNKNOWN_IMPACT_FLAG,)
            if not row["complete"] and "outage_update_pending" in result["quality_flags"]:
                flags += ("outage_update_pending",)
            values.append(Interval(row["energy_mwh"], row["complete"], flags))
        return Delivery(
            issue.target_date,
            plant.pk,
            config.pk,
            issue.pk,
            version.pk if version else None,
            tuple(values),
        )
