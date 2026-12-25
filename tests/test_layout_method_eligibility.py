from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.urls import reverse

from pyracast.method_forecasts import operator
from pyracast.method_forecasts.retrospective import computable_period
from pyracast.method_forecasts.runtime import refusal
from pyracast.method_forecasts.weather_history_eligibility import history_site
from pyracast.method_forecasts.weather_history_reconcile import _served_candidates
from pyracast.plants.capacity import current_capacity
from pyracast.plants.models import MethodIssueStatus
from tests.support.api import verified_admin
from tests.support.delivery_health import health_count
from tests.support.domain import NOW
from tests.support.method_issues import enroll, neutral_plant

pytestmark = pytest.mark.django_db(transaction=True)

CHECK_AT = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)


def _declare(
    admin_client: Any,
    region_id: int,
    entry: int,
    revision: int,
    *,
    export_limit_mode: str = "value",
    export_limit_mw: str = "70",
    storage_present: str = "no",
    other_generation_present: str = "no",
    arrays: list[dict[str, str]],
) -> None:
    url = reverse("admin:workspace_plant_layout", args=(region_id, entry))
    data: dict[str, str] = {
        "expected_revision": str(revision),
        "export_limit_mode": export_limit_mode,
        "export_limit_mw": export_limit_mw,
        "inverter_capacity_mw": "",
        "storage_present": storage_present,
        "other_generation_present": other_generation_present,
        "arrays-TOTAL_FORMS": str(len(arrays)),
        "arrays-INITIAL_FORMS": str(len(arrays)),
        "arrays-MIN_NUM_FORMS": "1",
        "arrays-MAX_NUM_FORMS": "100",
        "stations-TOTAL_FORMS": "0",
        "stations-INITIAL_FORMS": "0",
        "stations-MIN_NUM_FORMS": "0",
        "stations-MAX_NUM_FORMS": "100",
        "form_action": "save",
    }
    for index, array in enumerate(arrays):
        for key, value in array.items():
            data[f"arrays-{index}-{key}"] = value
    response = admin_client.post(url, data)
    assert response.status_code == 302, response.content


def _open_blend_v2_array() -> dict[str, str]:
    return {
        "dc_share": "1",
        "placement": "ground",
        "mount": "single_axis",
        "axis_azimuth": "180",
        "gcr": "0.45",
        "max_angle": "55",
        "backtrack": "yes",
        "gamma_pdc": "-0.0035",
        "thermal_class": "freestanding",
    }


def test_single_predicate_governs_all_undated_method_readers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served_fn = getattr(operator, "method_served_at_approved_location", None)
    assert served_fn is not None

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=CHECK_AT - timedelta(minutes=20), with_feed=False)
    admin_client, _ = verified_admin()

    # Baseline assumed OPEN_BLEND_V2_TRACKER plant is served by all 6 undated readers.
    cap = current_capacity(plant.pk)
    assert refusal(plant.current_configuration, cap, facts, system.region, CHECK_AT.date()) is None
    assert computable_period(plant, CHECK_AT) is not None
    assert served_fn(plant, system.region) is True
    assert history_site(plant, CHECK_AT) is not None
    assert plant.pk in _served_candidates([plant.pk])
    review_ok = admin_client.get(f"/admin/plants/{system.region.pk}/").content.decode()
    assert "not yet available" not in review_ok.lower()

    served_layouts: list[tuple[str, list[dict[str, str]]]] = [
        (
            "fixed",
            [
                {
                    "dc_share": "1",
                    "placement": "ground",
                    "mount": "fixed",
                    "tilt": "30",
                    "azimuth": "180",
                }
            ],
        ),
        (
            "multi_array",
            [
                {
                    "dc_share": "0.5",
                    "placement": "roof",
                    "mount": "fixed",
                    "tilt": "20",
                    "azimuth": "90",
                },
                {
                    "dc_share": "0.5",
                    "placement": "roof",
                    "mount": "fixed",
                    "tilt": "20",
                    "azimuth": "270",
                },
            ],
        ),
        (
            "custom_single_axis",
            [{**_open_blend_v2_array(), "gcr": "0.4"}],
        ),
    ]
    for label, arrays in served_layouts:
        cap = current_capacity(plant.pk)
        first_entry = cap.rows.order_by("first_day").first()
        assert first_entry is not None
        _declare(admin_client, system.region.pk, first_entry.entry, cap.revision, arrays=arrays)
        updated_cap = current_capacity(plant.pk)
        assert (
            refusal(plant.current_configuration, updated_cap, facts, system.region, CHECK_AT.date())
            is None
        ), label
        assert computable_period(plant, CHECK_AT) is not None, label
        assert served_fn(plant, system.region) is True, label
        assert history_site(plant, CHECK_AT) is not None, label
        assert plant.pk in _served_candidates([plant.pk]), label

    unserved_layouts: list[tuple[str, list[dict[str, str]]]] = [
        (
            "dual_axis",
            [{"dc_share": "1", "placement": "ground", "mount": "dual_axis"}],
        ),
        (
            "other",
            [
                {
                    "dc_share": "1",
                    "placement": "ground",
                    "mount": "other",
                    "other_description": "Seasonal manual tilt.",
                }
            ],
        ),
    ]
    for label, arrays in unserved_layouts:
        cap = current_capacity(plant.pk)
        first_entry = cap.rows.order_by("first_day").first()
        assert first_entry is not None
        _declare(admin_client, system.region.pk, first_entry.entry, cap.revision, arrays=arrays)
        updated_cap = current_capacity(plant.pk)
        assert (
            refusal(plant.current_configuration, updated_cap, facts, system.region, CHECK_AT.date())
            == MethodIssueStatus.UNSUPPORTED_MOUNTING
        ), label
        assert computable_period(plant, CHECK_AT) is None, label
        assert served_fn(plant, system.region) is False, label
        assert history_site(plant, CHECK_AT) is None, label
        assert history_site(plant, CHECK_AT, approval=plant.current_configuration) is None, label
        assert plant.pk not in _served_candidates([plant.pk]), label


