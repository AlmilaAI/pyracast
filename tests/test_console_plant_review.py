from __future__ import annotations

import re
from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.plants.capacity import (
    Row,
    assumed_array_for_mounting,
    record_capacity,
)
from pyracast.plants.models import (
    CapacityOrigin,
    LicenceKind,
    MountingType,
    Plant,
    PlantEvent,
    PlantEventAction,
    PlantRegimeEvidence,
    PlantSubmission,
    RegimeEvidenceKind,
    RegimeOrigin,
    SellerKind,
)
from pyracast.plants.regime import RegimeRow, record_regime
from pyracast.platform_admin.activity import recent_activity_context
from pyracast.platform_admin.review import review_context
from pyracast.regions.models import AuditAction, AuditEvent, Region
from pyracast.regions.operations import request_location_change
from tests.support.admin_setup import plant_without_declaration, submitted_plant
from tests.support.api import verified_admin
from tests.support.domain import make_system, plant_today

pytestmark = pytest.mark.django_db(transaction=True)


def _panel(html: str, title_id: str) -> str:
    match = re.search(
        rf'<section class="panel"[^>]*aria-labelledby="{re.escape(title_id)}">.*?</section>',
        html,
        re.S,
    )
    assert match is not None, title_id
    return match[0]


def test_recent_activity_shows_email_and_keeps_automatic_without_extra_queries() -> None:
    system = make_system(approved=True)
    plant = submitted_plant(system)
    generated = User.objects.create_user(username="yeni-024bd5c1f0a7", email="ayse@example.com")
    plain = User.objects.create_user(username="plain-only", email="")
    now = timezone.now()
    for offset, actor in enumerate((generated, plain, None)):
        event = PlantEvent.objects.create(
            plant=plant,
            actor=actor,
            action=PlantEventAction.EPIAS_DISCONNECTED,
            details={},
        )
        PlantEvent.objects.filter(pk=event.pk).update(
            created_at=now + timedelta(minutes=offset + 1)
        )
    audit = AuditEvent.objects.create(
        region=system.region,
        actor=generated,
        action=AuditAction.REGION_RENAMED,
        revision=system.region.revision,
    )
    AuditEvent.objects.filter(pk=audit.pk).update(created_at=now + timedelta(minutes=10))

    with CaptureQueriesContext(connection) as queries:
        rows = recent_activity_context(system.region.pk, limit=10)

    assert len(queries) == 2
    who_by_order = [row.who for row in rows[:4]]
    assert who_by_order == ["ayse@example.com", "Automatic", "plain-only", "ayse@example.com"]
    assert all("yeni-024bd5c1f0a7" not in row.who for row in rows)


def test_audit_and_plant_event_lists_show_email_with_constant_queries() -> None:
    system = make_system(approved=True)
    plant = submitted_plant(system)
    generated = User.objects.create_user(username="yeni-024bd5c1f0a7", email="ayse@example.com")
    plain = User.objects.create_user(username="plain-only", email="")
    AuditEvent.objects.create(
        region=system.region,
        actor=generated,
        action=AuditAction.REGION_RENAMED,
        revision=system.region.revision,
    )
    AuditEvent.objects.create(
        region=system.region,
        actor=plain,
        action=AuditAction.REGION_RENAMED,
        revision=system.region.revision,
    )
    PlantEvent.objects.create(
        plant=plant, actor=generated, action=PlantEventAction.SUBMISSION_SAVED, details={}
    )
    PlantEvent.objects.create(
        plant=plant, actor=plain, action=PlantEventAction.SUBMISSION_SAVED, details={}
    )
    PlantEvent.objects.create(
        plant=plant, actor=None, action=PlantEventAction.EPIAS_DISCONNECTED, details={}
    )
    client, _ = verified_admin()

    audit_url = reverse("admin:regions_auditevent_changelist")
    plant_url = reverse("admin:plants_plantevent_changelist")

    audit_page = client.get(audit_url).content.decode()
    assert "ayse@example.com" in audit_page
    assert "plain-only" in audit_page
    assert "yeni-024bd5c1f0a7" not in audit_page

    plant_page = client.get(plant_url).content.decode()
    assert "ayse@example.com" in plant_page
    assert "plain-only" in plant_page
    assert "Automatic" in plant_page
    assert "yeni-024bd5c1f0a7" not in plant_page

    with CaptureQueriesContext(connection) as few:
        client.get(plant_url)
    for _ in range(4):
        PlantEvent.objects.create(
            plant=plant, actor=generated, action=PlantEventAction.SUBMISSION_SAVED, details={}
        )
    with CaptureQueriesContext(connection) as many:
        client.get(plant_url)
    assert len(many) == len(few)


