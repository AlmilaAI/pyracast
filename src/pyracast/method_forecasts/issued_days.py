from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime

from pyracast.plants.capacity import Row
from pyracast.plants.issue_choice import forward_issues_with_version
from pyracast.plants.issued_forecasts import capacity_rows_for_source, issues_by_id, versions_by_id
from pyracast.plants.method_outlook import provisional_record_days
from pyracast.plants.models import ForecastSeries, MethodIssue, MethodIssueVersion

type IssueKey = tuple[int, int | None]


@dataclass(frozen=True, slots=True)
class ForwardIdentity:
    issue: MethodIssue
    version_id: int | None

    @property
    def key(self) -> IssueKey:
        return self.issue.pk, self.version_id


def _provisional(identity: ForwardIdentity) -> bool:
    if identity.issue.version != ForecastSeries.OPEN_BLEND_V5:
        return False
    version = (
        None
        if identity.version_id is None
        else MethodIssueVersion.objects.only("diagnostics").get(pk=identity.version_id)
    )
    return provisional_record_days(identity.issue, version) is not None


def forward_identity(plant_id: int, day: date, at: datetime) -> ForwardIdentity | None:
    """The forecast an email may carry; none while it is provisional. Selects only the keys and
    call clock, without loading payloads under locks."""
    rows = (
        forward_issues_with_version(plant_id, day, day, known_by=at, slot_until=at)
        .select_related(None)
        .only("pk", "plant_id", "version", "reference_at", "slot_at", "target_date")
    )
    issue = next(iter(rows), None)
    if issue is None:
        return None
    identity = ForwardIdentity(issue, getattr(issue, "latest_version_id", None))
    return None if _provisional(identity) else identity


@dataclass(frozen=True, slots=True)
class PinnedDay:
    issue: MethodIssue
    version: MethodIssueVersion | None

    @property
    def capacity_rows(self) -> tuple[Row, ...]:
        return capacity_rows_for_source(self.issue, self.version)


def pinned_days(plant_id: int, keys: Collection[IssueKey]) -> dict[IssueKey, PinnedDay]:
    issues = issues_by_id(plant_id, {issue_id for issue_id, _ in keys})
    versions = versions_by_id(plant_id, {ver_id for _, ver_id in keys if ver_id is not None})
    days: dict[IssueKey, PinnedDay] = {}
    for issue_id, ver_id in keys:
        issue = issues.get(issue_id)
        if issue is None:
            continue
        version = versions.get(ver_id) if ver_id is not None else None
        if ver_id is not None and (version is None or version.issue_id != issue_id):
            continue
        days[(issue_id, ver_id)] = PinnedDay(issue, version)
    return days
