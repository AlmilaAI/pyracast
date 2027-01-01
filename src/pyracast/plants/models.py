import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Self

from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import (
    DateRangeField,
    DateTimeRangeField,
    RangeBoundary,
    RangeOperators,
)
from django.db import models
from django.db.models import F, Q
from django.utils.translation import gettext_lazy

from pyracast.db import (
    choices_check,
    field_sources_check,
    json_shape,
    lease_check,
    provenance_check,
)
from pyracast.eic import EIC_PATTERN
from pyracast.energy import ENERGY_MAX_MWH
from pyracast.plants.intervals import (
    DEFAULT_FORECAST_INTERVAL_MINUTES,
    FORECAST_INTERVAL_MINUTES,
)
from pyracast.regions.models import (
    NAME_MAX_LENGTH,
    active_region,
    approved_at_current_revision,
)


class MeasurementBasis(models.TextChoices):
    NET_EXPORT = "net_export", gettext_lazy("Energy delivered to the grid")
    AC_GENERATION = "ac_generation", gettext_lazy("Inverter output")


class MountingType(models.TextChoices):
    FIXED = "fixed", gettext_lazy("Fixed")
    TRACKING = "tracking", gettext_lazy("Single-axis tracker")
    DUAL_AXIS = "dual_axis", gettext_lazy("Dual-axis tracker")


class ArrayPlacement(models.TextChoices):
    GROUND = "ground", gettext_lazy("Ground")
    ROOF = "roof", gettext_lazy("Roof")


class MountKind(models.TextChoices):
    FIXED = "fixed", gettext_lazy("Fixed")
    SINGLE_AXIS = "single_axis", gettext_lazy("Single-axis tracker")
    DUAL_AXIS = "dual_axis", gettext_lazy("Dual-axis tracker")
    OTHER = "other", gettext_lazy("Other")


class ThermalClass(models.TextChoices):
    FREESTANDING = "freestanding", gettext_lazy("Freestanding")
    SEMI_INTEGRATED = "semi_integrated", gettext_lazy("Semi-integrated")
    INSULATED = "insulated", gettext_lazy("Insulated")


class StorageCoupling(models.TextChoices):
    AC = "ac", gettext_lazy("AC-coupled")
    DC = "dc", gettext_lazy("DC-coupled")


class ObservationQuality(models.TextChoices):
    VALID = "valid", "Valid"
    OUTAGE = "outage", "Outage"
    CURTAILED = "curtailed", "Curtailed"
    INVALID = "invalid", "Invalid"


class PanelWashing(models.TextChoices):
    ROBOT = "robot", gettext_lazy("Robot")
    TRACTOR = "tractor", gettext_lazy("Tractor")
    CREW = "crew", gettext_lazy("Crew")
    RAIN = "rain", gettext_lazy("Rain only")


class SnowClearing(models.TextChoices):
    MACHINE = "machine", gettext_lazy("Machine or robot")
    CREW = "crew", gettext_lazy("Crew")
    MELT = "melt", gettext_lazy("Natural melting or sliding only")
    TRACKER = "tracker", gettext_lazy("Trackers turned steep")


class PlantEventAction(models.TextChoices):
    CAPACITY_CHANGED = "capacity_changed", gettext_lazy("Capacity changed")
    SUBMISSION_SAVED = "submission_saved", gettext_lazy("Submission saved")
    CONFIGURATION_CREATED = (
        "configuration_created",
        gettext_lazy("Technical details revision created"),
    )
    PLANT_RENAMED = "plant_renamed", gettext_lazy("Plant renamed")
    OBSERVATIONS_IMPORTED = "observations_imported", gettext_lazy("Observations imported")
    PRODUCTION_IMPORTED = "production_imported", gettext_lazy("Production imported")
    PRODUCTION_CHANGED = "production_changed", gettext_lazy("Production changed")
    EPIAS_CONNECTED = "epias_connected", gettext_lazy("EPIAS connected")
    EPIAS_DISCONNECTED = "epias_disconnected", gettext_lazy("EPIAS disconnected")
    OUTAGE_HISTORY_RECHECKED = "outage_history_rechecked", gettext_lazy("Outage history rechecked")
    PLAN_LINK_STARTED = "plan_link_started", gettext_lazy("Plan link started")
    PLAN_LINK_REVERIFIED = "plan_link_reverified", gettext_lazy("Plan link checked again")
    PLAN_LINK_ENDED = "plan_link_ended", gettext_lazy("Plan link ended")
    PLAN_LINK_REVOKED = "plan_link_revoked", gettext_lazy("Plan link removed")
    PLAN_BASIS_CONFIRMED = (
        "plan_basis_confirmed",
        gettext_lazy("What the plan measures was confirmed"),
    )
    PLANT_CODE_PROPOSED = "plant_code_proposed", gettext_lazy("EIC code proposed")
    PLANT_CODE_PROPOSAL_WITHDRAWN = (
        "plant_code_proposal_withdrawn",
        gettext_lazy("EIC code proposal withdrawn"),
    )
    PLANT_CODE_CHANGED = "plant_code_changed", gettext_lazy("EIC code changed")
    PLANT_CODE_REMOVED = "plant_code_removed", gettext_lazy("EIC code removed")
    REGIME_CHANGED = "regime_changed", gettext_lazy("Licence and sales changed")
    REGIME_EVIDENCE_RECORDED = (
        "regime_evidence_recorded",
        gettext_lazy("Licence or connection evidence recorded"),
    )
    PANEL_CARE_CHANGED = "panel_care_changed", gettext_lazy("Panel care changed")
    FORECAST_INTERVAL_CHANGED = (
        "forecast_interval_changed",
        gettext_lazy("Forecast interval changed"),
    )


CONFIGURATION_PARAMETERS = (
    "measurement_basis",
    "production_start",
)
# PlantConfiguration fields a configuration event compares, in model field order.
COMPARED_CONFIGURATION_FIELDS = (
    "latitude",
    "longitude",
    "timezone",
    "production_start",
    "eic",
    "measurement_basis",
)


class TsTzRange(models.Func):
    function = "TSTZRANGE"
    output_field = DateTimeRangeField()


class DateRange(models.Func):
    function = "DATERANGE"
    output_field = DateRangeField()


def active_plant(path: str = "") -> Q:
    """Rows whose plant, reached through `path` (for example "plant__"), has its region outside
    the trash."""
    return active_region(f"{path}region__")


def eligible_update_plant(path: str = "") -> Q:
    return (
        active_plant(path)
        & approved_at_current_revision(f"{path}region__")
        & Q(**{f"{path}current_configuration__isnull": False})
    )


def plant_is_update_eligible(plant: Plant) -> bool:
    region = plant.region
    return (
        region.deleted_at is None
        and region.is_approved
        and plant.current_configuration_id is not None
    )


def wake_forecast_updates(region_id: int, now: datetime) -> None:
    Plant.objects.filter(
        region_id=region_id,
        forecast_updates_dirty_since__isnull=True,
        pk__in=MethodIssue.objects.filter(
            plant__region_id=region_id,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            mode="paid",
        ).values("plant_id"),
    ).update(forecast_updates_dirty_since=now)


class PlantQuerySet[M: Plant = Plant, Row = M](models.QuerySet[M, Row]):
    def active(self) -> Self:
        return self.filter(active_plant())


class Plant(models.Model):
    region = models.ForeignKey("regions.Region", on_delete=models.PROTECT)
    name = models.CharField(max_length=NAME_MAX_LENGTH)
    current_configuration = models.ForeignKey(
        "PlantConfiguration", null=True, on_delete=models.PROTECT, related_name="+"
    )
    # Advances with every change of the name or a declared value; a save names the revision
    # it edited, so a save from an older one is refused.
    parameters_revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    last_background_served_at = models.DateTimeField(null=True)
    # When the plant's open full stop is next compared with its readings, null without one.
    next_stop_check_at = models.DateTimeField(null=True, blank=True)
    # From which moment to look for stops, when to look, and when a message is queued for it.
    stops_unjudged_since = models.DateTimeField(null=True, blank=True)
    stop_judgement_due_at = models.DateTimeField(null=True, blank=True)
    stop_judgement_dispatched_at = models.DateTimeField(null=True, blank=True)
    # The first moment whose readings or capacity no judgement of stops has seen yet.
    stop_evidence_changed_since = models.DateTimeField(null=True, blank=True)
    panel_washing = models.CharField(max_length=12, choices=PanelWashing, null=True)
    snow_clearing = models.CharField(max_length=12, choices=SnowClearing, null=True)
    forecast_interval_minutes = models.SmallIntegerField(
        default=DEFAULT_FORECAST_INTERVAL_MINUTES,
        db_default=DEFAULT_FORECAST_INTERVAL_MINUTES,
    )
    forecast_updates_dirty_since = models.DateTimeField(null=True, blank=True)
    forecast_incident_revision_id = models.PositiveBigIntegerField(null=True, blank=True)
    forecast_update_progress = models.JSONField(null=True, blank=True)

    objects = PlantQuerySet.as_manager()

    class Meta:
        indexes = (
            models.Index(
                fields=("forecast_updates_dirty_since",),
                condition=Q(forecast_updates_dirty_since__isnull=False),
                name="plant_update_dirty_idx",
            ),
            models.Index(
                fields=("stop_judgement_due_at",),
                condition=Q(stop_judgement_due_at__isnull=False),
                name="plant_stop_judgement_idx",
            ),
        )
        constraints = (
            models.UniqueConstraint(fields=("id", "region"), name="%(class)s_id_region_uniq"),
            models.UniqueConstraint(fields=("region",), name="%(class)s_region_uniq"),
            choices_check("panel_washing", PanelWashing),
            choices_check("snow_clearing", SnowClearing),
            models.CheckConstraint(
                condition=Q(forecast_interval_minutes__in=FORECAST_INTERVAL_MINUTES),
                name="%(class)s_forecast_interval_chk",
            ),
            models.CheckConstraint(
                condition=Q(stops_unjudged_since__isnull=True, stop_judgement_due_at__isnull=True)
                | Q(stops_unjudged_since__isnull=False, stop_judgement_due_at__isnull=False),
                name="%(class)s_stop_judgement_chk",
            ),
        )

    def __str__(self) -> str:
        return self.name


