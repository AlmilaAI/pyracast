from datetime import UTC, datetime

import pytest
from django.urls import reverse
from django.utils import timezone

from pyracast.connections.models import SiteBinding
from pyracast.platform_admin.records import ADMINS, RECORD_LABELS, all_records
from pyracast.platform_admin.weather_account import Opening
from tests.support.api import verified_admin
from tests.support.delivery_health import answering_broker, dispatched
from tests.support.domain import make_system

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("day", [(2026, 7, 1), (2026, 12, 1)])
def test_console_times_are_local_and_the_zone_ends_with_the_request(
    monkeypatch: pytest.MonkeyPatch, day: tuple[int, int, int]
) -> None:
    now = datetime(*day, 6, 30, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    answering_broker(monkeypatch)
    dispatched(now)
    client, _ = verified_admin()

    for name in ("index", "workspace_operations"):
        html = client.get(reverse(f"admin:{name}")).content.decode()
        assert "09:30</time> (Türkiye time)" in html
        assert html.count("(Türkiye time)") == 1
        assert "06:30" not in html
        assert timezone.get_current_timezone_name() == "UTC"


def test_the_weather_account_period_is_entered_and_shown_in_utc() -> None:
    entered = {"starts_at": "2026-12-01T00:00:00", "ends_at": "2027-01-01T00:00:00"}
    with timezone.override("Europe/Istanbul"):
        form = Opening(entered)
        form.full_clean()
        shown = Opening(initial={"starts_at": datetime(2026, 12, 1, tzinfo=UTC)})
        field = shown["starts_at"].value()

    assert form.cleaned_data["starts_at"] == datetime(2026, 12, 1, tzinfo=UTC)
    assert form.cleaned_data["ends_at"] == datetime(2027, 1, 1, tzinfo=UTC)
    assert field.isoformat() == "2026-12-01T00:00:00"


def test_every_record_list_is_reached_from_operations_and_leads_back_to_the_console() -> None:
    client, _ = verified_admin()
    operations = client.get(reverse("admin:workspace_operations")).content.decode()

    assert set(RECORD_LABELS) == set(ADMINS)
    for label, url in all_records():
        assert f'<a class="text-link" href="{url}">{label}</a>' in operations
        page = client.get(url)
        html = page.content.decode()
        assert page.status_code == 200
        assert f"<h1>{label}</h1>" in html
        assert '<a href="/admin/">Back to the console</a>' in html
        assert 'id="nav-sidebar"' not in html


@pytest.mark.parametrize("connected", [True, False])
def test_the_connection_column_appears_only_with_a_connection(connected: bool) -> None:
    system = make_system()
    if not connected:
        SiteBinding.objects.all().delete()
    client, _ = verified_admin()

    for url in (
        reverse("admin:workspace_plants"),
        reverse("admin:workspace_tenant", args=(system.tenant.pk,)),
    ):
        html = client.get(url).content.decode()
        assert (">Connection</th>" in html) is connected
