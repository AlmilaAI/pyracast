from html.parser import HTMLParser

from django.urls import reverse

from pyracast.accounts.authorization import Member
from pyracast.plants.approval import ReviewSnapshot, declaration_fingerprint
from pyracast.plants.capacity import Values, declare_capacity
from pyracast.plants.models import CapacityOrigin, Plant, PlantSubmission
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from tests.support.domain import System, plant_today


def review_snapshot(region_id: int) -> ReviewSnapshot:
    region = Region.objects.active().get(pk=region_id)
    return ReviewSnapshot(region.status, region.revision, declaration_fingerprint(region_id))


def review_fields(system: System) -> dict[str, object]:
    snapshot = review_snapshot(system.region.pk)
    return {
        "expected_revision": snapshot.revision,
        "expected_status": snapshot.status,
        "declaration": snapshot.declaration,
    }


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