class CapacityOrigin(models.TextChoices):
    WORKSPACE = "workspace"
    PLATFORM = "platform"
    SYSTEM = "system"


class PlantCapacity(models.Model):
    plant = models.ForeignKey(Plant, related_name="capacity_revisions", on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()
    recorded_at = models.DateTimeField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    origin = models.CharField(max_length=9, choices=CapacityOrigin)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("plant", "revision"), name="plantcapacity_revision_uniq"
            ),
            models.UniqueConstraint(fields=("id", "plant"), name="plantcapacity_id_plant_uniq"),
            models.CheckConstraint(condition=Q(revision__gt=0), name="plantcapacity_revision_chk"),
            choices_check("origin", CapacityOrigin),
        )


MOST_INVERTER_STATIONS = 100

ROW_PROVENANCE_FIELDS = (
    "dc_capacity_mw",
    "export_limit_mw",
    "inverter_capacity_mw",
    "inverter_station_count",
    "storage_present",
    "storage_power_mw",
    "storage_energy_mwh",
    "storage_coupling",
    "storage_charges_from_grid",
    "storage_in_licence",
    "storage_in_market_unit",
    "other_generation_present",
    "other_generation_kind",
    "other_generation_power_mw",
    "other_generation_in_licence",
    "other_generation_in_market_unit",
)
ARRAY_PROVENANCE_FIELDS = (
    "dc_share",
    "placement",
    "mount",
    "tilt",
    "azimuth",
    "axis_azimuth",
    "gcr",
    "max_angle",
    "backtrack",
    "other_description",
    "bifacial",
    "bifaciality",
    "gamma_pdc",
    "thermal_class",
)
STATION_PROVENANCE_FIELDS = (
    "name",
    "ac_capacity_mw",
    "inverter_make",
)


class PlantCapacityRow(models.Model):
    capacity = models.ForeignKey(PlantCapacity, related_name="rows", on_delete=models.PROTECT)
    entry = models.PositiveIntegerField()
    first_day = models.DateField()
    export_limit_mw = models.FloatField(null=True)
    dc_capacity_mw = models.FloatField()
    inverter_station_count = models.PositiveSmallIntegerField(null=True)
    inverter_capacity_mw = models.FloatField(null=True)
    storage_present = models.BooleanField(null=True)
    storage_power_mw = models.FloatField(null=True)
    storage_energy_mwh = models.FloatField(null=True)
    storage_coupling = models.CharField(max_length=10, choices=StorageCoupling, null=True)
    storage_charges_from_grid = models.BooleanField(null=True)
    storage_in_licence = models.BooleanField(null=True)
    storage_in_market_unit = models.BooleanField(null=True)
    other_generation_present = models.BooleanField(null=True)
    other_generation_kind = models.CharField(max_length=120, blank=True, default="")
    other_generation_power_mw = models.FloatField(null=True)
    other_generation_in_licence = models.BooleanField(null=True)
    other_generation_in_market_unit = models.BooleanField(null=True)
    provenance = models.JSONField(default=dict)

    class Meta:
        ordering = ("first_day",)
        constraints = (
            models.UniqueConstraint(
                fields=("capacity", "entry"), name="plantcapacityrow_entry_uniq"
            ),
            models.UniqueConstraint(
                fields=("capacity", "first_day"), name="plantcapacityrow_day_uniq"
            ),
            models.CheckConstraint(condition=Q(entry__gt=0), name="plantcapacityrow_entry_chk"),
            models.CheckConstraint(
                condition=Q(dc_capacity_mw__gt=0, dc_capacity_mw__lt=float("inf")),
                name="plantcapacityrow_dc_capacity_mw_chk",
            ),
            models.CheckConstraint(
                condition=Q(export_limit_mw__isnull=True)
                | Q(export_limit_mw__gte=0, export_limit_mw__lt=float("inf")),
                name="plantcapacityrow_export_limit_mw_chk",
            ),
            models.CheckConstraint(
                condition=Q(inverter_station_count__isnull=True)
                | Q(
                    inverter_station_count__gte=1,
                    inverter_station_count__lte=MOST_INVERTER_STATIONS,
                ),
                name="plantcapacityrow_inverter_station_count_chk",
            ),
            models.CheckConstraint(
                condition=Q(inverter_capacity_mw__isnull=True)
                | Q(inverter_capacity_mw__gt=0, inverter_capacity_mw__lt=float("inf")),
                name="plantcapacityrow_inverter_capacity_mw_chk",
            ),
            models.CheckConstraint(
                condition=Q(storage_power_mw__isnull=True)
                | Q(storage_power_mw__gt=0, storage_power_mw__lt=float("inf")),
                name="plantcapacityrow_storage_power_mw_chk",
            ),
            models.CheckConstraint(
                condition=Q(storage_energy_mwh__isnull=True)
                | Q(storage_energy_mwh__gt=0, storage_energy_mwh__lt=float("inf")),
                name="plantcapacityrow_storage_energy_mwh_chk",
            ),
            choices_check("storage_coupling", StorageCoupling),
            models.CheckConstraint(
                condition=Q(storage_present__isnull=False, storage_present=True)
                | Q(
                    storage_power_mw__isnull=True,
                    storage_energy_mwh__isnull=True,
                    storage_coupling__isnull=True,
                    storage_charges_from_grid__isnull=True,
                    storage_in_licence__isnull=True,
                    storage_in_market_unit__isnull=True,
                ),
                name="plantcapacityrow_storage_details_chk",
            ),
            models.CheckConstraint(
                condition=Q(other_generation_power_mw__isnull=True)
                | Q(other_generation_power_mw__gt=0, other_generation_power_mw__lt=float("inf")),
                name="plantcapacityrow_other_generation_power_mw_chk",
            ),
            models.CheckConstraint(
                condition=Q(other_generation_present__isnull=False, other_generation_present=True)
                | Q(
                    other_generation_kind="",
                    other_generation_power_mw__isnull=True,
                    other_generation_in_licence__isnull=True,
                    other_generation_in_market_unit__isnull=True,
                ),
                name="plantcapacityrow_other_generation_details_chk",
            ),
            provenance_check(ROW_PROVENANCE_FIELDS),
        )


class PlantCapacityArray(models.Model):
    row = models.ForeignKey(PlantCapacityRow, related_name="arrays", on_delete=models.PROTECT)
    position = models.PositiveSmallIntegerField()
    dc_share = models.DecimalField(max_digits=7, decimal_places=6)
    placement = models.CharField(max_length=10, choices=ArrayPlacement)
    mount = models.CharField(max_length=20, choices=MountKind)
    tilt = models.FloatField(null=True)
    azimuth = models.FloatField(null=True)
    axis_azimuth = models.FloatField(null=True)
    gcr = models.FloatField(null=True)
    max_angle = models.FloatField(null=True)
    backtrack = models.BooleanField(null=True)
    other_description = models.CharField(max_length=300, blank=True, default="")
    bifacial = models.BooleanField(null=True)
    bifaciality = models.FloatField(null=True)
    # Engineering judgment: [-0.01, 0) /K spans crystalline silicon and thin-film PV modules.
    gamma_pdc = models.FloatField(null=True)
    thermal_class = models.CharField(max_length=20, choices=ThermalClass, null=True)
    provenance = models.JSONField(default=dict)

    class Meta:
        ordering = ("position",)
        constraints = (
            models.UniqueConstraint(
                fields=("row", "position"), name="plantcapacityarray_position_uniq"
            ),
            models.CheckConstraint(
                condition=Q(position__gte=1), name="plantcapacityarray_position_chk"
            ),
            models.CheckConstraint(
                condition=Q(dc_share__gt=Decimal("0"), dc_share__lte=Decimal("1")),
                name="plantcapacityarray_dc_share_chk",
            ),
            choices_check("placement", ArrayPlacement),
            choices_check("mount", MountKind),
            choices_check("thermal_class", ThermalClass),
            models.CheckConstraint(
                condition=Q(
                    mount=MountKind.FIXED,
                    tilt__isnull=False,
                    tilt__gte=0,
                    tilt__lte=90,
                    azimuth__isnull=False,
                    azimuth__gte=0,
                    azimuth__lt=360,
                    axis_azimuth__isnull=True,
                    gcr__isnull=True,
                    max_angle__isnull=True,
                    backtrack__isnull=True,
                    other_description="",
                )
                | Q(
                    mount=MountKind.SINGLE_AXIS,
                    tilt__isnull=True,
                    azimuth__isnull=True,
                    axis_azimuth__isnull=False,
                    axis_azimuth__gte=0,
                    axis_azimuth__lt=360,
                    gcr__isnull=False,
                    gcr__gt=0,
                    gcr__lte=1,
                    max_angle__isnull=False,
                    max_angle__gt=0,
                    max_angle__lte=90,
                    backtrack__isnull=False,
                    other_description="",
                )
                | Q(
                    mount=MountKind.DUAL_AXIS,
                    tilt__isnull=True,
                    azimuth__isnull=True,
                    axis_azimuth__isnull=True,
                    gcr__isnull=True,
                    max_angle__isnull=True,
                    backtrack__isnull=True,
                    other_description="",
                )
                | (
                    Q(
                        mount=MountKind.OTHER,
                        tilt__isnull=True,
                        azimuth__isnull=True,
                        axis_azimuth__isnull=True,
                        gcr__isnull=True,
                        max_angle__isnull=True,
                        backtrack__isnull=True,
                    )
                    & ~Q(other_description__regex=r"^\s*$")
                ),
                name="plantcapacityarray_mount_fields_chk",
            ),
            models.CheckConstraint(
                condition=Q(bifaciality__isnull=True)
                | Q(
                    bifacial__isnull=False,
                    bifacial=True,
                    bifaciality__gt=0,
                    bifaciality__lte=1,
                ),
                name="plantcapacityarray_bifaciality_chk",
            ),
            models.CheckConstraint(
                condition=Q(gamma_pdc__isnull=True) | Q(gamma_pdc__gte=-0.01, gamma_pdc__lt=0),
                name="plantcapacityarray_gamma_pdc_chk",
            ),
            provenance_check(ARRAY_PROVENANCE_FIELDS),
        )


