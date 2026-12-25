from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime

from pyracast.plants.capacity import Row
from pyracast.plants.issue_choice import Chosen, forward_issues_with_version
from pyracast.plants.issued_forecasts import capacity_rows_for_source, issues_by_id, versions_by_id
from pyracast.plants.method_outlook import may_be_provisional, provisional_record_days
from pyracast.plants.models import MethodIssue, MethodIssueVersion

type IssueKey = tuple[int, int | None]


@dataclass(frozen=True, slots=True)
class ForwardIdentity:
    issue: MethodIssue
    version_id: int | None

    @property
    def key(self) -> IssueKey:
        return self.issue.pk, self.version_id


def _version_record(version_id: int | None) -> MethodIssueVersion | None:
    if version_id is None:
        return None
    return MethodIssueVersion.objects.only("diagnostics").get(pk=version_id)


def _provisional(identity: ForwardIdentity) -> bool:
    if not may_be_provisional(identity.issue.version):
        return False
    return provisional_record_days(identity.issue, _version_record(identity.version_id)) is not None


def _shown_identity(
    plant_id: int, day: date, at: datetime, reference_until: datetime | None = None
) -> ForwardIdentity | None:
    rows = (
        forward_issues_with_version(
            plant_id, day, day, known_by=at, reference_until=reference_until
        )
        .select_related(None)
        .only("pk", "plant_id", "version", "reference_at", "slot_at", "target_date")
    )
    issue = next(iter(rows), None)
    if issue is None:
        return None
    return ForwardIdentity(issue, getattr(issue, "latest_version_id", None))


def forward_identity(
    plant_id: int, day: date, at: datetime, *, reference_until: datetime | None = None
) -> ForwardIdentity | None:
    """The forecast an email may carry; none while it is provisional. Selects only the keys and
    call clock, without loading payloads under locks."""
    identity = _shown_identity(plant_id, day, at, reference_until)
    return None if identity is None or _provisional(identity) else identity


def day_without_figures(plant_id: int, day: date, at: datetime) -> Chosen | None:
    """The forecast that Forecast shows for a day to come, also while it is provisional."""
    identity = _shown_identity(plant_id, day, at)
    if identity is None:
        return None
    return Chosen(identity.issue, None, _version_record(identity.version_id))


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
