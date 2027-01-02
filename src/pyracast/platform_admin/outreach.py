import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import astuple, dataclass
from datetime import date, datetime, timedelta
from functools import partial, update_wrapper
from itertools import chain
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qsl, urlencode

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import formats, timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext, pgettext
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.csp import csp_override
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from pyracast.accounts.authorization import Platform
from pyracast.accounts.console_proof import has_console_passkey_proof
from pyracast.accounts.models import Tenant, active_workspace
from pyracast.accounts.security import holds_passkey
from pyracast.accounts.support import has_live_support_visit
from pyracast.errors import DomainError
from pyracast.notifications.models import UnreachableAddress
from pyracast.outreach import departure, mailbox, offers, operations
from pyracast.outreach.comparisons import comparable_plants, last_month_of, uses_us
from pyracast.outreach.composition import address_source
from pyracast.outreach.models import (
    TRANSMITTED,
    Contact,
    HeldBack,
    MailRefusal,
    OfferState,
    OutreachKind,
    OutreachMail,
    OutreachOutcome,
    OutreachRecipient,
    OutreachStatus,
    RecipientRole,
    RefusalSource,
    SenderDetails,
)
from pyracast.outreach.people import (
    Addressee,
    Firm,
    NotWritten,
    Person,
    addressees_of,
    default_selection,
    find_firms,
    firm_of,
    has_company_to,
    known_addresses,
    offered,
    one_mail_each,
    outsiders,
    own_addresses,
    picked_with_roles,
    recipients_of,
    refusing,
    team,
    without_a_second_mail,
)
from pyracast.outreach.plans import reads_plan
from pyracast.outreach.proof_lifecycle import requests_needing_reply
from pyracast.outreach.refusals import (
    TO_ENTER,
    company_recipients,
    last_day_to_enter,
    mail_outcome,
    refused_among,
)
from pyracast.outreach.wording import Hints, hints
from pyracast.plants.models import Plant
from pyracast.platform_admin.forms import form_data, form_page, submitted
from pyracast.platform_admin.offer_rows import State, binding_offers, offer_state
from pyracast.platform_admin.outreach_comparison_forms import (
    ClosingTextForm,
    OwnTextForm,
    introduction,
)
from pyracast.platform_admin.outreach_forms import (
    ContactForm,
    EnteredForm,
    FirmForm,
    OutcomeForm,
    RefusalForm,
    RefusalWithdrawalForm,
    SeenForm,
    SenderForm,
    SendForm,
    TextForm,
)
from pyracast.platform_admin.outreach_offer_forms import ReminderSendForm
from pyracast.platform_admin.outreach_shown import people_shown, seal_people

if TYPE_CHECKING:
    from django_stubs_ext import StrPromise

    from pyracast.platform_admin.site import PlatformAdminSite

SECTION = "emails"
_LEFT_OUT = "emails_left_out"
RECENT = timedelta(days=90)
SHOWN_ON_OVERVIEW = 8
PAGE_SIZE = 50
# More could not leave on one day.
MOST_FIRMS = operations.DAILY_MAILS
# The lowest fine of the year in TL, written to a general address without İYS.
PREVIEW_POLICY = {
    "default-src": ["'none'"],
    "style-src": ["'unsafe-inline'"],
    "frame-ancestors": ["'self'"],
}
_LINK_TARGET = re.compile(r' href="[^"]*"')
_ROLE_QUERY_KEYS = {
    "to": RecipientRole.TO,
    "cc": RecipientRole.CC,
    "bcc": RecipientRole.BCC,
}

HELD_BACK: dict[str, StrPromise] = {
    HeldBack.STOPPED: gettext_lazy("You stopped it."),
    HeldBack.REFUSED: gettext_lazy("Not sent: this person does not want our emails."),
    HeldBack.NOT_OF_THE_FIRM: gettext_lazy(
        "Not sent: this address no longer belongs to the company's people."
    ),
    HeldBack.PLANT_GONE: gettext_lazy("Not sent: the plant no longer belongs to this company."),
    HeldBack.SENDER_INCOMPLETE: gettext_lazy("Not sent: the sender's details are missing."),
    HeldBack.NOT_CONNECTED: gettext_lazy(
        "Not sent: the mailbox is not connected or is another one now."
    ),
    HeldBack.CREDENTIAL_REFUSED: gettext_lazy(
        "Not sent: Google refused the mailbox. Connect it again."
    ),
    HeldBack.ADDRESS_REJECTED: gettext_lazy("Not sent: Google did not accept this email."),
    HeldBack.DAILY_LIMIT: gettext_lazy(
        "Not sent: Google accepts no more emails from this mailbox today."
    ),
    HeldBack.NOT_SENT: gettext_lazy("Not sent: the mail server could not be reached."),
    HeldBack.DAY_OVER: gettext_lazy("Not sent: its day ended before it could leave."),
    HeldBack.OFFER_EXPIRED: gettext_lazy("Not sent: the offer's last day has passed."),
    HeldBack.OFFER_ANSWERED: gettext_lazy("Not sent: an answer to the offer was recorded."),
    HeldBack.DAYS_DELETED: gettext_lazy(
        "Not sent: the forecasts of days in this comparison were deleted."
    ),
    HeldBack.NO_REFUSAL_LINK: gettext_lazy(
        "Not sent: its button to stop these emails would not work. Look at it and send it again."
    ),
    HeldBack.RESTORED: gettext_lazy(
        "The database was restored. This email may have left already; check the mailbox's "
        "sent folder first."
    ),
}


def state_of(mail: OutreachMail, outcome: str) -> State:
    carries_the_offer = mail.kind == OutreachKind.OFFER and mail.copy_of_id is None
    if carries_the_offer and mail.status in TRANSMITTED:
        unknown = mail.status == OutreachStatus.UNCERTAIN and mail.offer.state == OfferState.OPEN
        if not unknown:
            return offer_state(mail.offer, timezone.now())
    outcomes = {
        OutreachOutcome.ANSWERED: State("approved", _("Answered")),
        OutreachOutcome.NOT_DELIVERED: State("failed", _("Did not arrive")),
        OutreachOutcome.NO_MORE_MAIL: State("not-configured", _("Wants no emails")),
    }
    if outcome:
        return outcomes[OutreachOutcome(outcome)]
    return {
        OutreachStatus.DRAFT: State("pending", _("Draft")),
        OutreachStatus.PLANNED: State("waiting", _("Will leave")),
        OutreachStatus.SENDING: State("sending", _("Leaving")),
        OutreachStatus.SENT: State("sent", _("Sent")),
        OutreachStatus.UNCERTAIN: State("uncertain", _("Not known")),
    }[OutreachStatus(mail.status)]


def departure_text(moment: datetime, now: datetime) -> str:
    leaves = departure.local(moment)
    clock = formats.time_format(leaves, "H:i")
    days = (leaves.date() - departure.local(now).date()).days
    if days == 0:
        return _("today %(time)s") % {"time": clock}
    if days == 1:
        return _("tomorrow %(time)s") % {"time": clock}
    return f"{formats.date_format(leaves, 'j F l')} {clock}"


