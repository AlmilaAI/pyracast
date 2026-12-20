from collections.abc import Mapping

from django.contrib.auth.models import User
from django.db import models
from django.utils.translation import gettext_lazy

from pyracast.accounts.acting import ActingRole
from pyracast.event_details import (
    BOOLEAN,
    INTEGER,
    INTEGERS,
    OPTIONAL_INTEGER,
    OPTIONAL_TEXT,
    TEXT,
    DetailShape,
    Kind,
    shaped,
    texts,
)
from pyracast.plants.models import COMPARED_CONFIGURATION_FIELDS, PlantEvent, PlantEventAction


class DisconnectCause(models.TextChoices):
    PLANT_CODE_CHANGED = "plant_code_changed", gettext_lazy("Plant code changed")
    CODE_REMOVED = "code_removed", gettext_lazy("Plant code removed")
    OPERATOR = "operator", gettext_lazy("Disconnected by hand")
    BIN = "bin", gettext_lazy("Plant moved to recycle bin")


EPIAS_ORIGIN = Kind("meter connection origin", lambda value: value in ActingRole)
EPIAS_CONNECTION_WITH_ORIGIN: DetailShape = {
    "provider_plant_id": INTEGER,
    "eic": TEXT,
    "revision": INTEGER,
    "origin": EPIAS_ORIGIN,
}
EPIAS_DISCONNECTION: DetailShape = {
    **EPIAS_CONNECTION_WITH_ORIGIN,
    "cause": Kind("disconnect cause", lambda value: value in DisconnectCause.values),
}
CHANGED_FIELDS: DetailShape = {
    "configuration_id": INTEGER,
    "changed_fields": texts(COMPARED_CONFIGURATION_FIELDS),
}
PLAN_LINK: DetailShape = {
    "mapping_id": INTEGER,
    "source": TEXT,
    "starts_on": TEXT,
    "ends_before": OPTIONAL_TEXT,
    "revision": OPTIONAL_INTEGER,
    "measurement_basis": OPTIONAL_TEXT,
}
PLAN_LINK_REVERIFIED: DetailShape = {**PLAN_LINK, "previous_revision": INTEGER}
PLAN_BASIS: DetailShape = {"mapping_id": INTEGER, "starts_on": TEXT, "measurement_basis": TEXT}
ACTIVATION: DetailShape = {
    "activation_id": INTEGER,
    "calibration_id": OPTIONAL_INTEGER,
    "configuration_id": INTEGER,
    "origin": TEXT,
    "enabled_by_id": OPTIONAL_INTEGER,
}
AUTOMATION: DetailShape = {"configuration_id": OPTIONAL_INTEGER, "cause": TEXT}
SUBMISSION: DetailShape = {}
OPTIONAL_ORIGIN = Kind("optional acting origin", lambda value: value == "" or value in ActingRole)
PLANT_CODE_PROPOSED: DetailShape = {
    "proposal_id": INTEGER,
    "code": TEXT,
    "origin": EPIAS_ORIGIN,
    "eic_confirmed_as_registered": BOOLEAN,
}
PLANT_CODE_PROPOSAL_WITHDRAWN: DetailShape = {
    "proposal_id": INTEGER,
    "code": TEXT,
    "origin": EPIAS_ORIGIN,
}
PLANT_CODE_CHANGED: DetailShape = {
    "proposal_id": INTEGER,
    "previous_code": TEXT,
    "code": TEXT,
    "configuration_id": OPTIONAL_INTEGER,
    "origin": EPIAS_ORIGIN,
    "accepted_by": OPTIONAL_INTEGER,
    "accepted_origin": OPTIONAL_ORIGIN,
    "restored_from": OPTIONAL_INTEGER,
}
PLANT_CODE_REMOVED: DetailShape = {"code": TEXT, "origin": EPIAS_ORIGIN}


_CAPACITY_ROW_KEYS = {
    "first_day",
    "dc_capacity_mw",
    "export_limit_mw",
    "inverter_station_count",
    "inverter_capacity_mw",
    "arrays",
    "stations",
    "storage",
    "other_generation",
    "provenance",
}


def _capacity_rows(value: object) -> bool:
    return isinstance(value, list) and all(
        isinstance(row, dict)
        and row.keys() == _CAPACITY_ROW_KEYS
        and isinstance(row["first_day"], str)
        and type(row["dc_capacity_mw"]) in (int, float)
        and type(row["export_limit_mw"]) in (int, float, type(None))
        and type(row["inverter_station_count"]) in (int, type(None))
        and type(row["inverter_capacity_mw"]) in (int, float, type(None))
        and isinstance(row["arrays"], list)
        and isinstance(row["stations"], list)
        and isinstance(row["storage"], dict)
        and isinstance(row["other_generation"], dict)
        and isinstance(row["provenance"], dict)
        for row in value
    )