def test_zero_and_unknown_export_limit_refused_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "unsupported_export_limit" in MethodIssueStatus.values
    served_fn = getattr(operator, "method_served_at_approved_location", None)
    assert served_fn is not None

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=CHECK_AT - timedelta(minutes=20), with_feed=False)
    admin_client, _ = verified_admin()

    for mode in ("zero", "unknown"):
        cap = current_capacity(plant.pk)
        first_entry = cap.rows.order_by("first_day").first()
        assert first_entry is not None
        _declare(
            admin_client,
            system.region.pk,
            first_entry.entry,
            cap.revision,
            export_limit_mode=mode,
            export_limit_mw="",
            arrays=[_open_blend_v2_array()],
        )
        updated_cap = current_capacity(plant.pk)
        assert (
            refusal(plant.current_configuration, updated_cap, facts, system.region, CHECK_AT.date())
            == "unsupported_export_limit"
        )
        assert computable_period(plant, CHECK_AT) is None
        assert served_fn(plant, system.region) is False
        assert history_site(plant, CHECK_AT) is None
        assert plant.pk not in _served_candidates([plant.pk])
        listing = admin_client.get("/admin/plants/?issue=plants_not_forecast_yet").content.decode()
        assert (
            "Export limit is zero." if mode == "zero" else "Export limit is not known."
        ) in listing


def test_storage_and_other_generation_refused_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "unsupported_site_equipment" in MethodIssueStatus.values
    served_fn = getattr(operator, "method_served_at_approved_location", None)
    assert served_fn is not None

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=CHECK_AT - timedelta(minutes=20), with_feed=False)
    admin_client, _ = verified_admin()

    # Migrated/newly-onboarded None presence stays served.
    cap = current_capacity(plant.pk)
    assert refusal(plant.current_configuration, cap, facts, system.region, CHECK_AT.date()) is None

    # Explicit False for both stays served.
    first_entry = cap.rows.order_by("first_day").first()
    assert first_entry is not None
    _declare(
        admin_client,
        system.region.pk,
        first_entry.entry,
        cap.revision,
        storage_present="no",
        other_generation_present="no",
        arrays=[_open_blend_v2_array()],
    )
    assert (
        refusal(
            plant.current_configuration,
            current_capacity(plant.pk),
            facts,
            system.region,
            CHECK_AT.date(),
        )
        is None
    )

    # Storage present or other generation present is refused by name and listed.
    for storage, other_gen, expected_reason in (
        ("yes", "no", "Storage is behind the measured meter."),
        ("no", "yes", "Other generation shares the net-export meter."),
    ):
        cap = current_capacity(plant.pk)
        first_entry = cap.rows.order_by("first_day").first()
        assert first_entry is not None
        _declare(
            admin_client,
            system.region.pk,
            first_entry.entry,
            cap.revision,
            storage_present=storage,
            other_generation_present=other_gen,
            arrays=[_open_blend_v2_array()],
        )
        updated_cap = current_capacity(plant.pk)
        assert (
            refusal(plant.current_configuration, updated_cap, facts, system.region, CHECK_AT.date())
            == "unsupported_site_equipment"
        )
        assert computable_period(plant, CHECK_AT) is None
        assert served_fn(plant, system.region) is False
        assert history_site(plant, CHECK_AT) is None
        assert plant.pk not in _served_candidates([plant.pk])
        assert health_count("plants_not_forecast_yet", NOW) == 1
        listing = admin_client.get("/admin/plants/?issue=plants_not_forecast_yet").content.decode()
        assert expected_reason in listing
# Run once beside this change.