class PlantCapacityStation(models.Model):
    row = models.ForeignKey(PlantCapacityRow, related_name="stations", on_delete=models.PROTECT)
    number = models.PositiveSmallIntegerField()
    name = models.CharField(max_length=120, blank=True, default="")
    ac_capacity_mw = models.FloatField(null=True)
    inverter_make = models.CharField(max_length=120, blank=True, default="")
    provenance = models.JSONField(default=dict)

    class Meta:
        ordering = ("number",)
        constraints = (
            models.UniqueConstraint(
                fields=("row", "number"), name="plantcapacitystation_number_uniq"
            ),
            models.CheckConstraint(
                condition=Q(number__gte=1, number__lte=MOST_INVERTER_STATIONS),
                name="plantcapacitystation_number_chk",
            ),
            models.CheckConstraint(
                condition=Q(ac_capacity_mw__isnull=True)
                | Q(ac_capacity_mw__gt=0, ac_capacity_mw__lt=float("inf")),
                name="plantcapacitystation_ac_capacity_mw_chk",
            ),
            provenance_check(STATION_PROVENANCE_FIELDS),
        )


class PlantSubmission(models.Model):
    plant = models.OneToOneField(Plant, on_delete=models.CASCADE, related_name="submission")
    measurement_basis = models.CharField(
        max_length=20, choices=MeasurementBasis, default=MeasurementBasis.NET_EXPORT
    )
    production_start = models.DateField(gettext_lazy("Production start date"))
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    # The configuration current when the submission was saved. The submission awaits
    # approval while it is still the plant's current one (none before a first approval).
    base_configuration = models.ForeignKey(
        "PlantConfiguration", null=True, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = (choices_check("measurement_basis", MeasurementBasis),)


class PlantConfiguration(models.Model):
    plant = models.ForeignKey(Plant, on_delete=models.PROTECT, related_name="configurations")
    region = models.ForeignKey("regions.Region", on_delete=models.PROTECT)
    revision = models.PositiveIntegerField(gettext_lazy("Technical details revision"))
    region_revision = models.PositiveIntegerField(gettext_lazy("Location revision"))
    latitude = models.FloatField(gettext_lazy("Latitude"))
    longitude = models.FloatField(gettext_lazy("Longitude"))
    timezone = models.CharField(gettext_lazy("Time zone"), max_length=100)
    production_start = models.DateField(gettext_lazy("Production start date"))
    # System-written record: the code this configuration's figures are measured under.
    eic = models.CharField(gettext_lazy("EIC code"), max_length=16, blank=True)
    code_run = models.PositiveIntegerField(default=0)
    measurement_basis = models.CharField(
        gettext_lazy("Meter point"),
        max_length=20,
        choices=MeasurementBasis,
        default=MeasurementBasis.NET_EXPORT,
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = gettext_lazy("technical details")
        verbose_name_plural = gettext_lazy("technical details")
        constraints = (
            models.UniqueConstraint(
                fields=("plant", "revision"), name="%(class)s_plant_revision_uniq"
            ),
            models.UniqueConstraint(fields=("id", "plant"), name="%(class)s_id_plant_uniq"),
            models.CheckConstraint(condition=Q(revision__gte=1), name="%(class)s_revision_chk"),
            models.CheckConstraint(
                condition=Q(latitude__gte=-90, latitude__lte=90), name="%(class)s_latitude_chk"
            ),
            models.CheckConstraint(
                condition=Q(longitude__gte=-180, longitude__lte=180), name="%(class)s_longitude_chk"
            ),
            choices_check("measurement_basis", MeasurementBasis),
            models.CheckConstraint(
                condition=Q(code_run=0) | ~Q(eic=""),
                name="%(class)s_code_run_chk",
            ),
        )

    def __str__(self) -> str:
        return f"Plant {self.plant_id} revision {self.revision}"


class ProductionImportUnit(models.TextChoices):
    MWH = "MWh", "MWh"
    KWH = "kWh", "kWh"
    KW = "kW", "kW"
    MW = "MW", "MW"


class ProductionImport(models.Model):
    plant = models.ForeignKey(Plant, on_delete=models.PROTECT, related_name="production_imports")
    import_key = models.UUIDField()
    file_sha256 = models.CharField(max_length=64)
    file_name = models.CharField(max_length=255)
    unit = models.CharField(max_length=8, choices=ProductionImportUnit)
    interval_minutes = models.PositiveSmallIntegerField(null=True, blank=True)
    measurement_basis = models.CharField(max_length=20, choices=MeasurementBasis)
    imported_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("id", "plant", "measurement_basis"),
                name="%(class)s_id_plant_basis_uniq",
            ),
            models.UniqueConstraint(fields=("id", "plant"), name="%(class)s_id_plant_uniq"),
            models.UniqueConstraint(
                fields=("plant", "import_key"),
                name="%(class)s_plant_key_uniq",
            ),
            choices_check("unit", ProductionImportUnit),
            choices_check("measurement_basis", MeasurementBasis),
            models.CheckConstraint(
                condition=Q(interval_minutes__isnull=True) | Q(interval_minutes__in=(15, 30, 60)),
                name="%(class)s_interval_minutes_chk",
            ),
            models.CheckConstraint(
                condition=Q(file_sha256__regex=r"^[0-9a-f]{64}$"),
                name="%(class)s_file_sha256_chk",
            ),
            models.CheckConstraint(
                condition=~Q(file_name__regex=r"^\s*$"),
                name="%(class)s_file_name_chk",
            ),
        )

    def __str__(self) -> str:
        return f"Import {self.file_name} for plant {self.plant_id}"


class ProductionImportJobStatus(models.TextChoices):
    UPLOADED = "uploaded"
    ANALYSING = "analysing"
    REVIEW = "review"
    QUEUED = "queued"
    WRITING = "writing"
    SUCCEEDED = "succeeded"
    STOPPED = "stopped"
    REFUSED = "refused"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class ProductionImportFormat(models.TextChoices):
    CSV = "csv"
    XLSX = "xlsx"


class ProductionImportStopReason(models.TextChoices):
    BASIS_CHANGED = "basis_changed"
    CODE_RUN_CHANGED = "code_run_changed"
    CONFIGURATION_CHANGED = "configuration_changed"
    CAPACITY_CHANGED = "capacity_changed"
    REVISIONS_CHANGED = "revisions_changed"
    FILE_REFUSED = "file_refused"
    NO_VALID_ROWS = "no_valid_rows"
    ATTEMPTS_EXHAUSTED = "attempts_exhausted"
    CANCELLED = "cancelled"
    TRASHED = "trashed"
    EXPIRED = "expired"


OPEN_IMPORT_STATUSES = (
    ProductionImportJobStatus.UPLOADED,
    ProductionImportJobStatus.ANALYSING,
    ProductionImportJobStatus.REVIEW,
    ProductionImportJobStatus.QUEUED,
    ProductionImportJobStatus.WRITING,
)
CONFIRMED_IMPORT_STATUSES = (ProductionImportJobStatus.QUEUED, ProductionImportJobStatus.WRITING)
LEASED_IMPORT_STATUSES = (ProductionImportJobStatus.ANALYSING, ProductionImportJobStatus.WRITING)
TERMINAL_IMPORT_STATUSES = (
    ProductionImportJobStatus.SUCCEEDED,
    ProductionImportJobStatus.STOPPED,
    ProductionImportJobStatus.REFUSED,
    ProductionImportJobStatus.CANCELLED,
    ProductionImportJobStatus.EXPIRED,
)