def _count_summary(to_count: int, cc_count: int, bcc_count: int) -> str:
    parts = [f"{pgettext('email recipient', 'To')} {to_count}"]
    if cc_count:
        parts.append(f"{pgettext('email recipient', 'Cc')} {cc_count}")
    if bcc_count:
        parts.append(f"{pgettext('email recipient', 'Bcc')} {bcc_count}")
    return " · ".join(parts)


@dataclass(frozen=True)
class MailRow:
    mail: OutreachMail
    now: datetime
    ours: frozenset[str] = frozenset()
    refused: frozenset[str] = frozenset()

    @property
    def recipients(self) -> list[OutreachRecipient]:
        return recipients_of(self.mail)

    @property
    def to(self) -> list[OutreachRecipient]:
        return [row for row in self.recipients if row.role == RecipientRole.TO]

    @property
    def cc(self) -> list[OutreachRecipient]:
        return [row for row in self.recipients if row.role == RecipientRole.CC]

    @property
    def bcc(self) -> list[OutreachRecipient]:
        return [row for row in self.recipients if row.role == RecipientRole.BCC]

    @property
    def who(self) -> str:
        to_names = [row.name or row.address for row in self.to]
        base = ", ".join(to_names[:2]) or ", ".join(r.name or r.address for r in self.recipients)
        more = max(len(to_names) - 2, 0) + len(self.cc) + len(self.bcc)
        return f"{base} (+{more})" if more else base

    @property
    def state(self) -> State:
        return state_of(self.mail, mail_outcome(self.mail, ours=self.ours, refusing=self.refused))

    @property
    def departure(self) -> str:
        return departure_text(self.mail.planned_at, self.now) if self.mail.planned_at else ""

    @property
    def stoppable(self) -> bool:
        return self.mail.transmit_started_at is None

    @property
    def reason(self) -> str:
        if not self.mail.held_back:
            return ""
        if self.mail.held_back == HeldBack.PLANT_GONE and self.mail.held_back_detail:
            return _(
                "Not sent: the plant is now named %(name)s. Change the offer and save it again."
            ) % {"name": self.mail.held_back_detail}
        base = str(HELD_BACK[self.mail.held_back])
        if self.mail.held_back_detail:
            return f"{base} ({self.mail.held_back_detail})"
        return base


@dataclass(frozen=True)
class DraftRow(MailRow):
    """One of the mails that leave together."""

    opened: bool = False

    @property
    def figures(self) -> str:
        if (comparison := self.mail.comparison) is None:
            return ""
        return f"{comparison.plant_name}, {comparison.statement['blocks'][0]['title']}"

    @property
    def address_source(self) -> str:
        return address_source(self.mail)


def _recipient_flags(mails: Sequence[OutreachMail]) -> tuple[frozenset[str], frozenset[str]]:
    addresses = [row.address for mail in mails for row in recipients_of(mail)]
    if not addresses:
        return frozenset(), frozenset()
    return frozenset(own_addresses(addresses)), frozenset(refused_among(addresses))


def _rows(mails: Sequence[OutreachMail]) -> list[MailRow]:
    now = timezone.now()
    ours, refused = _recipient_flags(mails)
    return [MailRow(mail, now, ours, refused) for mail in mails]


def leave_out(request: HttpRequest, submission: uuid.UUID, left: Sequence[NotWritten]) -> None:
    """Who gets no mail has no row; the pages of the drafts still name each with the reason."""
    kept = request.session.get(_LEFT_OUT, {}) | {str(submission): [astuple(row) for row in left]}
    waiting = operations.still_waiting(kept)
    request.session[_LEFT_OUT] = {
        key: rows for key, rows in kept.items() if rows and key in waiting
    }


def left_out(request: HttpRequest, submission: uuid.UUID) -> list[NotWritten]:
    kept = request.session.get(_LEFT_OUT, {})
    return [NotWritten(*row) for row in kept.get(str(submission), [])]


def _platform(request: HttpRequest) -> Platform:
    return Platform(cast(User, request.user))


def _done(request: HttpRequest, action: Callable[[], object], message: str) -> None:
    try:
        action()
    except ValidationError as refusal:
        messages.error(request, " ".join(refusal.messages))
    else:
        messages.success(request, message)


def _sender() -> SenderDetails | None:
    return SenderDetails.objects.filter(pk=1).first()


def _mails() -> Any:
    return (
        OutreachMail.objects.filter(copy_of=None)
        .select_related("offer")
        .prefetch_related("recipients__contact")
    )


def firm_query(firm: Firm) -> str:
    return urlencode({"firm": firm.tenant_id} if firm.tenant_id else {"name": firm.name})


def firm_token(firm: Firm) -> str:
    return f"firm:{firm.tenant_id}" if firm.tenant_id is not None else f"name:{firm.name}"


def _firm_from_token(token: str) -> Firm | None:
    kind, sep, value = token.partition(":")
    if not sep or kind not in ("firm", "name"):
        return None
    return _named_firm(kind, value)


def _named_firm(key: str, value: str) -> Firm | None:
    if key == "firm":
        if not value.isdecimal():
            raise Http404
        tenant = get_object_or_404(Tenant, pk=value)
        return Firm(tenant.name, tenant.pk)
    form = FirmForm({"name": value})
    return Firm(form.cleaned_data["name"]) if form.is_valid() else None


def _asked(request: HttpRequest) -> list[tuple[str, str]]:
    """In the order of the address, which `request.GET` loses."""
    query = parse_qsl(request.META["QUERY_STRING"].encode("latin-1").decode(errors="replace"))
    allowed = ("firm", "name", "picked", *_ROLE_QUERY_KEYS)
    return [(key, value) for key, value in query if key in allowed]


def _asked_firms_raw(
    request: HttpRequest,
) -> tuple[dict[Firm, dict[str, RecipientRole]], set[Firm]]:
    """Each company before its `to`/`cc`/`bcc` keys, plus which companies carried an explicit
    selection (so defaults do not overwrite an intentional change)."""
    firms: dict[Firm, dict[str, RecipientRole]] = {}
    explicit: set[Firm] = set()
    firm: Firm | None = None
    for key, value in _asked(request):
        if key in ("firm", "name"):
            firm = _named_firm(key, value)
            if firm is not None:
                firms.setdefault(firm, {})
        elif firm is not None:
            if key == "picked":
                explicit.add(firm)
            else:
                explicit.add(firm)
                role = _ROLE_QUERY_KEYS[key]
                prior = firms[firm].get(value)
                if prior is not None and prior != role:
                    raise ValidationError(_("The same person cannot stand in two roles."))
                firms[firm][value] = role
    if len(firms) > MOST_FIRMS:
        raise Http404
    return firms, explicit


