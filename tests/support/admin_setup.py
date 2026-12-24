from datetime import date
from html.parser import HTMLParser

from django.urls import reverse

from pyracast.accounts.authorization import Member
from pyracast.connections.secrets import encrypt_secret
from pyracast.plants.approval import ReviewSnapshot, declaration_fingerprint
from pyracast.plants.capacity import Values, declare_capacity
from pyracast.plants.models import CapacityOrigin, Plant, PlantSubmission
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from tests.support.domain import (
    ProviderSystem,
    System,
    make_system,
    plant_today,
    with_provider_site,
)


def review_snapshot(region_id: int) -> ReviewSnapshot:
    region = Region.objects.active().get(pk=region_id)
    return ReviewSnapshot(region.status, region.revision, declaration_fingerprint(region_id))


REJECTED_KEY = (
    "The provider rejected the API key. Enter the current key for this account, "
    "then validate again."
)
UNREADABLE_ANSWER = "The provider's answer could not be read. Try validating again later."
UNSUPPORTED_ACCOUNT = "This account cannot be validated here. Select a Solcast account."
REFUSED_REQUEST = (
    "The provider refused the request. Check the resource ID and site settings, "
    "then validate again."
)
PROVIDER_ANSWERED_WITH_ERROR = "The provider answered with an error. Try validating again later."
VALIDATION_FAILURES: tuple[tuple[str, int | None, str], ...] = (
    ("provider_request_failed", 401, REJECTED_KEY),
    ("provider_request_failed", 403, REJECTED_KEY),
    (
        "provider_request_failed",
        404,
        "The provider found no site with this resource ID for this API key. Check the "
        "resource ID and that the key belongs to the account that owns the site.",
    ),
    (
        "provider_request_failed",
        429,
        "The provider is limiting requests. Wait before validating again.",
    ),
    (
        "provider_request_failed",
        None,
        "The provider could not be reached. Try validating again in a few minutes.",
    ),
    ("provider_request_failed", 500, PROVIDER_ANSWERED_WITH_ERROR),
    ("provider_request_failed", 503, PROVIDER_ANSWERED_WITH_ERROR),
    ("provider_request_failed", 400, REFUSED_REQUEST),
    ("provider_request_failed", 302, REFUSED_REQUEST),
    (
        "invalid_site_id",
        None,
        "The resource ID contains characters the provider does not use. Use only letters, "
        "digits, hyphens and underscores.",
    ),
    (
        "invalid_provider_secret",
        None,
        "The saved API key cannot be read. Enter the key again, then validate.",
    ),
    ("invalid_provider_schema", None, UNREADABLE_ANSWER),
    ("invalid_provider_interval", None, UNREADABLE_ANSWER),
    ("invalid_provider_endpoint", None, UNREADABLE_ANSWER),
    ("unsafe_provider_response", None, UNREADABLE_ANSWER),
    ("provider_response_too_large", None, UNREADABLE_ANSWER),
    ("unsupported_provider", None, UNSUPPORTED_ACCOUNT),
    ("fixture_account_required", None, UNSUPPORTED_ACCOUNT),
    ("fixture_provider_disabled", None, UNSUPPORTED_ACCOUNT),
)


def admin_system(label: str = "") -> ProviderSystem:
    system = with_provider_site(make_system(label=label))
    system.account.provider = "solcast"
    system.account.encrypted_api_key = encrypt_secret("original-fixture-key")
    system.account.save(update_fields=("provider", "encrypted_api_key"))
    system.binding.installation_date = date(2020, 1, 1)
    system.binding.settings_verification_reference = "Verified synthetic site settings"
    system.binding.save(update_fields=("installation_date", "settings_verification_reference"))
    return system


def review_fields(system: System) -> dict[str, object]:
    snapshot = review_snapshot(system.region.pk)
    return {"expected_status": snapshot.status, "declaration": snapshot.declaration}


class _Forms(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[tuple[dict[str, str], set[str]]] = []
        self._inside = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "form":
            self.forms.append(({}, set()))
            self._inside = True
            return
        values = dict(attrs)
        name, value = values.get("name"), values.get("value") or ""
        if not self._inside or name is None:
            return
        hidden, actions = self.forms[-1]
        if tag == "input" and values.get("type") == "hidden" and name != "csrfmiddlewaretoken":
            hidden[name] = value
        if name == "action":
            actions.add(value)

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._inside = False


def form_fields(content: bytes, action: str) -> dict[str, str]:
    """The hidden inputs of the one form that submits `action`, as the strings a browser posts.
    The CSRF token is left out: the test client does not check it and each render masks it."""
    parser = _Forms()
    parser.feed(content.decode())
    forms = [hidden for hidden, actions in parser.forms if action in actions]
    assert len(forms) == 1, forms
    return forms[0]


def setup_url(system: System) -> str:
    return reverse("admin:workspace_plant", args=(system.region.pk,))


def setup_input(system: ProviderSystem, **changes: object) -> dict[str, object]:
    return {
        "action": "configure",
        "expected_revision": system.region.revision,
        "expected_binding_id": system.binding.pk,
        "account_mode": "existing",
        "existing_account": f"{system.account.pk}:{system.account.credential_revision}",
        "api_key": "",
        "daily_quota": 10,
        "site_id": "solar-resource",
        "capacity_kw": 1000,
        "dc_capacity_kw": "",
        "power_basis": "ac",
        "installation_date": "2020-01-01",
        "azimuth_degrees": 0,
        "losses_percent": 0,
        "settings_verification_reference": "Checked site settings with authorized account owner",
        "capacity_semantics_verified": True,
        **changes,
    }


def submitted_plant(system: System) -> Plant:
    plant = Plant.objects.create(region=system.region, name="Customer solar park")
    start = plant_today()
    PlantSubmission.objects.create(
        production_start=start,
        plant=plant,
        submitted_by=system.member,
    )
    declare_capacity(
        system.member,
        plant,
        system.region,
        Values(3.8, 4.2, mounting_type="fixed", inverter_capacity_mw=4),
        start,
        origin=CapacityOrigin.WORKSPACE,
    )
    return plant


def plant_without_declaration(system: System, region: Region, name: str) -> Plant:
    """Damage, not a product state: a plant is created with its declaration and capacity list
    in one transaction, and only the purge removes a declaration."""
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        region.pk,
        PlantParameters(production_start=plant_today(), name=name),
        Values(40, 52, mounting_type="fixed"),
    )
    PlantSubmission.objects.filter(plant=plant).delete()
    return Plant.objects.get(pk=plant.pk)