class ProductionImportJob(models.Model):
    plant = models.ForeignKey(Plant, on_delete=models.PROTECT)
    # Empty while the file was only read by the details a plant declared before its approval.
    configuration = models.ForeignKey(
        PlantConfiguration, on_delete=models.PROTECT, null=True, blank=True
    )
    production_import = models.ForeignKey(
        ProductionImport, on_delete=models.PROTECT, null=True, blank=True, related_name="jobs"
    )
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    import_key = models.UUIDField(default=uuid.uuid4)
    measurement_basis = models.CharField(max_length=20, choices=MeasurementBasis)
    code_run = models.PositiveIntegerField()
    capacity_revision = models.PositiveIntegerField()
    status = models.CharField(
        max_length=16, choices=ProductionImportJobStatus, default=ProductionImportJobStatus.UPLOADED
    )
    file_name = models.CharField(max_length=255)
    file_sha256 = models.CharField(max_length=64)
    file_size = models.PositiveIntegerField()
    file_format = models.CharField(max_length=4, choices=ProductionImportFormat)
    file_bytes = models.BinaryField(null=True, blank=True)
    file_unit = models.CharField(max_length=8, choices=ProductionImportUnit, blank=True, default="")
    interval_minutes = models.PositiveSmallIntegerField(null=True, blank=True)
    answers = models.JSONField(default=dict)
    sensors_only = models.BooleanField(default=False, db_default=False)
    review_version = models.PositiveIntegerField(default=1)
    review = models.JSONField(default=dict)
    refused_csv_gz = models.BinaryField(null=True, blank=True)
    progress = models.JSONField(default=dict)
    day_cursor = models.DateField(null=True, blank=True)
    cutoff_at = models.DateTimeField()
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_observation_id = models.PositiveBigIntegerField(null=True, blank=True)
    stop_reason = models.CharField(
        max_length=32, choices=ProductionImportStopReason, blank=True, default=""
    )
    lease_token = models.UUIDField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    fenced_token = models.UUIDField(null=True, blank=True)
    fenced_until = models.DateTimeField(null=True, blank=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    available_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    failures = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    confirmed_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = (
            models.Index(fields=("status", "available_at"), name="%(class)s_avail_idx"),
            models.Index(fields=("plant", "-created_at"), name="%(class)s_plant_idx"),
        )
        constraints = (
            choices_check("status", ProductionImportJobStatus),
            choices_check("file_format", ProductionImportFormat),
            choices_check("file_unit", ProductionImportUnit, blank=True),
            choices_check("measurement_basis", MeasurementBasis),
            choices_check("stop_reason", ProductionImportStopReason, blank=True),
            lease_check(LEASED_IMPORT_STATUSES),
            models.CheckConstraint(
                condition=Q(configuration__isnull=False)
                | ~Q(
                    status__in=(
                        ProductionImportJobStatus.WRITING,
                        ProductionImportJobStatus.SUCCEEDED,
                    )
                ),
                name="%(class)s_conf_chk",
            ),
            models.CheckConstraint(
                condition=Q(fenced_token__isnull=True, fenced_until__isnull=True)
                | Q(fenced_token__isnull=False, fenced_until__isnull=False),
                name="%(class)s_fence_chk",
            ),
            models.CheckConstraint(
                condition=Q(reviewed_at__isnull=True, reviewed_observation_id__isnull=True)
                | Q(reviewed_at__isnull=False, reviewed_observation_id__isnull=False),
                name="%(class)s_rsnap_chk",
            ),
            models.CheckConstraint(
                condition=~Q(status__in=TERMINAL_IMPORT_STATUSES) | Q(file_bytes__isnull=True),
                name="%(class)s_bytes_chk",
            ),
            models.CheckConstraint(
                condition=Q(status__in=TERMINAL_IMPORT_STATUSES, finished_at__isnull=False)
                | Q(status__in=OPEN_IMPORT_STATUSES, finished_at__isnull=True),
                name="%(class)s_done_chk",
            ),
            models.CheckConstraint(
                condition=Q(file_sha256__regex=r"^[0-9a-f]{64}$"), name="%(class)s_sha_chk"
            ),
            models.CheckConstraint(
                condition=Q(interval_minutes__isnull=True) | Q(interval_minutes__in=(15, 30, 60)),
                name="%(class)s_intv_chk",
            ),
            models.CheckConstraint(
                condition=Q(file_size__range=(1, 7340032)), name="%(class)s_size_chk"
            ),
            models.CheckConstraint(condition=Q(review_version__gte=1), name="%(class)s_rver_chk"),
            models.UniqueConstraint(
                fields=("plant",),
                condition=Q(status__in=OPEN_IMPORT_STATUSES),
                name="%(class)s_open_uniq",
            ),
            models.UniqueConstraint(
                fields=("plant", "import_key"), name="%(class)s_plant_key_uniq"
            ),
        )

    def __str__(self) -> str:
        return f"Production import {self.pk} for plant {self.plant_id}"


class ProductionObservation(models.Model):
    plant = models.ForeignKey(Plant, on_delete=models.PROTECT)
    configuration = models.ForeignKey(PlantConfiguration, on_delete=models.PROTECT)
    code_run = models.PositiveIntegerField(default=0)
    measurement_basis = models.CharField(max_length=20, choices=MeasurementBasis)
    production_import = models.ForeignKey(
        ProductionImport,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="observations",
    )
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    energy_mwh = models.DecimalField(max_digits=15, decimal_places=6)
    quality = models.CharField(
        max_length=20, choices=ObservationQuality, default=ObservationQuality.VALID
    )
    source = models.CharField(max_length=200)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    supersedes = models.OneToOneField(
        "self", null=True, on_delete=models.RESTRICT, related_name="replacement"
    )
    is_current = models.BooleanField(default=True)
    is_reverted = models.BooleanField(default=False)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("plant", "code_run", "measurement_basis", "starts_at", "ends_at"),
                condition=Q(is_current=True),
                name="%(class)s_plant_run_basis_interval_uniq",
            ),
            models.CheckConstraint(
                condition=Q(ends_at=F("starts_at") + timedelta(minutes=15))
                | Q(ends_at=F("starts_at") + timedelta(minutes=30))
                | Q(ends_at=F("starts_at") + timedelta(minutes=60)),
                name="%(class)s_ends_at_chk",
            ),
            models.CheckConstraint(
                condition=Q(energy_mwh__gte=0, energy_mwh__lt=ENERGY_MAX_MWH),
                name="%(class)s_energy_mwh_chk",
            ),
            choices_check("quality", ObservationQuality),
            choices_check("measurement_basis", MeasurementBasis),
            ExclusionConstraint(
                name="%(class)s_plant_interval_excl",
                condition=Q(is_current=True, is_reverted=False),
                expressions=(
                    ("plant", RangeOperators.EQUAL),
                    ("code_run", RangeOperators.EQUAL),
                    ("measurement_basis", RangeOperators.EQUAL),
                    (TsTzRange("starts_at", "ends_at", RangeBoundary()), RangeOperators.OVERLAPS),
                ),
            ),
            models.CheckConstraint(
                condition=Q(is_reverted=False) | Q(supersedes__isnull=False),
                name="%(class)s_is_reverted_chk",
            ),
        )

    def __str__(self) -> str:
        return f"Plant {self.plant_id} from {self.starts_at.isoformat()}"


class SensorQuantity(models.TextChoices):
    LIGHT = "light"
    PANEL_TEMPERATURE = "panel_temperature"


class LightPlane(models.TextChoices):
    PANEL = "panel"
    HORIZONTAL = "horizontal"
    UNKNOWN = "unknown"


class SensorMark(models.TextChoices):
    IMPOSSIBLE = "impossible"
    FROZEN = "frozen"
    NIGHT_OFFSET = "night_offset"
    JUMP = "jump"


class PlantSensorReading(models.Model):
    # The unique constraint leads with the plant, so the key needs no index of its own.
    plant = models.ForeignKey(Plant, on_delete=models.PROTECT, db_index=False)
    production_import = models.ForeignKey(
        ProductionImport, on_delete=models.PROTECT, related_name="sensor_readings"
    )
    quantity = models.CharField(max_length=20, choices=SensorQuantity)
    plane = models.CharField(max_length=10, choices=LightPlane, blank=True, default="")
    starts_at = models.DateTimeField()
    interval_minutes = models.PositiveSmallIntegerField()
    value = models.FloatField(db_comment="Light in W/m²; panel temperature in °C.")
    mark = models.CharField(max_length=12, choices=SensorMark, blank=True, default="")

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("plant", "quantity", "starts_at"),
                name="%(class)s_plant_quantity_start_uniq",
            ),
            models.CheckConstraint(
                condition=Q(interval_minutes__in=(15, 30, 60)), name="%(class)s_interval_chk"
            ),
            choices_check("quantity", SensorQuantity),
            choices_check("plane", LightPlane, blank=True),
            choices_check("mark", SensorMark, blank=True),
            models.CheckConstraint(
                condition=(Q(quantity=SensorQuantity.LIGHT) & ~Q(plane=""))
                | (Q(quantity=SensorQuantity.PANEL_TEMPERATURE) & Q(plane="")),
                name="%(class)s_light_plane_chk",
            ),
        )

    def __str__(self) -> str:
        return f"{self.quantity} at plant {self.plant_id} from {self.starts_at.isoformat()}"