def test_location_request_and_regime_evidence_show_email() -> None:
    system = make_system(approved=True)
    plant = submitted_plant(system)
    system.member.username = "yeni-024bd5c1f0a7"
    system.member.email = "customer@example.com"
    system.member.save(update_fields=["username", "email"])
    request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=41.0,
        longitude=30.0,
        reason="Moved",
    )
    checker = User.objects.create_user(username="op-024bd5c1f0a7", email="checker@example.com")
    PlantRegimeEvidence.objects.create(
        plant=plant,
        kind=RegimeEvidenceKind.EPDK_LICENCE,
        reference="LIC-42",
        checked_by=checker,
        checked_at=timezone.now(),
    )

    assert review_context(system.region.pk)["location_changes"][0]["requested_by"] == (
        "customer@example.com"
    )
    client, _ = verified_admin()
    html = client.get(reverse("admin:workspace_plant", args=(system.region.pk,))).content.decode()
    assert "customer@example.com" in _panel(html, "location-title")
    assert "yeni-024bd5c1f0a7" not in html
    assert "checker@example.com" in _panel(html, "regime-title")
    assert "op-024bd5c1f0a7" not in html


def test_pending_plant_without_public_record_puts_decision_and_facts_before_details() -> None:
    system = make_system(approved=False)
    plant = submitted_plant(system)
    today = plant_today()
    record_regime(
        plant,
        [RegimeRow(1, today, LicenceKind.LICENSED, SellerKind.AGGREGATOR)],
        actor=system.member,
        origin=RegimeOrigin.WORKSPACE,
        revision=1,
        recorded_at=timezone.now(),
    )
    client, _ = verified_admin()

    html = client.get(reverse("admin:workspace_plant", args=(system.region.pk,))).content.decode()

    assert html.count('id="decision-title"') == 1
    assert html.index('id="decision-title"') < html.index('id="details-title"')
    card = _panel(html, "decision-title")
    before_form = card[: card.index("<form")]
    assert "Panel capacity (MWp)" in before_form
    assert "4.2" in before_form
    assert "Grid export limit (MW)" in before_form
    assert "3.8" in before_form
    assert "Layout" in before_form
    assert "Fixed" in before_form
    assert "Production start date" in before_form
    assert "Meter point" in before_form
    assert "Licence and sales" in before_form
    assert "Licensed · Aggregator" in before_form
    assert "Applies from" not in before_form
    assert card.index('value="approve"') < card.index('value="reject"')
    # What no decision needs is folded away under the card.
    folded = html.index("record-details-disclosure")
    assert html.index('id="decision-title"') < folded < html.index('id="details-title"')


def test_pending_plant_with_only_planned_capacity_shows_earliest_planned_row() -> None:
    system = make_system(approved=False)
    plant = Plant.objects.create(region=system.region, name="Future park")
    today = plant_today()
    first_planned = today + timedelta(days=10)
    later_planned = today + timedelta(days=40)
    PlantSubmission.objects.create(
        plant=plant, production_start=first_planned, submitted_by=system.member
    )
    record_capacity(
        plant,
        [
            Row(
                1,
                first_planned,
                6.5,
                7.2,
                arrays=(assumed_array_for_mounting(MountingType.TRACKING),),
            ),
            Row(
                2,
                later_planned,
                9.5,
                11.4,
                arrays=(assumed_array_for_mounting(MountingType.FIXED),),
            ),
        ],
        actor=system.member,
        origin=CapacityOrigin.WORKSPACE,
        revision=1,
        recorded_at=timezone.now(),
    )
    client, _ = verified_admin()

    html = client.get(reverse("admin:workspace_plant", args=(system.region.pk,))).content.decode()

    card = _panel(html, "decision-title")
    before_form = card[: card.index("<form")]
    assert "7.2" in before_form
    assert "6.5" in before_form
    assert "Single-axis tracker" in before_form
    assert "11.4" in before_form
    assert before_form.count("Applies from") == 2
    assert "Not declared yet." in before_form