def _asked_firms(request: HttpRequest) -> dict[Firm, dict[str, RecipientRole]]:
    firms, _explicit = _asked_firms_raw(request)
    return firms


def _chosen_firm(request: HttpRequest) -> Firm:
    for firm in _asked_firms(request):
        return firm
    raise Http404


def encode_firms(
    firms: Mapping[Firm, Mapping[str, RecipientRole]],
    *,
    plants: Sequence[tuple[str, str]] = (),
    picked: bool = True,
) -> str:
    pairs: list[tuple[str, str]] = []
    for firm, roles in firms.items():
        if firm.tenant_id is not None:
            pairs.append(("firm", str(firm.tenant_id)))
        else:
            pairs.append(("name", firm.name))
        if picked and not roles:
            pairs.append(("picked", "1"))
        for role in (RecipientRole.TO, RecipientRole.CC, RecipientRole.BCC):
            for key in sorted(k for k, r in roles.items() if r == role):
                pairs.append((role.value, key))
    pairs.extend(plants)
    return urlencode(pairs)


@require_GET
def index(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    now = timezone.now()
    leaving = _mails().filter(status__in=(OutreachStatus.PLANNED, OutreachStatus.SENDING))
    recent = _mails().filter(status__in=TRANSMITTED, finished_at__gte=now - RECENT)
    context = {
        "proof_count": requests_needing_reply(offers.istanbul_day(now)).count(),
        "leaving": _rows(leaving.order_by("planned_at", "pk")),
        "waiting": _rows(_mails().filter(status=OutreachStatus.DRAFT).order_by("-pk")),
        "sent": _rows(
            _mails()
            .filter(status__in=TRANSMITTED)
            .order_by("-finished_at", "-pk")[:SHOWN_ON_OVERVIEW]
        ),
        "recent": recent.count(),
        "answers": recent.filter(outcome=OutreachOutcome.ANSWERED).count(),
        "offers": binding_offers(),
        "sender": _sender(),
        "connected": mailbox.connected(),
        "refusals": MailRefusal.objects.filter(withdrawn_at__isnull=True).count(),
        "unreachable": UnreachableAddress.objects.filter(
            active_workspace("tenant__"), closed_at=None
        ).count(),
    }
    return site.workspace_response(request, SECTION, _("Emails"), context)


@require_GET
def sent(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    mails = _mails().filter(status__in=TRANSMITTED).order_by("-finished_at", "-pk")
    page = Paginator(mails, PAGE_SIZE).get_page(request.GET.get("page"))
    return site.workspace_response(
        request,
        SECTION,
        _("Sent emails"),
        {"page_obj": page, "sent": _rows(list(page))},
        template="emails_sent",
    )


@dataclass(frozen=True)
class PersonOption:
    person: Person
    checked: bool
    role: str


@dataclass(frozen=True)
class PeopleOfFirm:
    """One company's section on Step 1 (or the draft recipient editor)."""

    index: int
    firm: Firm
    token: str
    team: list[PersonOption]
    forecast_groups: list[tuple[str, list[PersonOption]]]
    contacts: list[PersonOption]
    own: list[PersonOption]
    add_form: ContactForm
    fixed_roles: bool = False

    @property
    def has_company_people(self) -> bool:
        return bool(self.team or self.forecast_groups or self.contacts)

    @property
    def own_open(self) -> bool:
        return any(option.checked for option in self.own)

    @property
    def all_options(self) -> list[PersonOption]:
        forecast = [opt for _plant, opts in self.forecast_groups for opt in opts]
        return [*self.team, *forecast, *self.contacts, *self.own]


def _selection_summary(groups: Sequence[PeopleOfFirm]) -> str:
    picked = [opt.role for group in groups for opt in group.all_options if opt.checked]
    return _count_summary(
        picked.count(RecipientRole.TO),
        picked.count(RecipientRole.CC),
        picked.count(RecipientRole.BCC),
    )


def _options(
    people: Sequence[Person],
    selected: Mapping[str, RecipientRole],
    *,
    fixed_roles: Mapping[str, RecipientRole] | None = None,
) -> list[PersonOption]:
    return [
        PersonOption(
            person,
            checked=(picked_role := None if person.refused else selected.get(person.key))
            is not None,
            role=(
                fixed_roles[person.address]
                if fixed_roles is not None
                else picked_role or (RecipientRole.CC if person.own else RecipientRole.TO)
            ).value,
        )
        for person in people
        if fixed_roles is None or person.address in fixed_roles
    ]


def _group(
    index: int,
    firm: Firm,
    selected: Mapping[str, RecipientRole],
    add_form: ContactForm | None = None,
    *,
    fixed_roles: Mapping[str, RecipientRole] | None = None,
) -> PeopleOfFirm:
    everyone = offered(firm)
    form = add_form or ContactForm()
    by_plant: dict[str, list[PersonOption]] = {}
    for option in _options(everyone.forecast, selected, fixed_roles=fixed_roles):
        by_plant.setdefault(option.person.plant_name, []).append(option)
    contacts = _options(everyone.contacts, selected, fixed_roles=fixed_roles)
    return PeopleOfFirm(
        index=index,
        firm=firm,
        token=firm_token(firm),
        team=_options(everyone.team, selected, fixed_roles=fixed_roles),
        forecast_groups=list(by_plant.items()),
        contacts=contacts,
        own=_options(everyone.own, selected, fixed_roles=fixed_roles),
        add_form=form,
        fixed_roles=fixed_roles is not None,
    )


def _posted_firms(request: HttpRequest) -> list[tuple[Firm, dict[str, RecipientRole]]]:
    """Read companies, ticked people and their To/Cc/Bcc roles from a single Step-1 POST."""
    result: list[tuple[Firm, dict[str, RecipientRole]]] = []
    seen: set[Firm] = set()
    for raw in request.POST.getlist("company"):
        index_str, sep, token = raw.partition(":")
        if not sep or not index_str.isdecimal():
            continue
        firm = _firm_from_token(token)
        if firm is None or firm in seen:
            continue
        seen.add(firm)
        idx = int(index_str)
        roles: dict[str, RecipientRole] = {}
        for key in request.POST.getlist(f"pick-{idx}"):
            raw_role = request.POST.get(f"role-{idx}-{key}", RecipientRole.TO)
            role = RecipientRole(raw_role) if raw_role in RecipientRole.values else RecipientRole.TO
            roles[key] = role
        result.append((firm, roles))
    return result


def _validate_step1(
    firms_roles: Sequence[tuple[Firm, dict[str, RecipientRole]]],
) -> list[str]:
    errors: list[str] = []
    any_selected = False
    for firm, roles in firms_roles:
        if not roles:
            continue
        picked_items = [item for item in picked_with_roles(firm, roles) if not item.person.refused]
        if not picked_items:
            continue
        any_selected = True
        try:
            operations.validate_addressees(firm, picked_items)
        except ValidationError as refusal:
            errors.extend(f"{firm.name}: {message}" for message in refusal.messages)
    if not any_selected:
        errors.append(_("Choose at least one person."))
    return errors


def _add_form_for(request: HttpRequest, index: int) -> ContactForm:
    fields = ("address", "name", "domain_confirmed")
    keys = ("add_address", "add_name", "add_domain")
    data = {
        field: request.POST.get(f"{key}-{index}", "")
        for field, key in zip(fields, keys, strict=True)
    }
    return ContactForm(data)


def _save_inline_contact(
    request: HttpRequest,
    firm: Firm,
    form: ContactForm,
    roles: dict[str, RecipientRole],
) -> ContactForm | None:
    if form.is_valid():
        chosen = next(
            (
                person
                for person in offered(firm).everyone
                if person.address == form.cleaned_data["address"] and person.key in roles
            ),
            None,
        )
        try:
            contact = operations.add_contact(_platform(request), firm, form.entry())
        except DomainError as refusal:
            form.add_error(refusal.field, refusal.messages)
        else:
            role = roles.pop(chosen.key) if chosen is not None else RecipientRole.TO
            roles[f"contact-{contact.pk}"] = role
            messages.success(
                request, _("%(name)s added.") % {"name": contact.name or contact.address}
            )
            return None
    form.asks_about_domain = "domain_confirmed" in form.errors or bool(
        form.data.get("domain_confirmed")
    )
    return form


def _append_firm(
    firms_roles: list[tuple[Firm, dict[str, RecipientRole]]],
    extra: Firm | None,
    plants: Sequence[tuple[str, str]],
) -> HttpResponse:
    if extra is not None and extra not in dict(firms_roles) and len(firms_roles) < MOST_FIRMS:
        firms_roles.append((extra, default_selection(extra)))
    query = encode_firms(dict(firms_roles), plants=plants)
    return redirect(f"{reverse('admin:workspace_email_people')}?{query}")


@require_http_methods(["GET", "POST"])
def people(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    plants = _chosen_plants(request)
    errors: list[str] = []
    add_forms: dict[int, ContactForm] = {}
    search = request.GET.get("q", "").strip()[:200]
    try:
        asked_map, explicit = _asked_firms_raw(request)
    except ValidationError as refusal:
        messages.error(request, " ".join(refusal.messages))
        return redirect("admin:workspace_email_people")

    if request.method == "POST":
        action = request.POST.get("action", "continue")
        firms_roles = _posted_firms(request) or list(asked_map.items())
        if action.startswith("add:"):
            raw_idx = action.split(":", 1)[1]
            target_idx = int(raw_idx) if raw_idx.isdecimal() else -1
            if not 0 <= target_idx < len(firms_roles):
                raise Http404
            firm, roles = firms_roles[target_idx]
            if failed := _save_inline_contact(
                request, firm, _add_form_for(request, target_idx), roles
            ):
                add_forms[target_idx] = failed
            else:
                query = encode_firms(dict(firms_roles), plants=plants)
                return redirect(f"{reverse('admin:workspace_email_people')}?{query}")
        elif action == "search":
            search = request.POST.get("q", "").strip()[:200]
        elif action.startswith("add_firm:"):
            return _append_firm(firms_roles, _firm_from_token(action.split(":", 1)[1]), plants)
        elif action == "add_typed":
            typed_form = FirmForm({"name": request.POST.get("new_company", "")})
            if typed_form.is_valid():
                return _append_firm(firms_roles, Firm(typed_form.cleaned_data["name"]), plants)
            errors.append(_("Enter the company name."))
        else:
            errors = _validate_step1(firms_roles)
            if not errors:
                chosen_map = {firm: roles for firm, roles in firms_roles if roles}
                query = encode_firms(chosen_map, plants=plants)
                target_view = (
                    "admin:workspace_email_comparison"
                    if plants or any(comparable_plants(firm).exists() for firm in chosen_map)
                    else "admin:workspace_email_text"
                )
                return redirect(f"{reverse(target_view)}?{query}")
        asked_items = firms_roles
    else:
        asked_items = [
            (firm, roles if firm in explicit else default_selection(firm))
            for firm, roles in asked_map.items()
        ]

    asked_firms_set = {firm for firm, _ in asked_items}
    matches = find_firms(search) if search else []
    groups = [
        _group(index, firm, roles, add_forms.get(index))
        for index, (firm, roles) in enumerate(asked_items)
    ]
    timezone.localdate()
    return site.workspace_response(
        request,
        SECTION,
        _("To whom?"),
        {
            "groups": groups,
            "somebody": any(group.has_company_people for group in groups),
            "selection_summary": _selection_summary(groups),
            "same_choice": encode_firms(dict(asked_items), plants=plants) if asked_items else "",
            "plants": plants,
            "search": search,
            "matches": matches,
            "found": [
                (found, firm_query(found), firm_token(found))
                for found in matches
                if found not in asked_firms_set
            ],
            "more_firms": len(groups) < MOST_FIRMS,
            "errors": errors,
            "firm_form": FirmForm(),
        },
        status=400 if request.method == "POST" and (errors or add_forms) else 200,
        template="email_people",
    )


def _picked_addressees(request: HttpRequest) -> tuple[list[Addressee], list[NotWritten]]:
    """Whom we may write to (with roles), and who refuses."""
    addressees: list[Addressee] = []
    for firm, roles in _asked_firms(request).items():
        addressees += picked_with_roles(firm, roles)
    return (
        [item for item in addressees if not item.person.refused],
        refusing(item.person for item in addressees),
    )


def _firms_of(addressees: Sequence[Addressee]) -> list[Firm]:
    return list(dict.fromkeys(item.person.firm for item in addressees))


def _written_to(addressees: Sequence[Addressee]) -> str:
    """The line above the second step."""
    firms = _firms_of(addressees)
    firm_names = ", ".join(firm.name for firm in firms)
    if len(firms) == 1:
        parts = [
            ", ".join(item.person.label for item in addressees if item.role == RecipientRole.TO)
        ]
        if cc_names := [item.person.label for item in addressees if item.role == RecipientRole.CC]:
            parts.append(f"{_('Cc')}: {', '.join(cc_names)}")
        if bcc_names := [
            item.person.label for item in addressees if item.role == RecipientRole.BCC
        ]:
            parts.append(f"{_('Bcc')}: {', '.join(bcc_names)}")
        return f"{' · '.join(p for p in parts if p)} · {firm_names}"
    count = len(firms)
    label = ngettext("%(count)s company", "%(count)s companies", count) % {"count": count}
    return f"{label} · {firm_names}"


def _same_people(request: HttpRequest) -> str:
    return urlencode(_asked(request))


def plant_field(firm: Firm) -> str:
    """Names the company, so its plant is never asked of another one."""
    return f"plant-{firm.tenant_id}"


def _chosen_plants(request: HttpRequest) -> list[tuple[str, str]]:
    return [(key, request.GET[key]) for key in request.GET if key.startswith("plant-")]


def _same_plants(request: HttpRequest) -> str:
    plants = urlencode(_chosen_plants(request))
    return f"&{plants}" if plants else ""


def _same_choice(request: HttpRequest) -> str:
    return _same_people(request) + _same_plants(request)


def _first_step(request: HttpRequest) -> str:
    return f"{reverse('admin:workspace_email_people')}?{_same_choice(request)}"


@dataclass(frozen=True)
class KindChoice:
    label: str
    explanation: str
    address: str | None
    chosen: bool
    reads_long: bool


def kind_choices(
    request: HttpRequest, addressees: Sequence[Addressee], chosen_kind: OutreachKind
) -> list[KindChoice]:
    """The kinds of mail for the same choice; one that cannot go to them has no address."""
    firms = _firms_of(addressees)
    offer = (
        (_("Price, period and terms, with a PDF"), "email_offer")
        if len(firms) == 1
        else (_("Goes to one company; choose one in step 1"), None)
    )
    kinds = [
        (OutreachKind.OFFER, _("Offer"), *offer),
        (OutreachKind.OWN_TEXT, _("Your own text"), _("An empty page"), "email_text"),
    ]
    if any(comparable_plants(firm).exists() for firm in firms):
        explanation = _("The KGÜP beside our forecast, hour by hour")
        kinds.insert(0, (OutreachKind.COMPARISON, _("Comparison"), explanation, "email_comparison"))
    query = _same_choice(request)
    return [
        KindChoice(
            label,
            explanation,
            f"{reverse(f'admin:workspace_{page}')}?{query}" if page else None,
            kind == chosen_kind,
            # One plant is read in seconds.
            reads_long=kind == OutreachKind.COMPARISON and len(firms) > 1,
        )
        for kind, label, explanation, page in kinds
    ]


def _starting_text(introduced: Plant | None) -> dict[str, str]:
    if introduced is None:
        return {}
    today = departure.local(timezone.now()).date()
    return introduction(introduced.name, reads_plan=reads_plan(introduced, today))


def _drop_firms_without_to(
    addressees: Sequence[Addressee],
) -> tuple[list[Addressee], list[NotWritten]]:
    by_firm: dict[Firm, list[Addressee]] = {}
    for item in addressees:
        by_firm.setdefault(item.person.firm, []).append(item)
    kept, dropped = [], []
    for firm, group in by_firm.items():
        if has_company_to(group):
            kept.extend(group)
        else:
            shown = [i.person for i in group if not i.person.own] or [i.person for i in group]
            dropped.append(
                NotWritten(
                    firm.name,
                    ", ".join(p.label for p in shown),
                    _("Choose at least one recipient in To."),
                )
            )
    return kept, dropped


@require_http_methods(["GET", "POST"])
def new_text(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    try:
        everyone, refused = _picked_addressees(request)
    except ValidationError as refusal:
        messages.error(request, " ".join(refusal.messages))
        return redirect("admin:workspace_email_people")
    deduped = one_mail_each(everyone)
    addressees, missing_to = _drop_firms_without_to(deduped)
    left = [*refused, *without_a_second_mail(everyone), *missing_to]
    if not addressees:
        messages.error(request, _("Choose at least one recipient in To."))
        return redirect(_first_step(request))
    firm, *others = _firms_of(addressees)
    plants = Plant.objects.none() if others else comparable_plants(firm)
    asked = request.GET.get("introduce", "")
    introduced = next((plant for plant in plants if str(plant.pk) == asked), None)
    form = OwnTextForm(
        form_data(request),
        # An introduction is written because the figures cannot be sent.
        plants=plants.none() if introduced else plants,
        initial={"submission": uuid.uuid4(), **_starting_text(introduced)},
    )

    def write() -> HttpResponse:
        data = form.cleaned_data
        going, left_then = people_shown(request.POST.get("people", ""), _asked_firms(request))
        plant = data.get("plant")
        written = operations.write_drafts(
            _platform(request),
            data["submission"],
            going,
            data["subject"],
            data["message"],
            comparison=last_month_of(plant, timezone.now(), to_a_user=uses_us(firm))
            if plant
            else None,
        )
        leave_out(request, written, left_then)
        return redirect("admin:workspace_email_look", submission=written)

    return submitted(request, form, write) or form_page(
        site,
        request,
        "email_text",
        _("What do we send?"),
        {
            "form": form,
            "written_to": _written_to(addressees),
            "people": seal_people(addressees, left),
            "left": left,
            "back": _first_step(request),
            "kinds": kind_choices(request, everyone, OutreachKind.OWN_TEXT),
        },
        section=SECTION,
    )


def hints_of(mail: OutreachMail) -> Hints:
    return hints(f"{mail.subject}\n{mail.message}\n{mail.closing}")


def _draft_rows(offered_batch: operations.Offer) -> list[DraftRow]:
    now, unopened = timezone.now(), {mail.pk for mail in offered_batch.unopened}
    ours, refused = _recipient_flags(offered_batch.mails)
    return [
        DraftRow(mail, now, ours, refused, opened=mail.pk not in unopened)
        for mail in offered_batch.mails
    ]


def _places(mails: int, soon: datetime, workday: datetime) -> dict[str, object]:
    """Which day still has room for all of them."""
    left = {"soon": operations.places_left(soon), "workday": operations.places_left(workday)}
    fits = [when for when, places in left.items() if places >= mails]
    return {"places": left, "fits": fits, "daily_mails": operations.DAILY_MAILS}


def _drafts_or_result(submission: uuid.UUID) -> list[OutreachMail] | HttpResponse:
    mails = list(_mails().filter(submission=submission).order_by("pk"))
    if not mails:
        raise Http404
    waiting = [mail for mail in mails if mail.status == OutreachStatus.DRAFT]
    return waiting or _result(mails)


def _result(mails: Sequence[OutreachMail]) -> HttpResponse:
    if len(mails) == 1:
        return redirect("admin:workspace_email", mail_id=mails[0].pk)
    return redirect("admin:workspace_emails")


@require_http_methods(["GET", "POST"])
def edit_recipients(
    request: HttpRequest,
    submission: uuid.UUID,
    mail_id: int,
    *,
    site: PlatformAdminSite,
) -> HttpResponse:
    """Edit the To/Cc/Bcc recipients of a single draft without retyping the mail or offer."""
    waiting = _drafts_or_result(submission)
    if isinstance(waiting, HttpResponse):
        return waiting
    mail = next((item for item in waiting if item.pk == mail_id), None)
    if mail is None:
        raise Http404
    if mail.workspace_deleted:
        messages.error(request, _("This workspace was deleted. Delete the draft instead."))
        return redirect("admin:workspace_email_look", submission=submission)
    firm = firm_of(mail)
    by_address = {person.address: person for person in offered(firm).everyone}
    dropped_notes: list[str] = []
    initial_roles: dict[str, RecipientRole] = {}
    for row in recipients_of(mail):
        if (person := by_address.get(row.address.lower())) is None:
            dropped_notes.append(
                _("%(address)s no longer belongs to the company's people.")
                % {"address": row.address}
            )
        elif person.refused:
            dropped_notes.append(
                _("%(address)s does not want our emails.") % {"address": row.address}
            )
        else:
            initial_roles[person.key] = RecipientRole(row.role)

    errors: list[str] = []
    add_form: ContactForm | None = None
    selected = initial_roles
    reminder_roles = (
        offers.offer_recipient_roles(mail) if mail.kind == OutreachKind.REMINDER else None
    )

    if request.method == "POST":
        action = request.POST.get("action", "save")
        posted = _posted_firms(request)
        selected = posted[0][1] if posted else {}
        if action == "add:0":
            if reminder_roles is not None:
                errors = [str(offers.REMINDER_RECIPIENTS_ERROR)]
            else:
                add_form = _save_inline_contact(request, firm, _add_form_for(request, 0), selected)
        else:
            errors = _validate_step1([(firm, selected)])
            if not errors:
                chosen = [
                    item for item in picked_with_roles(firm, selected) if not item.person.refused
                ]
                try:
                    operations.update_recipients(_platform(request), submission, mail.pk, chosen)
                except ValidationError as refusal:
                    errors = list(refusal.messages)
                else:
                    messages.success(request, _("Recipients updated."))
                    return redirect("admin:workspace_email_look", submission=submission)

    group = _group(0, firm, selected, add_form, fixed_roles=reminder_roles)
    return site.workspace_response(
        request,
        SECTION,
        _("Change recipients"),
        {
            "group": group,
            "selection_summary": _selection_summary([group]),
            "mail": mail,
            "submission": submission,
            "dropped_notes": dropped_notes,
            "errors": errors,
            "back": reverse("admin:workspace_email_look", args=(submission,)),
        },
        status=400 if request.method == "POST" and (errors or add_form) else 200,
        template="email_draft_people",
    )


@require_http_methods(["GET", "POST"])
def edit_text(
    request: HttpRequest,
    submission: uuid.UUID,
    mail_id: int | None = None,
    *,
    site: PlatformAdminSite,
) -> HttpResponse:
    waiting = _drafts_or_result(submission)
    if isinstance(waiting, HttpResponse):
        return waiting
    look_page = reverse("admin:workspace_email_look", args=(submission,))
    if mail_id is not None:
        waiting = [mail for mail in waiting if mail.pk == mail_id]
    if not waiting or operations.texts_differ(waiting):
        return redirect(look_page)
    if waiting[0].kind in (OutreachKind.OFFER, OutreachKind.REMINDER):
        raise Http404
    form_class = ClosingTextForm if waiting[0].kind == OutreachKind.COMPARISON else TextForm
    form = form_class(
        form_data(request),
        initial={
            "submission": submission,
            "subject": waiting[0].subject,
            "message": waiting[0].message,
            "closing": waiting[0].closing,
        },
    )

    def rewrite() -> HttpResponse:
        data = form.cleaned_data
        rewritten = operations.rewrite_drafts(
            _platform(request),
            submission,
            data["subject"],
            data["message"],
            closing=data.get("closing", ""),
            mail_id=mail_id,
        )
        if mail_id is not None:
            return redirect("admin:workspace_email_draft", submission=rewritten, mail_id=mail_id)
        return redirect("admin:workspace_email_look", submission=rewritten)

    all_addressees = [item for mail in waiting for item in addressees_of(mail)]
    return submitted(request, form, rewrite) or form_page(
        site,
        request,
        "email_text",
        _("What do we send?"),
        {
            "form": form,
            "written_to": _written_to(all_addressees),
            "back": look_page
            if mail_id is None
            else reverse("admin:workspace_email_draft", args=(submission, mail_id)),
        },
        section=SECTION,
    )


@require_http_methods(["GET", "POST"])
def look(request: HttpRequest, submission: uuid.UUID, *, site: PlatformAdminSite) -> HttpResponse:
    waiting = _drafts_or_result(submission)
    if isinstance(waiting, HttpResponse):
        if request.method == "POST":
            messages.info(request, _("This email was sent before; nothing is sent twice."))
        return waiting
    copy_wanted = request.POST.get("action") == "copy"
    send_form = ReminderSendForm if waiting[0].kind == OutreachKind.REMINDER else SendForm
    form = (SeenForm if copy_wanted else send_form)(form_data(request))

    def send() -> HttpResponse:
        seen, access = form.cleaned_data["seen"], _platform(request)
        if copy_wanted:
            if copy := operations.send_copy(access, submission, seen):
                copy_address = recipients_of(copy)[0].address
                messages.success(
                    request, _("The copy goes to %(address)s.") % {"address": copy_address}
                )
            return redirect("admin:workspace_email_look", submission=submission)
        planned = operations.plan_mails(
            access, submission, seen, operations.When(form.cleaned_data["when"])
        )
        if not planned:
            messages.info(request, _("This email was sent before; nothing is sent twice."))
        return _result(planned or waiting)

    if response := submitted(request, form, send):
        return response
    now, sender = timezone.now(), _sender()
    offered_batch = operations.offer(waiting, sender, now)
    soon = departure.soon(now)
    copy = (
        OutreachMail.objects.filter(copy_of__in=waiting)
        .prefetch_related("recipients")
        .order_by("-pk")
        .first()
    )
    rows = _draft_rows(offered_batch)
    only_label = ""
    if len(waiting) == 1:
        sole = rows[0].recipients
        only_label = (sole[0].name or sole[0].address) if len(sole) == 1 else waiting[0].firm_name
    recipient_summary = _count_summary(
        sum(len(row.to) for row in rows),
        sum(len(row.cc) for row in rows),
        sum(len(row.bcc) for row in rows),
    )
    return site.workspace_response(
        request,
        SECTION,
        _("Look and send"),
        {
            "form": form,
            "submission": submission,
            "mails": rows,
            "recipient_summary": recipient_summary,
            "texts_differ": operations.texts_differ(waiting),
            "unopened": len(offered_batch.unopened),
            "left": left_out(request, submission),
            "subject": waiting[0].subject,
            "kind": waiting[0].kind,
            "table": waiting[0].comparison_id,
            "only": only_label,
            "seen": offered_batch.seen,
            "files": [file.name for file in offered_batch.composed.files],
            "offer": getattr(waiting[0], "offer", None),
            "reminded": getattr(waiting[0], "reminded_offer", None),
            "soon": departure_text(soon, now),
            **_places(len(waiting), soon, offered_batch.workday),
            "after_the_morning": departure.after_the_morning(now + departure.TIME_TO_STOP)
            != departure.local(now + departure.TIME_TO_STOP),
            "workday": departure_text(offered_batch.workday, now),
            "workday_date": offered_batch.workday.date(),
            "hints": hints_of(waiting[0]),
            "copy_offered": not waiting[0].for_the_team_only,
            "copy": _rows([copy])[0] if copy else None,
            "sender": sender,
            "connected": mailbox.connected(),
        },
        status=400 if request.method == "POST" else 200,
        template="email_look",
    )


@require_POST
def delete_drafts(
    request: HttpRequest, submission: uuid.UUID, mail_id: int | None = None
) -> HttpResponse:
    try:
        deleted = operations.delete_drafts(_platform(request), submission, mail_id)
    except ValidationError as refusal:
        messages.error(request, " ".join(refusal.messages))
        return redirect("admin:workspace_emails")
    if mail_id is not None and operations.drafts(submission).exists():
        return redirect("admin:workspace_email_look", submission=submission)
    kept = [] if deleted else list(_mails().filter(submission=submission).order_by("pk"))
    if not kept:
        messages.success(request, _("The draft was deleted."))
        return redirect("admin:workspace_emails")
    leaves = next((mail.planned_at for mail in kept if mail.transmit_started_at is None), None)
    if leaves is None:
        messages.error(request, _("Not deleted: this email had already begun to leave."))
    else:
        text = _("Not deleted: this email is no longer a draft. It leaves %(time)s; stop it here.")
        messages.error(request, text % {"time": departure_text(leaves, timezone.now())})
    return _result(kept)


@xframe_options_sameorigin
@csp_override(PREVIEW_POLICY)
def _preview(_request: HttpRequest, html: str) -> HttpResponse:
    return HttpResponse(_LINK_TARGET.sub("", html))


@require_GET
def draft_preview(request: HttpRequest, submission: uuid.UUID) -> HttpResponse:
    mail = operations.drafts(submission).prefetch_related("recipients__contact").first()
    if mail is None:
        raise Http404
    return _preview(request, operations.offer([mail], _sender(), timezone.now()).composed.html)


@require_GET
def mail_preview(request: HttpRequest, mail_id: int) -> HttpResponse:
    mail = get_object_or_404(OutreachMail.objects.exclude(html=""), pk=mail_id)
    return _preview(request, mail.html)


def unrefused_company_recipients(mail: OutreachMail) -> list[OutreachRecipient]:
    rows = company_recipients(mail)
    refusing = refused_among([row.address for row in rows])
    return [row for row in rows if row.address not in refusing]


@require_http_methods(["GET", "POST"])
def mail_page(request: HttpRequest, mail_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    mail = get_object_or_404(_mails(), pk=mail_id)
    if mail.status == OutreachStatus.DRAFT:
        return redirect("admin:workspace_email_look", submission=mail.submission)
    transmitted = mail.status in TRANSMITTED
    if transmitted and mail.kind == OutreachKind.OFFER:
        return redirect("admin:workspace_email_offer_answer", mail_id=mail.pk)
    company = company_recipients(mail) if transmitted else []
    unrefused = unrefused_company_recipients(mail) if transmitted else []
    form = OutcomeForm(
        form_data(request),
        recipients=company,
        unrefused=unrefused,
        initial={"outcome": mail.outcome, "note": mail.note},
    )

    def record() -> HttpResponse:
        chosen_outcome = form.cleaned_data["outcome"]
        operations.record_outcome(
            _platform(request),
            mail.pk,
            OutreachOutcome(chosen_outcome) if chosen_outcome else None,
            form.cleaned_data["note"],
            refused_ids=form.refused_ids(),
            refused_by=form.refusal_source(),
            refused_at=form.cleaned_data["refused_at"],
        )
        messages.success(request, _("Saved."))
        return redirect("admin:workspace_email", mail_id=mail.pk)

    if transmitted and (response := submitted(request, form, record)):
        return response
    return site.workspace_response(
        request,
        SECTION,
        mail.subject,
        {
            "row": _rows([mail])[0],
            "firm": firm_of(mail),
            "firm_query": firm_query(firm_of(mail)),
            "form": form if transmitted else None,
            "file": mail.files.values_list("name", flat=True).first(),
            "reminded": getattr(mail, "reminded_offer", None),
            "table_sendable": transmitted
            and mail.kind != OutreachKind.TABLE
            and mail.comparison_id is not None
            and not mail.workspace_deleted,
        },
        status=400 if request.method == "POST" else 200,
        template="email",
    )


@require_POST
def stop(request: HttpRequest) -> HttpResponse:
    mail_ids = [int(value) for value in request.POST.getlist("mail") if value.isdecimal()]
    try:
        stopped, late = operations.stop(_platform(request), mail_ids)
    except ValidationError as refusal:
        messages.error(request, " ".join(refusal.messages))
        return redirect("admin:workspace_emails")
    if stopped:
        messages.success(
            request,
            ngettext(
                "Stopped. The email waits as a draft.",
                "%(count)s emails stopped. They wait as drafts.",
                len(stopped),
            )
            % {"count": len(stopped)},
        )
    if late:
        messages.error(request, _("Too late: the email had already left."))
    if len(mail_ids) == 1:
        return redirect("admin:workspace_email", mail_id=mail_ids[0])
    return redirect("admin:workspace_emails")


def firm_response(
    request: HttpRequest, firm: Firm, *, site: PlatformAdminSite, **plant: object
) -> HttpResponse:
    members = team(firm)
    mails = firm.mails().select_related("offer").prefetch_related("recipients__contact")
    mails = mails.exclude(status=OutreachStatus.DRAFT).order_by("-planned_at", "-pk")
    return site.workspace_response(
        request,
        SECTION,
        firm.name,
        {
            "firm": firm,
            "firm_query": firm_query(firm),
            "mails": _rows(list(mails[:PAGE_SIZE])),
            "team": members,
            "contacts": outsiders(firm, members),
            **plant,
        },
        template="email_firm",
    )


@require_GET
def firm_page(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    return firm_response(request, _chosen_firm(request), site=site)


@require_POST
def contact_deletion(request: HttpRequest, contact_id: int) -> HttpResponse:
    contact = get_object_or_404(Contact.objects.select_related("tenant"), pk=contact_id)
    tenant = contact.tenant
    firm = Firm(tenant.name, tenant.pk) if tenant else Firm(contact.firm_name)
    _done(
        request,
        partial(operations.delete_contact, _platform(request), contact.pk),
        _("The person was deleted."),
    )
    return redirect(f"{reverse('admin:workspace_email_firm')}?{firm_query(firm)}")


@require_http_methods(["GET", "POST"])
def sender_page(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    sender = _sender()
    fields = ("name", "phone", "address", "trade_name", "registration_number")
    form = SenderForm(
        form_data(request), initial={field: getattr(sender, field, "") for field in fields}
    )

    def save() -> HttpResponse:
        operations.save_sender(_platform(request), form.signature())
        messages.success(request, _("Saved."))
        return redirect("admin:workspace_email_sender")

    return submitted(request, form, save) or form_page(
        site,
        request,
        "email_sender",
        _("Sender"),
        {
            "form": form,
            "sender": sender,
            "mailbox": mailbox.address(),
            "connected": mailbox.connected(),
        },
        section=SECTION,
    )


@dataclass(frozen=True)
class RefusalRow:
    refusal: MailRefusal
    withdrawal: RefusalWithdrawalForm
    last_day: date | None = None
    late: bool = False


def _refusals_response(
    request: HttpRequest,
    *,
    site: PlatformAdminSite,
    failed_id: int | None = None,
    failed: RefusalWithdrawalForm | None = None,
    add_form: RefusalForm | None = None,
) -> HttpResponse:
    def row(refusal: MailRefusal) -> RefusalRow:
        opened = failed if refusal.pk == failed_id else None
        shown = RefusalWithdrawalForm(initial={"revision": refusal.revision})
        last_day = last_day_to_enter(refusal.refused_at) if refusal.to_enter else None
        late = last_day is not None and last_day < timezone.localdate()
        return RefusalRow(refusal, opened or shown, last_day, late)

    rows = MailRefusal.objects.select_related("recipient", "entered_by")
    done = Paginator(rows.exclude(TO_ENTER).order_by("-refused_at", "-pk"), PAGE_SIZE)
    page = done.get_page(request.GET.get("page"))
    firm = _refusing_firm(request)
    return site.workspace_response(
        request,
        SECTION,
        _("People who want no emails"),
        {
            # The oldest has the nearest last day.
            "waiting": [row(refusal) for refusal in rows.filter(TO_ENTER).order_by("refused_at")],
            "page_obj": page,
            "done": [row(refusal) for refusal in page],
            "done_open": "page" in request.GET or failed is not None,
            "firm": firm,
            "firm_query": firm_query(firm) if firm else "",
            "add_form": add_form or RefusalForm(known=known_addresses(firm) if firm else ()),
        },
        status=400 if failed or add_form else 200,
        template="email_refusals",
    )


def _refusing_firm(request: HttpRequest) -> Firm | None:
    return next(iter(_asked_firms(request)), None)


@require_http_methods(["GET", "POST"])
def refusals(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    """The list; a POST adds one address, or those of the firm in the address of the page."""
    if request.method == "GET":
        return _refusals_response(request, site=site)
    firm = _refusing_firm(request)
    form = RefusalForm(request.POST, known=known_addresses(firm) if firm else ())

    def add() -> HttpResponse:
        data = form.cleaned_data
        source = RefusalSource(data["source"])
        operations.add_refusals(
            _platform(request), form.chosen(), source, data["refused_at"], data["note"], firm=firm
        )
        messages.success(request, _("Saved."))
        return redirect("admin:workspace_email_refusals")

    return submitted(request, form, add) or _refusals_response(request, site=site, add_form=form)


@require_POST
def refusal_entered(request: HttpRequest, refusal_id: int) -> HttpResponse:
    get_object_or_404(MailRefusal, pk=refusal_id)
    form = EnteredForm(request.POST)
    if not form.is_valid():
        raise Http404
    enter = partial(
        operations.enter_refusal,
        _platform(request),
        refusal_id,
        revision=form.cleaned_data["revision"],
    )
    _done(request, enter, _("Saved."))
    return redirect("admin:workspace_email_refusals")


@require_POST
def withdraw_refusal(
    request: HttpRequest, refusal_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    get_object_or_404(MailRefusal, pk=refusal_id)
    form = RefusalWithdrawalForm(request.POST)

    def withdraw() -> HttpResponse:
        operations.withdraw_refusal(
            _platform(request),
            refusal_id,
            form.cleaned_data["note"],
            revision=form.cleaned_data["revision"],
        )
        messages.success(request, _("The refusal was withdrawn."))
        return redirect("admin:workspace_email_refusals")

    if response := submitted(request, form, withdraw):
        return response
    return _refusals_response(request, site=site, failed_id=refusal_id, failed=form)


def _guarded(view: Callable[..., HttpResponse], site: PlatformAdminSite) -> Any:
    """The pages show people of every company: a passkey opens them, a support visit never does."""

    def refuse(request: HttpRequest, refusal: str) -> HttpResponse:
        return site.workspace_response(
            request, SECTION, _("Emails"), {"refusal": refusal}, status=403, template="email_closed"
        )

    def guarded(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        user = cast(User, request.user)
        if not holds_passkey(user):
            return refuse(request, _("Emails open only with a passkey."))
        if not has_console_passkey_proof(request):
            return site.demand_confirmation(request, cancel=reverse("admin:index"))
        if has_live_support_visit(user.pk):
            return refuse(request, _("End the active support visit before opening emails."))
        return view(request, *args, **kwargs)

    return update_wrapper(guarded, view)


type Pages = tuple[tuple[str, Callable[..., HttpResponse], str], ...]


def routes(site: PlatformAdminSite, *more: Pages) -> Pages:
    pages = (*_pages(site), *chain(*more))
    return tuple((path, _guarded(view, site), name) for path, view, name in pages)


def _pages(site: PlatformAdminSite) -> Pages:
    draft = "emails/drafts/<uuid:submission>/"
    mail = "emails/<int:mail_id>/"
    contact = "emails/contacts/<int:contact_id>/"
    return (
        ("emails/", partial(index, site=site), "workspace_emails"),
        ("emails/sent/", partial(sent, site=site), "workspace_emails_sent"),
        ("emails/stop/", stop, "workspace_emails_stop"),
        ("emails/people/", partial(people, site=site), "workspace_email_people"),
        ("emails/text/", partial(new_text, site=site), "workspace_email_text"),
        (draft, partial(look, site=site), "workspace_email_look"),
        (f"{draft}text/", partial(edit_text, site=site), "workspace_email_edit"),
        (
            f"{draft}<int:mail_id>/people/",
            partial(edit_recipients, site=site),
            "workspace_email_draft_people",
        ),
        (f"{draft}preview/", draft_preview, "workspace_email_draft_preview"),
        (f"{draft}deletion/", delete_drafts, "workspace_email_draft_deletion"),
        (mail, partial(mail_page, site=site), "workspace_email"),
        (f"{mail}preview/", mail_preview, "workspace_email_preview"),
        ("emails/company/", partial(firm_page, site=site), "workspace_email_firm"),
        (f"{contact}deletion/", contact_deletion, "workspace_email_contact_deletion"),
        ("emails/sender/", partial(sender_page, site=site), "workspace_email_sender"),
        ("emails/refusals/", partial(refusals, site=site), "workspace_email_refusals"),
        (
            "emails/refusals/<int:refusal_id>/entered/",
            refusal_entered,
            "workspace_email_refusal_entered",
        ),
        (
            "emails/refusals/<int:refusal_id>/withdraw/",
            partial(withdraw_refusal, site=site),
            "workspace_email_refusal_withdraw",
        ),
    )