class ProductionPlanSource(models.TextChoices):
    COMPANY = "company", "Company plan"


class PlantProductionPlan(models.Model):
    plant = models.ForeignKey(Plant, on_delete=models.PROTECT)
    target_date = models.DateField()
    decision_at = models.DateTimeField()
    measurement_basis = models.CharField(max_length=16, choices=MeasurementBasis)
    source = models.CharField(max_length=16, choices=ProductionPlanSource)
    source_version = models.CharField(max_length=120)
    recorded_at = models.DateTimeField(auto_now_add=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("plant", "target_date", "decision_at"),
                name="plantproductionplan_decision_uniq",
            ),
            choices_check("measurement_basis", MeasurementBasis),
            choices_check("source", ProductionPlanSource),
        )


class PlantProductionPlanHour(models.Model):
    plan = models.ForeignKey(PlantProductionPlan, on_delete=models.PROTECT)
    starts_at = models.DateTimeField()
    energy_mwh = models.DecimalField(max_digits=15, decimal_places=6)
    shortfall_cost_per_mwh = models.DecimalField(max_digits=15, decimal_places=6, null=True)
    surplus_cost_per_mwh = models.DecimalField(max_digits=15, decimal_places=6, null=True)
    currency = models.CharField(max_length=3, null=True)
    cost_recorded_at = models.DateTimeField(null=True)
    cost_recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("plan", "starts_at"), name="plantproductionplanhour_plan_start_uniq"
            ),
            models.CheckConstraint(
                condition=Q(energy_mwh__gte=0, energy_mwh__lt=Decimal("1e9")),
                name="plantproductionplanhour_energy_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    shortfall_cost_per_mwh__isnull=True,
                    surplus_cost_per_mwh__isnull=True,
                    currency__isnull=True,
                    cost_recorded_at__isnull=True,
                    cost_recorded_by__isnull=True,
                )
                | Q(
                    shortfall_cost_per_mwh__isnull=False,
                    shortfall_cost_per_mwh__lt=Decimal("1e9"),
                    surplus_cost_per_mwh__isnull=False,
                    surplus_cost_per_mwh__lt=Decimal("1e9"),
                    currency__isnull=False,
                    currency__regex=r"^[A-Z]{3}$",
                    cost_recorded_at__isnull=False,
                ),
                name="plantproductionplanhour_costs_chk",
            ),
        )


class MethodIssueOrigin(models.TextChoices):
    LIVE = "live", "Live"
    RETROSPECTIVE = "retrospective", "Retrospective"
    SHADOW = "shadow", gettext_lazy("Shadow")


class MethodIssueStatus(models.TextChoices):
    ISSUED = "issued", "Issued"
    TOO_FEW_MEMBERS = "too_few_members", "Too few members"
    SHORT_METER_HISTORY = "short_meter_history", "Short meter history"
    SHORT_ANALOG_HISTORY = "short_analog_history", "Short analog history"
    MISSING_HOURS = "missing_hours", "Missing hours"
    NO_CONFIGURATION = "no_configuration", "No configuration"
    UNSUPPORTED_MOUNTING = "unsupported_mounting", "Unsupported mounting"
    UNDECLARED_ARRAY_DIRECTION = "undeclared_array_direction", "Array direction not declared"
    UNSUPPORTED_EXPORT_LIMIT = "unsupported_export_limit", "Unsupported export limit"
    MISSING_INVERTER_CAPACITY = "missing_inverter_capacity", "Inverter capacity not known"
    UNSUPPORTED_SITE_EQUIPMENT = "unsupported_site_equipment", "Unsupported site equipment"
    FACTS_INCOMPLETE = "facts_incomplete", "Incomplete plant facts"
    METHOD_ERROR = "method_error", "Method error"
    ATTEMPTS_EXHAUSTED = "attempts_exhausted", "Attempts exhausted"


class MethodFactsOrigin(models.TextChoices):
    PERSON = "person", "Person"
    SYSTEM = "system", "System"


class ImpactMailStatus(models.TextChoices):
    SENT = "sent"
    PENDING = "pending"
    NONE = "none"


class ImpactUsageKind(models.TextChoices):
    TARGET = "target_weather"
    HISTORY = "history_weather"
    FACTS = "facts_source"
    MULTIPLE = "multiple"


class WithdrawalIssueImpact(models.Model):
    withdrawal = models.ForeignKey(
        "hosted_weather.HostedRunWithdrawal", on_delete=models.PROTECT, related_name="issue_impacts"
    )
    plant = models.ForeignKey(Plant, on_delete=models.PROTECT, related_name="withdrawal_impacts")
    # An explicit replacement can remove the original issue, never its audit record.
    recorded_issue_id = models.BigIntegerField()
    issue_origin = models.CharField(max_length=13, choices=MethodIssueOrigin)
    target_date = models.DateField()
    slot_at = models.DateTimeField()
    mail_status = models.CharField(max_length=8, choices=ImpactMailStatus)
    usage_kind = models.CharField(max_length=16, choices=ImpactUsageKind)

    class Meta:
        constraints = (
            choices_check("issue_origin", MethodIssueOrigin),
            choices_check("mail_status", ImpactMailStatus),
            choices_check("usage_kind", ImpactUsageKind),
            models.CheckConstraint(
                condition=Q(recorded_issue_id__gt=0), name="withdrawalissueimpact_issue_chk"
            ),
            models.UniqueConstraint(
                fields=("withdrawal", "recorded_issue_id"),
                name="withdrawalissueimpact_withdrawal_issue_uniq",
            ),
        )


class PastDaysStart(models.Model):
    """The latest row holds for all plants, the ones before it are its history."""

    first_day = models.DateField()
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    recorded_at = models.DateTimeField()


class PlantMethodFacts(models.Model):
    site_location_change = models.ForeignKey(
        "regions.RegionLocationChangeRequest",
        null=True,
        on_delete=models.PROTECT,
        related_name="method_facts",
    )
    effective_from = models.DateTimeField(null=True)
    reassessed_for_withdrawal = models.ForeignKey(
        "hosted_weather.HostedRunWithdrawal",
        null=True,
        on_delete=models.PROTECT,
        related_name="reassessed_facts",
    )
    plant = models.ForeignKey(Plant, on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()
    altitude_m = models.FloatField()
    latitude = models.FloatField()
    longitude = models.FloatField()
    history_from = models.DateField()
    recorded_at = models.DateTimeField()
    origin = models.CharField(
        max_length=6,
        choices=MethodFactsOrigin,
        default=MethodFactsOrigin.PERSON,
        db_default=MethodFactsOrigin.PERSON,
    )
    source_run = models.ForeignKey("hosted_weather.HostedRun", null=True, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)
    reason = models.TextField(blank=True, default="")

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("plant", "revision"), name="plantmethodfacts_revision_uniq"
            ),
            models.UniqueConstraint(fields=("id", "plant"), name="plantmethodfacts_id_plant_uniq"),
            choices_check("origin", MethodFactsOrigin),
            models.CheckConstraint(
                condition=Q(reassessed_for_withdrawal__isnull=True, effective_from__isnull=True)
                | (
                    Q(
                        reassessed_for_withdrawal__isnull=False,
                        effective_from__isnull=False,
                        origin=MethodFactsOrigin.SYSTEM,
                    )
                    & ~Q(source_run=F("reassessed_for_withdrawal"))
                ),
                name="plantmethodfacts_withdrawal_scope_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    origin=MethodFactsOrigin.SYSTEM,
                    source_run__isnull=False,
                    actor__isnull=True,
                    reason="",
                )
                | (
                    Q(
                        origin=MethodFactsOrigin.PERSON,
                        source_run__isnull=True,
                        actor__isnull=False,
                    )
                    & ~Q(reason__regex=r"^\s*$")
                ),
                name="plantmethodfacts_source_chk",
            ),
        )


class PlantFactsValidity(models.Model):
    plant = models.ForeignKey(Plant, on_delete=models.PROTECT)
    facts = models.ForeignKey(PlantMethodFacts, on_delete=models.PROTECT, related_name="validities")
    source_run = models.ForeignKey("hosted_weather.HostedRun", on_delete=models.PROTECT)
    withdrawal = models.ForeignKey("hosted_weather.HostedRunWithdrawal", on_delete=models.PROTECT)
    confirmed_at = models.DateTimeField()

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("facts", "withdrawal"), name="plantfactsvalidity_facts_withdrawal_uniq"
            ),
            models.CheckConstraint(
                condition=~Q(source_run=F("withdrawal")), name="plantfactsvalidity_distinct_run_chk"
            ),
        )


class MethodIssueQuerySet[M: MethodIssue = MethodIssue, Row = M](models.QuerySet[M, Row]):
    def customer_visible(self) -> Self:
        return self.filter(origin__in=(MethodIssueOrigin.LIVE, MethodIssueOrigin.RETROSPECTIVE))

    def replaceable(self) -> Self:
        """What a later calculation of a day may take away. What was issued live cannot be made
        again and stays."""
        return self.exclude(origin=MethodIssueOrigin.LIVE)


