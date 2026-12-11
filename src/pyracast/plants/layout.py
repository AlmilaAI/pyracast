from django.db.models import Q

from pyracast.plants.models import (
    MethodIssueStatus,
    MountingType,
    PlantConfiguration,
    PlantSubmission,
)


def method_served_declaration(
    record: PlantConfiguration | PlantSubmission | None,
) -> bool:
    return record is not None and record.mounting_type == MountingType.TRACKING


def declaration_refusal(
    record: PlantConfiguration | PlantSubmission | None,
) -> MethodIssueStatus | None:
    if record is None:
        return MethodIssueStatus.NO_CONFIGURATION
    if record.mounting_type != MountingType.TRACKING:
        return MethodIssueStatus.UNSUPPORTED_MOUNTING
    return None


def method_served_configuration_filter() -> Q:
    return Q(current_configuration__mounting_type=MountingType.TRACKING)
