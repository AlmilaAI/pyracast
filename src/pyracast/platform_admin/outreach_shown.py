"""Whom a page named; its form brings them back signed, so the press answers for exactly them."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import astuple

from django.core import signing
from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _

from pyracast.outreach.models import RecipientRole
from pyracast.outreach.people import (
    Addressee,
    Firm,
    NotWritten,
    picked_with_roles,
    refusing,
)

_SEAL = "emails: the people of a page"


def still_reachable(
    firm: Firm,
    roles_and_labels: Mapping[str, tuple[RecipientRole, str]],
) -> tuple[list[Addressee], list[NotWritten]]:
    """`roles_and_labels` names the people of the firm by key, with role and label, as shown."""
    present = picked_with_roles(
        firm, {key: role for key, (role, _label) in roles_and_labels.items()}
    )
    keys = {item.person.key for item in present}
    gone = [
        NotWritten(firm.name, label, _("This address no longer belongs to the company's people."))
        for key, (_role, label) in roles_and_labels.items()
        if key not in keys
    ]
    return (
        [item for item in present if not item.person.refused],
        [*refusing(item.person for item in present), *gone],
    )


def no_longer_going(lost: Sequence[NotWritten]) -> ValidationError:
    text = _("No longer going: %(company)s, %(people)s. %(reason)s")
    return ValidationError(
        [text % {"company": row.firm, "people": row.people, "reason": row.reason} for row in lost]
    )


def changed() -> ValidationError:
    return ValidationError(_("The email changed after you opened this page. Look at it again."))


def _rows(addressees: Iterable[Addressee]) -> list[list[str | int | None]]:
    rows = [
        [
            item.person.firm.tenant_id,
            item.person.firm.name,
            item.role.value,
            item.person.key,
            item.person.name,
            item.person.address,
        ]
        for item in addressees
    ]
    return sorted(rows, key=repr)


def seal_people(going: Sequence[Addressee], left: Sequence[NotWritten]) -> str:
    page = {"going": _rows(going), "left": [astuple(row) for row in left]}
    return signing.dumps(page, salt=_SEAL, compress=True)


def people_shown(sealed: str, firms: Iterable[Firm]) -> tuple[list[Addressee], list[NotWritten]]:
    """Who goes (with roles) and who was left out; refused when anything would go otherwise now."""
    try:
        page = signing.loads(sealed, salt=_SEAL)
    except signing.BadSignature as refusal:
        raise changed() from refusal
    going: list[Addressee] = []
    lost: list[NotWritten] = []
    for firm in firms:
        roles_and_labels = {
            key: (RecipientRole(role), name or address)
            for tenant_id, firm_name, role, key, name, address in page["going"]
            if Firm(firm_name, tenant_id) == firm
        }
        present, missing = still_reachable(firm, roles_and_labels)
        going += present
        lost += missing
    if lost:
        raise no_longer_going(lost)
    if _rows(going) != page["going"]:
        raise changed()
    return going, [NotWritten(*row) for row in page["left"]]