# In the diagnostics of an issue: the versions that failed for its day before the one that made it.
FAILED_VERSIONS = "failed_versions"
# In the diagnostics of an issue that a version made with its base alone.
CORRECTION = "correction"
# In the diagnostics of a live issue: the version it stands in for, which may still answer later.
RESERVE_FOR = "reserve_for"


class MethodIssue(models.Model):
    capacity = models.ForeignKey(PlantCapacity, on_delete=models.PROTECT)
    plant = models.ForeignKey(Plant, on_delete=models.PROTECT)
    configuration = models.ForeignKey(PlantConfiguration, null=True, on_delete=models.PROTECT)
    facts = models.ForeignKey(PlantMethodFacts, on_delete=models.PROTECT)
    # Without a list in the database, so that a new version needs no migration.
    version = models.CharField(max_length=30)
    slot_at = models.DateTimeField()
    reference_at = models.DateTimeField()
    target_date = models.DateField()
    cutoff_at = models.DateTimeField()
    issued_at = models.DateTimeField()
    mode = models.CharField(max_length=4, choices=(("paid", "Paid"), ("free", "Free")))
    origin = models.CharField(
        max_length=13, choices=MethodIssueOrigin, default=MethodIssueOrigin.LIVE
    )
    status = models.CharField(max_length=30, choices=MethodIssueStatus)
    payloads = models.JSONField(null=True)
    outage_scenarios = models.JSONField(null=True)
    steps = models.JSONField(null=True)
    stages = models.JSONField(
        null=True,
        db_comment="Hourly mean MW at each step of an issued day. Null when unrecorded.",
    )
    inputs = models.JSONField(default=dict)
    diagnostics = models.JSONField(default=dict)

    objects = MethodIssueQuerySet.as_manager()

    class Meta:
        indexes = (
            models.Index(fields=("plant", "-id"), name="methodissue_observed_idx"),
            models.Index(fields=("plant", "reference_at"), name="methodissue_reference_idx"),
        )
        constraints = (
            models.UniqueConstraint(fields=("id", "plant"), name="methodissue_id_plant_uniq"),
            models.CheckConstraint(
                condition=Q(reference_at__lte=F("slot_at")), name="methodissue_reference_chk"
            ),
            models.UniqueConstraint(
                fields=("plant", "slot_at", "target_date"),
                condition=Q(origin__in=(MethodIssueOrigin.LIVE, MethodIssueOrigin.RETROSPECTIVE)),
                name="methodissue_slot_day_uniq",
            ),
            models.UniqueConstraint(
                fields=("plant", "slot_at", "target_date"),
                condition=Q(origin=MethodIssueOrigin.SHADOW),
                name="methodissue_shadow_slot_day_uniq",
            ),
            choices_check("status", MethodIssueStatus),
            models.CheckConstraint(
                condition=Q(mode__in=["paid", "free"]), name="methodissue_mode_chk"
            ),
            models.CheckConstraint(
                condition=Q(issued_at__gte=F("slot_at")), name="methodissue_issued_at_chk"
            ),
            models.CheckConstraint(
                condition=Q(
                    status=MethodIssueStatus.ISSUED,
                    configuration__isnull=False,
                    payloads__isnull=False,
                    outage_scenarios__isnull=False,
                    steps__isnull=False,
                )
                | (
                    ~Q(status=MethodIssueStatus.ISSUED)
                    & Q(payloads__isnull=True, outage_scenarios__isnull=True, steps__isnull=True)
                ),
                name="methodissue_payload_chk",
            ),
            models.CheckConstraint(
                condition=Q(stages__isnull=True)
                | (Q(status=MethodIssueStatus.ISSUED) & json_shape("stages", "object")),
                name="methodissue_stages_chk",
            ),
            choices_check("origin", MethodIssueOrigin),
            models.CheckConstraint(
                condition=Q(origin__in=(MethodIssueOrigin.LIVE, MethodIssueOrigin.SHADOW))
                | Q(status=MethodIssueStatus.ISSUED, issued_at__gte=F("cutoff_at")),
                name="methodissue_retrospective_chk",
            ),
        )

    def __str__(self) -> str:
        return f"Forecast issue {self.pk} of plant {self.plant_id}: {self.status}"


class IssueVersionReason(models.TextChoices):
    OUTAGE_RECORD = "outage_record", "Outage record"
    CAPACITY_RECORD = "capacity_record", "Capacity record"


class ForecastUpdateRefusalReason(models.TextChoices):
    HISTORY_START_CHANGED = "history_start_changed", "History start changed"
    LAYOUT_INCOMPATIBLE = "layout_incompatible", "Layout incompatible"
    WEATHER_WITHDRAWN = "weather_withdrawn", "Weather withdrawn"
    WEATHER_MISSING = "weather_missing", "Weather missing"
    INPUTS_MISMATCHED = "inputs_mismatched", "Inputs mismatched"
    INSUFFICIENT_HISTORY = "insufficient_history", "Insufficient history"
    METHOD_ERROR = "method_error", "Method error"


class ForecastUpdateLane(models.TextChoices):
    FORWARD = "forward", "Forward"
    BACKGROUND = "background", "Background"


class ForecastUpdateCallScope(models.TextChoices):
    TODAY = "today", "Today"
    AHEAD = "ahead", "Ahead"


class ForecastUpdateStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    RUNNING = "running", "Running"
    RETRY = "retry", "Retry"
    REFUSED = "refused", "Refused"
    FAILED = "failed", "Failed"


class MethodIssueVersion(models.Model):
    issue = models.ForeignKey(MethodIssue, on_delete=models.PROTECT, related_name="versions")
    plant = models.ForeignKey(Plant, on_delete=models.PROTECT, related_name="method_issue_versions")
    capacity = models.ForeignKey(PlantCapacity, on_delete=models.PROTECT)
    version_number = models.PositiveIntegerField()
    call_fingerprint = models.CharField(max_length=64)
    day_fingerprint = models.CharField(max_length=64)
    incident_revision_ids = models.JSONField(default=list)
    reason = models.CharField(max_length=20, choices=IssueVersionReason)
    calculated_at = models.DateTimeField()
    committed_at = models.DateTimeField()
    inputs = models.JSONField(default=dict)
    diagnostics = models.JSONField(default=dict)
    payloads = models.JSONField()
    steps = models.JSONField()
    stages = models.JSONField(null=True)

    class Meta:
        indexes = (
            models.Index(fields=("plant", "-id"), name="methodissueversion_obs_idx"),
            models.Index(
                fields=("plant", "issue", "-version_number"),
                name="methodissueversion_latest_idx",
            ),
        )
        constraints = (
            models.UniqueConstraint(
                fields=("issue", "version_number"),
                name="methodissueversion_issue_version_uniq",
            ),
            models.CheckConstraint(
                condition=Q(version_number__gte=1),
                name="methodissueversion_version_chk",
            ),
            models.CheckConstraint(
                condition=Q(committed_at__gte=F("calculated_at")),
                name="methodissueversion_committed_at_chk",
            ),
            models.CheckConstraint(
                condition=Q(call_fingerprint__regex=r"^[0-9a-f]{64}$"),
                name="methodissueversion_call_fp_chk",
            ),
            models.CheckConstraint(
                condition=Q(day_fingerprint__regex=r"^[0-9a-f]{64}$"),
                name="methodissueversion_day_fp_chk",
            ),
            models.CheckConstraint(
                condition=json_shape("incident_revision_ids", "array"),
                name="methodissueversion_incidents_chk",
            ),
            models.CheckConstraint(
                condition=json_shape("payloads", "object"),
                name="methodissueversion_payloads_chk",
            ),
            models.CheckConstraint(
                condition=json_shape("steps", "array"),
                name="methodissueversion_steps_chk",
            ),
            models.CheckConstraint(
                condition=Q(stages__isnull=True) | json_shape("stages", "object"),
                name="methodissueversion_stages_chk",
            ),
            choices_check("reason", IssueVersionReason),
        )

    def __str__(self) -> str:
        return f"Forecast version {self.version_number} of issue {self.issue_id}"


class MethodIssueRefusal(models.Model):
    issue = models.ForeignKey(MethodIssue, on_delete=models.PROTECT, related_name="refusals")
    plant = models.ForeignKey(Plant, on_delete=models.PROTECT, related_name="method_issue_refusals")
    call_fingerprint = models.CharField(max_length=64)
    day_fingerprint = models.CharField(max_length=64)
    reason = models.CharField(max_length=32, choices=ForecastUpdateRefusalReason)
    detail = models.CharField(max_length=200, blank=True, default="")
    recorded_at = models.DateTimeField()

    class Meta:
        indexes = (
            models.Index(fields=("plant", "-id"), name="methodissuerefusal_obs_idx"),
            models.Index(
                fields=("plant", "issue", "-recorded_at"),
                name="methodissuerefusal_latest_idx",
            ),
        )
        constraints = (
            models.UniqueConstraint(
                fields=("issue", "call_fingerprint", "day_fingerprint"),
                name="methodissuerefusal_issue_call_day_fp_uniq",
            ),
            models.CheckConstraint(
                condition=Q(call_fingerprint__regex=r"^[0-9a-f]{64}$"),
                name="methodissuerefusal_call_fp_chk",
            ),
            models.CheckConstraint(
                condition=Q(day_fingerprint__regex=r"^[0-9a-f]{64}$"),
                name="methodissuerefusal_day_fp_chk",
            ),
            choices_check("reason", ForecastUpdateRefusalReason),
        )

    def __str__(self) -> str:
        return f"Forecast update refusal {self.pk} of issue {self.issue_id}: {self.reason}"


