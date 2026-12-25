"""Whom a page named; its form brings them back signed, so the press answers for exactly them."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import astuple

from django.core import signing
from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _

from pyracast.outreach.people import Firm, NotWritten, Person, picked, refusing

_SEAL = "emails: the people of a page"


def still_reachable(firm: Firm, labels: Mapping[str, str]) -> tuple[list[Person], list[NotWritten]]:
    """`labels` names the people of the firm by key, as the page did."""
    present = picked(firm, labels)
    keys = {person.key for person in present}
    gone = [
        NotWritten(firm.name, label, _("This address no longer belongs to the company's people."))
        for key, label in labels.items()
        if key not in keys
    ]
    return [person for person in present if not person.refused], [*refusing(present), *gone]


def no_longer_going(lost: Sequence[NotWritten]) -> ValidationError:
    text = _("No longer going: %(company)s, %(people)s. %(reason)s")
    return ValidationError(
        [text % {"company": row.firm, "people": row.people, "reason": row.reason} for row in lost]
    )


def changed() -> ValidationError:
    return ValidationError(_("The email changed after you opened this page. Look at it again."))


def _rows(people: Iterable[Person]) -> list[list[str | int | None]]:
    rows = [[p.firm.tenant_id, p.firm.name, p.key, p.name, p.address] for p in people]
    return sorted(rows, key=repr)


def seal_people(going: Sequence[Person], left: Sequence[NotWritten]) -> str:
    page = {"going": _rows(going), "left": [astuple(row) for row in left]}
    return signing.dumps(page, salt=_SEAL, compress=True)


def people_shown(sealed: str, firms: Iterable[Firm]) -> tuple[list[Person], list[NotWritten]]:
    """Who goes and who was left out; refused when one of those going would go otherwise now."""
    try:
        page = signing.loads(sealed, salt=_SEAL)
    except signing.BadSignature as refusal:
        raise changed() from refusal
    going: list[Person] = []
    lost: list[NotWritten] = []
    for firm in firms:
        labels = {
            key: name or address
            for tenant_id, firm_name, key, name, address in page["going"]
            if Firm(firm_name, tenant_id) == firm
        }
        present, missing = still_reachable(firm, labels)
        going += present
        lost += missing
    if lost:
        raise no_longer_going(lost)
    if _rows(going) != page["going"]:
        raise changed()
    return going, [NotWritten(*row) for row in page["left"]]