CAPACITY_ROWS = Kind("capacity rows", _capacity_rows)
CAPACITY_DETAILS = {
    "revision": INTEGER,
    "operation": TEXT,
    "before": CAPACITY_ROWS,
    "after": CAPACITY_ROWS,
}
IMPORT_DETAILS = {
    "import_job_id": INTEGER,
    "production_import_id": OPTIONAL_INTEGER,
    "configuration_id": INTEGER,
    "measurement_basis": TEXT,
    "code_run": INTEGER,
    "file_name": TEXT,
    "file_sha256": TEXT,
    "file_unit": TEXT,
    "interval_minutes": OPTIONAL_INTEGER,
    "written": INTEGER,
    "unchanged": INTEGER,
    "refused": INTEGER,
    "status": TEXT,
}
PLANT_EVENT_DETAILS: Mapping[str, DetailShape] = {
    PlantEventAction.CAPACITY_CHANGED: CAPACITY_DETAILS,
    PlantEventAction.SUBMISSION_SAVED: SUBMISSION,
    PlantEventAction.CONFIGURATION_CREATED: CHANGED_FIELDS,
    PlantEventAction.PLANT_RENAMED: {"old": TEXT, "new": TEXT},
    PlantEventAction.OBSERVATIONS_IMPORTED: {
        "configuration_id": INTEGER,
        "created": INTEGER,
        "ids": INTEGERS,
    },
    PlantEventAction.PRODUCTION_IMPORTED: IMPORT_DETAILS,
    PlantEventAction.PRODUCTION_CHANGED: {
        "origin": TEXT,
        "configuration_id": INTEGER,
        "created_ids": INTEGERS,
        "unchanged": INTEGER,
        "file_name": OPTIONAL_TEXT,
        "file_sha256": OPTIONAL_TEXT,
    },
    PlantEventAction.EPIAS_CONNECTED: EPIAS_CONNECTION_WITH_ORIGIN,
    PlantEventAction.EPIAS_DISCONNECTED: EPIAS_DISCONNECTION,
    PlantEventAction.CALIBRATION_REQUESTED: {"calibration_id": INTEGER},
    PlantEventAction.CALIBRATION_SCHEDULED: {
        "calibration_id": INTEGER,
        "observation_id_cutoff": INTEGER,
        "origin": TEXT,
    },
    PlantEventAction.CALIBRATION_COMPLETED: {
        "calibration_id": INTEGER,
        "status": TEXT,
        "reason": OPTIONAL_TEXT,
        "dataset_sha256": TEXT,
    },
    PlantEventAction.CALIBRATION_ACTIVATED: ACTIVATION,
    PlantEventAction.CALIBRATION_AUTOMATICALLY_ACTIVATED: ACTIVATION,
    PlantEventAction.CALIBRATION_RESET: ACTIVATION,
    PlantEventAction.CALIBRATION_AUTOMATION_ENABLED: AUTOMATION,
    PlantEventAction.CALIBRATION_AUTOMATION_DISABLED: AUTOMATION,
    PlantEventAction.CALIBRATION_AUTOMATIC_SKIPPED: {
        "calibration_id": OPTIONAL_INTEGER,
        "configuration_id": OPTIONAL_INTEGER,
        "reason": TEXT,
        "origin": TEXT,
        "enabled_by_id": OPTIONAL_INTEGER,
    },
    PlantEventAction.OUTAGE_HISTORY_RECHECKED: {"first_day": TEXT, "reason": TEXT},
    PlantEventAction.PLAN_LINK_STARTED: PLAN_LINK,
    PlantEventAction.PLAN_LINK_REVERIFIED: PLAN_LINK_REVERIFIED,
    PlantEventAction.PLAN_LINK_ENDED: PLAN_LINK,
    PlantEventAction.PLAN_LINK_REVOKED: PLAN_LINK,
    PlantEventAction.PLAN_BASIS_CONFIRMED: PLAN_BASIS,
    PlantEventAction.PLANT_CODE_PROPOSED: PLANT_CODE_PROPOSED,
    PlantEventAction.PLANT_CODE_PROPOSAL_WITHDRAWN: PLANT_CODE_PROPOSAL_WITHDRAWN,
    PlantEventAction.PLANT_CODE_CHANGED: PLANT_CODE_CHANGED,
    PlantEventAction.PLANT_CODE_REMOVED: PLANT_CODE_REMOVED,
    PlantEventAction.REGIME_CHANGED: {
        "revision": INTEGER,
        "operation": TEXT,
        "origin": TEXT,
        "row_count": INTEGER,
    },
    PlantEventAction.REGIME_EVIDENCE_RECORDED: {
        "evidence_id": INTEGER,
        "kind": TEXT,
        "reference": TEXT,
    },
    PlantEventAction.FORECAST_INTERVAL_CHANGED: {
        "previous_minutes": INTEGER,
        "forecast_interval_minutes": INTEGER,
    },
}