class ForecastUpdateState(models.Model):
    plant = models.ForeignKey(
        Plant, on_delete=models.PROTECT, related_name="forecast_update_states"
    )
    reference_at = models.DateTimeField()
    slot_at = models.DateTimeField()
    call_scope = models.CharField(max_length=10, choices=ForecastUpdateCallScope)
    lane = models.CharField(max_length=16, choices=ForecastUpdateLane)
    priority_band = models.PositiveSmallIntegerField()
    focus_date = models.DateField()
    directly_covered = models.BooleanField(default=True)
    automatic_candidate = models.BooleanField(default=True)
    target_call_fingerprint = models.CharField(max_length=64)
    target_issues = models.JSONField(default=list)
    due_since = models.DateTimeField()
    status = models.CharField(
        max_length=16,
        choices=ForecastUpdateStatus,
        default=ForecastUpdateStatus.PENDING,
    )
    available_at = models.DateTimeField()
    dispatched_at = models.DateTimeField(null=True, blank=True)
    lease_token = models.UUIDField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=200, blank=True, default="")
    settled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = (
            models.Index(
                fields=(
                    "lane",
                    "status",
                    "priority_band",
                    "-directly_covered",
                    "-focus_date",
                    "due_since",
                    "id",
                ),
                name="forecastupdatestate_due_idx",
            ),
            models.Index(
                fields=("plant", "status"),
                name="forecastupdatestate_ps_idx",
            ),
        )
        constraints = (
            models.UniqueConstraint(
                fields=("plant", "reference_at", "slot_at", "call_scope"),
                name="forecastupdatestate_call_uniq",
            ),
            choices_check("call_scope", ForecastUpdateCallScope),
            choices_check("lane", ForecastUpdateLane),
            choices_check("status", ForecastUpdateStatus),
            lease_check((ForecastUpdateStatus.RUNNING,)),
            models.CheckConstraint(
                condition=Q(priority_band__lte=2),
                name="forecastupdatestate_priority_chk",
            ),
            models.CheckConstraint(
                condition=Q(reference_at__lte=F("slot_at")),
                name="forecastupdatestate_reference_chk",
            ),
            models.CheckConstraint(
                condition=Q(target_call_fingerprint__regex=r"^[0-9a-f]{64}$"),
                name="forecastupdatestate_call_fp_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    status__in=(ForecastUpdateStatus.REFUSED, ForecastUpdateStatus.FAILED),
                    settled_at__isnull=False,
                )
                | Q(
                    status__in=(
                        ForecastUpdateStatus.PENDING,
                        ForecastUpdateStatus.RUNNING,
                        ForecastUpdateStatus.RETRY,
                    ),
                    settled_at__isnull=True,
                ),
                name="forecastupdatestate_settled_chk",
            ),
        )

    def __str__(self) -> str:
        return (
            f"Forecast update {self.pk} of plant {self.plant_id} ({self.call_scope}): {self.status}"
        )


class PlantEvent(models.Model):
    plant = models.ForeignKey(Plant, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=50, choices=PlantEventAction)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = (choices_check("action", PlantEventAction),)

    def __str__(self) -> str:
        return f"{self.action} on plant {self.plant_id}"


class RegimeOrigin(models.TextChoices):
    WORKSPACE = "workspace", gettext_lazy("Workspace")
    PLATFORM = "platform", gettext_lazy("Platform")


class ValueSource(models.TextChoices):
    DECLARED = "declared", gettext_lazy("Declared")
    DERIVED = "derived", gettext_lazy("Derived")
    ASSUMED = "assumed", gettext_lazy("Assumed")


class LicenceKind(models.TextChoices):
    LICENSED = "licensed", gettext_lazy("Licensed")
    UNLICENSED = "unlicensed", gettext_lazy("Unlicensed")


class SellerKind(models.TextChoices):
    SELF = "self", gettext_lazy("The plant's own company")
    INCUMBENT_SUPPLIER = "incumbent_supplier", gettext_lazy("Incumbent supplier")
    AGGREGATOR = "aggregator", gettext_lazy("Aggregator")
    NONE = "none", gettext_lazy("Nobody — all used on site")
    OTHER = "other", gettext_lazy("Other")


class SchemeKind(models.TextChoices):
    MARKET = "market", gettext_lazy("Market")
    YEKDEM = "yekdem", gettext_lazy("YEKDEM")
    YEKA = "yeka", gettext_lazy("YEKA")
    UNLICENSED_PURCHASE = "unlicensed_purchase", gettext_lazy("Unlicensed surplus purchase")
    OTHER = "other", gettext_lazy("Other")


class SupportPriceUnit(models.TextChoices):
    US_CENT_KWH = "us_cent_kwh", gettext_lazy("US cents/kWh")
    TL_MWH = "tl_mwh", gettext_lazy("TL/MWh")


class GridLevel(models.TextChoices):
    TRANSMISSION = "transmission", gettext_lazy("Transmission")
    DISTRIBUTION = "distribution", gettext_lazy("Distribution")


class RegimeEvidenceKind(models.TextChoices):
    EPDK_LICENCE = "epdk_licence", gettext_lazy("EPDK generation licence")
    CALL_LETTER_OR_CONNECTION = (
        "call_letter_or_connection",
        gettext_lazy("Call letter or connection agreement"),
    )
    SYSTEM_USAGE_AGREEMENT = "system_usage_agreement", gettext_lazy("System usage agreement")
    EPIAS_RECORD = "epias_record", gettext_lazy("EPİAŞ registration record")
    SUPPORT_PRICE = "support_price", gettext_lazy("Source of the support price")
    OTHER = "other", gettext_lazy("Other")


REGIME_ROW_SOURCE_FIELDS = (
    "licence_kind",
    "licence_power_mwe",
    "connection_power_mw",
    "seller",
    "seller_other",
    "scheme",
    "scheme_ends_on",
    "support_price",
    "purchase_start",
    "grid_level",
    "feeds_consumer_at_connection_point",
)


class PlantRegime(models.Model):
    plant = models.ForeignKey(Plant, related_name="regime_revisions", on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()
    recorded_at = models.DateTimeField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    origin = models.CharField(max_length=9, choices=RegimeOrigin)

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=("plant", "revision"), name="plantregime_revision_uniq"),
            models.UniqueConstraint(fields=("id", "plant"), name="plantregime_id_plant_uniq"),
            models.CheckConstraint(condition=Q(revision__gt=0), name="plantregime_revision_chk"),
            choices_check("origin", RegimeOrigin),
        )