def test_pending_plant_with_only_planned_regime_shows_planned_licence_and_sales() -> None:
    system = make_system(approved=False)
    plant = submitted_plant(system)
    today = plant_today()
    record_regime(
        plant,
        [
            RegimeRow(
                1, today + timedelta(days=15), LicenceKind.UNLICENSED, SellerKind.INCUMBENT_SUPPLIER
            ),
            RegimeRow(2, today + timedelta(days=45), LicenceKind.LICENSED, SellerKind.AGGREGATOR),
        ],
        actor=system.member,
        origin=RegimeOrigin.WORKSPACE,
        revision=1,
        recorded_at=timezone.now(),
    )
    client, _ = verified_admin()

    html = client.get(reverse("admin:workspace_plant", args=(system.region.pk,))).content.decode()

    card = _panel(html, "decision-title")
    before_form = card[: card.index("<form")]
    assert "Unlicensed · Incumbent supplier" in before_form
    assert "Licensed · Aggregator" in before_form
    assert 'value="call_letter_or_connection" selected' in card


def test_suspended_pending_approved_and_rejected_decision_placement() -> None:
    client, operator = verified_admin()

    suspended_system = make_system(approved=True, label="suspended")
    submitted_plant(suspended_system)
    decide_review(operator, suspended_system.region.pk, ReviewDecision.SUSPEND, reason="Check")
    suspended_html = client.get(
        reverse("admin:workspace_plant", args=(suspended_system.region.pk,))
    ).content.decode()
    assert suspended_html.count('id="decision-title"') == 1
    assert suspended_html.index('id="decision-title"') < suspended_html.index('id="details-title"')
    suspended_card = _panel(suspended_html, "decision-title")
    assert 'value="approve"' in suspended_card
    assert 'value="reject"' not in suspended_card
    assert "4.2" in suspended_card[: suspended_card.index("<form")]

    bare_system = make_system(approved=False, label="bare")
    plant_without_declaration(bare_system, bare_system.region, "Bare plant")
    bare_html = client.get(
        reverse("admin:workspace_plant", args=(bare_system.region.pk,))
    ).content.decode()
    assert bare_html.count('id="decision-title"') == 1
    assert bare_html.index('id="decision-title"') < bare_html.index('id="details-title"')
    assert 'value="approve"' not in bare_html
    assert 'value="reject"' in _panel(bare_html, "decision-title")

    approved_system = make_system(approved=True, label="approved")
    submitted_plant(approved_system)
    approved_html = client.get(
        reverse("admin:workspace_plant", args=(approved_system.region.pk,))
    ).content.decode()
    assert approved_html.count('id="decision-title"') == 1
    assert approved_html.index('id="details-title"') < approved_html.index('id="decision-title"')
    assert "Other decisions" in _panel(approved_html, "decision-title")

    rejected_system = make_system(approved=False, label="rejected")
    submitted_plant(rejected_system)
    decide_review(operator, rejected_system.region.pk, ReviewDecision.REJECT, reason="No")
    rejected_html = client.get(
        reverse("admin:workspace_plant", args=(rejected_system.region.pk,))
    ).content.decode()
    assert 'id="decision-title"' not in rejected_html


def test_location_change_request_stands_at_top_and_appears_once() -> None:
    system = make_system(approved=True)
    submitted_plant(system)
    request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=41.0,
        longitude=30.0,
        reason="Moved",
    )
    client, _ = verified_admin()

    html = client.get(reverse("admin:workspace_plant", args=(system.region.pk,))).content.decode()

    assert html.count('id="location-title"') == 1
    assert html.index('id="location-title"') < html.index('id="outcomes-title"')
    assert html.index('id="location-title"') < html.index('id="details-title"')


def test_region_without_plant_renders_without_error() -> None:
    system = make_system(approved=False)
    client, _ = verified_admin()
    Region.objects.filter(pk=system.region.pk).update(status="suspended")

    response = client.get(reverse("admin:workspace_plant", args=(system.region.pk,)))
    assert response.status_code == 200
    assert 'id="decision-title"' not in response.content.decode()


def test_a_resubmitted_plant_shows_the_earlier_refusal_before_the_button() -> None:
    client, operator = verified_admin()
    system = make_system(approved=False)
    submitted_plant(system)
    decide_review(operator, system.region.pk, ReviewDecision.REJECT, reason="Wrong meter point")
    Region.objects.filter(pk=system.region.pk).update(status="pending")

    html = client.get(reverse("admin:workspace_plant", args=(system.region.pk,))).content.decode()

    assert html.index("Wrong meter point") < html.index('id="decision-title"')