CONSOLE_PLANT_EVENT_DETAILS: Mapping[str, frozenset[str]] = {
    PlantEventAction.CAPACITY_CHANGED: frozenset(CAPACITY_DETAILS),
    PlantEventAction.SUBMISSION_SAVED: frozenset(SUBMISSION),
    PlantEventAction.CONFIGURATION_CREATED: frozenset(CHANGED_FIELDS),
    PlantEventAction.PLANT_RENAMED: frozenset({"old", "new"}),
    PlantEventAction.OBSERVATIONS_IMPORTED: frozenset({"configuration_id", "created", "ids"}),
    PlantEventAction.PRODUCTION_IMPORTED: frozenset(IMPORT_DETAILS) - {"file_name"},
    PlantEventAction.PRODUCTION_CHANGED: frozenset(
        {"origin", "configuration_id", "created_ids", "unchanged", "file_sha256"}
    ),
    PlantEventAction.EPIAS_CONNECTED: frozenset(EPIAS_CONNECTION_WITH_ORIGIN),
    PlantEventAction.EPIAS_DISCONNECTED: frozenset(EPIAS_DISCONNECTION),
    PlantEventAction.CALIBRATION_REQUESTED: frozenset({"calibration_id"}),
    PlantEventAction.CALIBRATION_SCHEDULED: frozenset(
        {"calibration_id", "observation_id_cutoff", "origin"}
    ),
    PlantEventAction.CALIBRATION_COMPLETED: frozenset(
        {"calibration_id", "status", "reason", "dataset_sha256"}
    ),
    PlantEventAction.CALIBRATION_ACTIVATED: frozenset(
        {"activation_id", "calibration_id", "configuration_id", "origin", "enabled_by_id"}
    ),
    PlantEventAction.CALIBRATION_AUTOMATICALLY_ACTIVATED: frozenset(
        {"activation_id", "calibration_id", "configuration_id", "origin", "enabled_by_id"}
    ),
    PlantEventAction.CALIBRATION_RESET: frozenset(
        {"activation_id", "calibration_id", "configuration_id", "origin", "enabled_by_id"}
    ),
    PlantEventAction.CALIBRATION_AUTOMATION_ENABLED: frozenset({"configuration_id", "cause"}),
    PlantEventAction.CALIBRATION_AUTOMATION_DISABLED: frozenset({"configuration_id", "cause"}),
    PlantEventAction.CALIBRATION_AUTOMATIC_SKIPPED: frozenset(
        {"calibration_id", "configuration_id", "reason", "origin", "enabled_by_id"}
    ),
    PlantEventAction.OUTAGE_HISTORY_RECHECKED: frozenset({"first_day", "reason"}),
    PlantEventAction.PLAN_LINK_STARTED: frozenset(PLAN_LINK),
    PlantEventAction.PLAN_LINK_REVERIFIED: frozenset(PLAN_LINK_REVERIFIED),
    PlantEventAction.PLAN_LINK_ENDED: frozenset(PLAN_LINK),
    PlantEventAction.PLAN_LINK_REVOKED: frozenset(PLAN_LINK),
    PlantEventAction.PLAN_BASIS_CONFIRMED: frozenset(PLAN_BASIS),
    PlantEventAction.PLANT_CODE_PROPOSED: frozenset(PLANT_CODE_PROPOSED),
    PlantEventAction.PLANT_CODE_PROPOSAL_WITHDRAWN: frozenset(PLANT_CODE_PROPOSAL_WITHDRAWN),
    PlantEventAction.PLANT_CODE_CHANGED: frozenset(PLANT_CODE_CHANGED),
    PlantEventAction.PLANT_CODE_REMOVED: frozenset(PLANT_CODE_REMOVED),
    PlantEventAction.REGIME_CHANGED: frozenset({"revision", "operation", "origin", "row_count"}),
    PlantEventAction.REGIME_EVIDENCE_RECORDED: frozenset({"evidence_id", "kind", "reference"}),
    PlantEventAction.FORECAST_INTERVAL_CHANGED: frozenset(
        {"previous_minutes", "forecast_interval_minutes"}
    ),
}


def record_plant_event(
    action: str,
    *,
    plant_id: int,
    actor: User | None,
    details: Mapping[str, object] | None = None,
) -> PlantEvent:
    return PlantEvent.objects.create(
        plant_id=plant_id,
        actor=actor,
        action=action,
        details=shaped("plant event", action, details or {}, PLANT_EVENT_DETAILS),
    )