class PlantRegimeRow(models.Model):
    regime = models.ForeignKey(PlantRegime, related_name="rows", on_delete=models.PROTECT)
    plant = models.ForeignKey(Plant, on_delete=models.PROTECT)
    entry = models.PositiveIntegerField()
    first_day = models.DateField()
    licence_kind = models.CharField(max_length=12, choices=LicenceKind)
    licence_power_mwe = models.FloatField(null=True)
    connection_power_mw = models.FloatField(null=True)
    seller = models.CharField(max_length=20, choices=SellerKind)
    seller_other = models.CharField(max_length=200, null=True)
    scheme = models.CharField(max_length=24, choices=SchemeKind, null=True)
    scheme_ends_on = models.DateField(null=True)
    # What the plant is paid, domestic parts included, in the unit beside it; empty is not known.
    support_price = models.DecimalField(max_digits=12, decimal_places=6, null=True)
    support_price_unit = models.CharField(max_length=12, choices=SupportPriceUnit, null=True)
    purchase_start = models.DateField(null=True)
    grid_level = models.CharField(max_length=16, choices=GridLevel, null=True)
    feeds_consumer_at_connection_point = models.BooleanField(null=True)
    field_sources = models.JSONField(default=dict)

    class Meta:
        ordering = ("first_day",)
        constraints = (
            models.UniqueConstraint(fields=("regime", "entry"), name="plantregimerow_entry_uniq"),
            models.UniqueConstraint(fields=("regime", "first_day"), name="plantregimerow_day_uniq"),
            models.CheckConstraint(condition=Q(entry__gt=0), name="plantregimerow_entry_chk"),
            choices_check("licence_kind", LicenceKind),
            choices_check("seller", SellerKind),
            choices_check("scheme", SchemeKind),
            choices_check("grid_level", GridLevel),
            models.CheckConstraint(
                condition=Q(licence_power_mwe__isnull=True)
                | Q(licence_power_mwe__gt=0, licence_power_mwe__lt=float("inf")),
                name="plantregimerow_licence_mwe_chk",
            ),
            models.CheckConstraint(
                condition=Q(connection_power_mw__isnull=True)
                | Q(connection_power_mw__gte=0, connection_power_mw__lt=float("inf")),
                name="plantregimerow_connection_mw_chk",
            ),
            models.CheckConstraint(
                condition=(
                    Q(licence_kind=LicenceKind.LICENSED)
                    & Q(seller__in=[SellerKind.SELF, SellerKind.AGGREGATOR, SellerKind.OTHER])
                )
                | (
                    Q(licence_kind=LicenceKind.UNLICENSED)
                    & Q(
                        seller__in=[
                            SellerKind.INCUMBENT_SUPPLIER,
                            SellerKind.AGGREGATOR,
                            SellerKind.NONE,
                            SellerKind.OTHER,
                        ]
                    )
                ),
                name="plantregimerow_seller_licence_chk",
            ),
            models.CheckConstraint(
                condition=Q(scheme__isnull=True)
                | (
                    Q(licence_kind=LicenceKind.LICENSED)
                    & Q(
                        scheme__in=[
                            SchemeKind.MARKET,
                            SchemeKind.YEKDEM,
                            SchemeKind.YEKA,
                            SchemeKind.OTHER,
                        ]
                    )
                )
                | (
                    Q(licence_kind=LicenceKind.UNLICENSED)
                    & Q(
                        scheme__in=[
                            SchemeKind.UNLICENSED_PURCHASE,
                            SchemeKind.OTHER,
                        ]
                    )
                ),
                name="plantregimerow_scheme_licence_chk",
            ),
            models.CheckConstraint(
                condition=Q(licence_kind=LicenceKind.LICENSED) | Q(licence_power_mwe__isnull=True),
                name="plantregimerow_unlicensed_power_chk",
            ),
            models.CheckConstraint(
                condition=Q(licence_kind=LicenceKind.UNLICENSED) | Q(purchase_start__isnull=True),
                name="plantregimerow_licensed_dates_chk",
            ),
            models.CheckConstraint(
                condition=Q(licence_kind=LicenceKind.UNLICENSED)
                | Q(feeds_consumer_at_connection_point__isnull=True),
                name="plantregimerow_feeds_consumer_chk",
            ),
            models.CheckConstraint(
                condition=Q(seller=SellerKind.OTHER) | Q(seller_other__isnull=True),
                name="plantregimerow_seller_other_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    scheme__isnull=False,
                    scheme__in=[SchemeKind.YEKDEM, SchemeKind.YEKA, SchemeKind.OTHER],
                )
                | Q(scheme_ends_on__isnull=True),
                name="plantregimerow_scheme_details_chk",
            ),
            choices_check("support_price_unit", SupportPriceUnit),
            models.CheckConstraint(
                condition=Q(
                    support_price__isnull=True,
                    support_price_unit__isnull=True,
                    field_sources__support_price__isnull=True,
                )
                | Q(
                    support_price__isnull=False,
                    # Also refuses NaN, which PostgreSQL holds above every number.
                    support_price__gt=0,
                    support_price__lt=1_000_000,
                    support_price_unit__isnull=False,
                    field_sources__support_price__isnull=False,
                    licence_kind=LicenceKind.LICENSED,
                    scheme__isnull=False,
                    scheme__in=[SchemeKind.YEKDEM, SchemeKind.YEKA],
                ),
                name="plantregimerow_support_price_chk",
            ),
            models.CheckConstraint(
                condition=Q(seller_other__isnull=True) | ~Q(seller_other__regex=r"^\s*$"),
                name="plantregimerow_nonblank_text_chk",
            ),
            field_sources_check(REGIME_ROW_SOURCE_FIELDS),
        )


class PlantRegimeEvidence(models.Model):
    plant = models.ForeignKey(Plant, related_name="regime_evidence", on_delete=models.PROTECT)
    kind = models.CharField(max_length=32, choices=RegimeEvidenceKind)
    reference = models.CharField(max_length=120)
    note = models.CharField(max_length=500, blank=True, default="")
    checked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    checked_at = models.DateTimeField()

    class Meta:
        indexes = (
            models.Index(fields=("plant", "checked_at"), name="plantregimeevidence_plant_idx"),
        )
        constraints = (
            choices_check("kind", RegimeEvidenceKind),
            models.CheckConstraint(
                condition=~Q(reference__regex=r"^\s*$"), name="plantregimeevidence_reference_chk"
            ),
        )


class FiledPlanKind(models.TextChoices):
    FIRST_KGUP = "first_kgup", "First KGÜP"


class FiledPlanAction(models.TextChoices):
    COPIED_FORECAST = "copied_forecast", "Copied forecast confirmed"
    ENTERED_VALUES = "entered_values", "Entered values confirmed"
    RETRACTED = "retracted", "Confirmation retracted"


class FiledPlanConfirmation(models.Model):
    plant = models.ForeignKey(
        Plant, on_delete=models.PROTECT, related_name="filed_plan_confirmations"
    )
    configuration = models.ForeignKey(
        PlantConfiguration, on_delete=models.PROTECT, related_name="+"
    )
    target_date = models.DateField()
    filing_kind = models.CharField(
        max_length=16, choices=FiledPlanKind, default=FiledPlanKind.FIRST_KGUP
    )
    revision = models.PositiveIntegerField()
    supersedes = models.OneToOneField(
        "self", null=True, on_delete=models.RESTRICT, related_name="superseded_by"
    )
    action = models.CharField(max_length=20, choices=FiledPlanAction)
    measurement_basis = models.CharField(max_length=16, choices=MeasurementBasis)
    plant_eic = models.CharField(max_length=16, blank=True, default="")
    declared_filed_at = models.DateTimeField(null=True)
    recorded_at = models.DateTimeField()
    available_at = models.DateTimeField(null=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    hour_count = models.PositiveSmallIntegerField()
    content_sha256 = models.CharField(max_length=64, blank=True, default="")
    method_issue = models.ForeignKey(
        MethodIssue, null=True, on_delete=models.PROTECT, related_name="filed_plan_confirmations"
    )
    method_issue_version = models.ForeignKey(
        MethodIssueVersion,
        null=True,
        on_delete=models.PROTECT,
        related_name="filed_plan_confirmations",
    )
    incident_revision_ids = models.JSONField(default=list)
    figure_stamp = models.CharField(max_length=16, blank=True, default="")
    copied_from_trial = models.BooleanField(default=False)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("id", "plant"), name="filedplanconfirmation_id_plant_uniq"
            ),
            models.UniqueConstraint(
                fields=("plant", "target_date", "filing_kind", "revision"),
                name="filedplanconfirmation_rev_uniq",
            ),
            models.CheckConstraint(
                condition=Q(revision=1, supersedes__isnull=True)
                | Q(revision__gt=1, supersedes__isnull=False),
                name="filedplanconfirmation_chain_chk",
            ),
            models.CheckConstraint(
                condition=Q(available_at__isnull=True) | Q(available_at__gte=F("recorded_at")),
                name="filedplanconfirmation_avail_chk",
            ),
            models.CheckConstraint(
                condition=Q(declared_filed_at__isnull=True)
                | (
                    ~Q(action=FiledPlanAction.RETRACTED)
                    & Q(declared_filed_at__lte=F("recorded_at"))
                ),
                name="filedplanconfirmation_filed_at_chk",
            ),
            models.CheckConstraint(
                condition=Q(plant_eic="") | Q(plant_eic__regex=rf"^{EIC_PATTERN}$"),
                name="filedplanconfirmation_eic_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    action=FiledPlanAction.RETRACTED,
                    hour_count=0,
                    content_sha256="",
                    method_issue__isnull=True,
                    method_issue_version__isnull=True,
                    incident_revision_ids=[],
                    figure_stamp="",
                    copied_from_trial=False,
                )
                | (
                    ~Q(action=FiledPlanAction.RETRACTED)
                    & Q(hour_count__in=(23, 24, 25), content_sha256__regex=r"^[0-9a-f]{64}$")
                ),
                name="filedplanconfirmation_shape_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    action=FiledPlanAction.COPIED_FORECAST, figure_stamp__regex=r"^([0-9a-f]{16})?$"
                )
                | (
                    ~Q(action=FiledPlanAction.COPIED_FORECAST)
                    & Q(
                        method_issue__isnull=True,
                        method_issue_version__isnull=True,
                        incident_revision_ids=[],
                        figure_stamp="",
                        copied_from_trial=False,
                    )
                ),
                name="filedplanconfirmation_provenance_chk",
            ),
            models.CheckConstraint(
                condition=Q(method_issue_version__isnull=True) | Q(method_issue__isnull=False),
                name="filedplanconfirmation_ver_issue_chk",
            ),
            models.CheckConstraint(
                condition=json_shape("incident_revision_ids", "array"),
                name="filedplanconfirmation_incidents_chk",
            ),
            choices_check("filing_kind", FiledPlanKind),
            choices_check("action", FiledPlanAction),
            choices_check("measurement_basis", MeasurementBasis),
        )
        indexes = (
            models.Index(
                fields=("plant", "id"),
                condition=Q(available_at__isnull=True),
                name="filedplanconfirmation_wait_idx",
            ),
        )


class FiledPlanConfirmationHour(models.Model):
    confirmation = models.ForeignKey(
        FiledPlanConfirmation, on_delete=models.PROTECT, related_name="hours"
    )
    starts_at = models.DateTimeField()
    energy_mwh = models.DecimalField(max_digits=15, decimal_places=6)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("confirmation", "starts_at"), name="filedplanconfirmationhour_start_uniq"
            ),
            models.CheckConstraint(
                condition=Q(energy_mwh__gte=0, energy_mwh__lt=ENERGY_MAX_MWH),
                name="filedplanconfirmationhour_energy_chk",
            ),
        )
