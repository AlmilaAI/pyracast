import re
import uuid
from collections.abc import Callable, Sequence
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
from django.utils.translation import gettext_lazy, ngettext
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.csp import csp_override
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from pyracast.accounts.authorization import Platform
from pyracast.accounts.console_proof import has_console_passkey_proof
from pyracast.accounts.models import Tenant
from pyracast.accounts.security import holds_passkey
from pyracast.accounts.support import has_live_support_visit
from pyracast.outreach import departure, mailbox, operations
from pyracast.outreach.comparisons import comparable_plants, last_month_of, uses_us
from pyracast.outreach.composition import address_source
from pyracast.outreach.models import (
    TRANSMITTED,
    Contact,
    ContactReason,
    HeldBack,
    MailRefusal,
    OfferState,
    OutreachKind,
    OutreachMail,
    OutreachOutcome,
    OutreachStatus,
    SenderDetails,
)
from pyracast.outreach.people import (
    Firm,
    NotWritten,
    Person,
    find_firms,
    firm_of,
    greeting_of_all,
    one_mail_each,
    outsiders,
    person_of,
    picked,
    refusing,
    team,
    without_a_second_mail,
)
from pyracast.outreach.plans import reads_plan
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
    FirmForm,
    OutcomeForm,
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
# The lowest fines of the year in TL, written to addresses found on the web and without İYS.
PERSONAL_DATA_FINES = {2026: "256.357", 2027: "327.701"}
REGISTER_FINES = {2026: "28.620", 2027: "36.584"}
REFUSAL_REPORT_WORKDAYS = 3
PREVIEW_POLICY = {
    "default-src": ["'none'"],
    "style-src": ["'unsafe-inline'"],
    "frame-ancestors": ["'self'"],
}
_LINK_TARGET = re.compile(r' href="[^"]*"')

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
    HeldBack.RESTORED: gettext_lazy(
        "The database was restored. This email may have left already; check the mailbox's "
        "sent folder first."
    ),
}


def state_of(mail: OutreachMail) -> State:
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
    if mail.outcome:
        return outcomes[OutreachOutcome(mail.outcome)]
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


@dataclass(frozen=True)
class MailRow:
    mail: OutreachMail
    now: datetime

    @property
    def who(self) -> str:
        return self.mail.recipient_name or self.mail.address

    @property
    def state(self) -> State:
        return state_of(self.mail)

    @property
    def departure(self) -> str:
        return departure_text(self.mail.planned_at, self.now) if self.mail.planned_at else ""

    @property
    def stoppable(self) -> bool:
        return self.mail.transmit_started_at is None

    @property
    def reason(self) -> str:
        return str(HELD_BACK[self.mail.held_back]) if self.mail.held_back else ""


@dataclass(frozen=True)
class DraftRow(MailRow):
    """One of the mails that leave together."""

    opened: bool

    @property
    def figures(self) -> str:
        if (comparison := self.mail.comparison) is None:
            return ""
        return f"{comparison.plant_name}, {comparison.statement['blocks'][0]['title']}"

    @property
    def address_source(self) -> str:
        return address_source(self.mail)


def _rows(mails: Sequence[OutreachMail]) -> list[MailRow]:
    now = timezone.now()
    return [MailRow(mail, now) for mail in mails]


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
    return OutreachMail.objects.filter(copy_of=None).select_related("offer")


def _fine(fines: dict[int, str], today: date) -> dict[str, object]:
    year = today.year if today.year in fines else max(fines)
    return {"year": year, "amount": fines[year]}


def firm_query(firm: Firm) -> str:
    return urlencode({"firm": firm.tenant_id} if firm.tenant_id else {"name": firm.name})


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
    return [(key, value) for key, value in query if key in ("firm", "name", "to")]


def _asked_firms(request: HttpRequest) -> dict[Firm, set[str]]:
    """In the address each company stands before the keys of its chosen people."""
    firms: dict[Firm, set[str]] = {}
    firm = None
    for key, value in _asked(request):
        if key != "to":
            firm = _named_firm(key, value)
            if firm is not None:
                firms.setdefault(firm, set())
        elif firm is not None:
            firms[firm].add(value)
    if len(firms) > MOST_FIRMS:
        raise Http404
    return firms


def _chosen_firm(request: HttpRequest) -> Firm:
    for firm in _asked_firms(request):
        return firm
    raise Http404


@require_GET
def index(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    now = timezone.now()
    leaving = _mails().filter(status__in=(OutreachStatus.PLANNED, OutreachStatus.SENDING))
    recent = _mails().filter(status__in=TRANSMITTED, finished_at__gte=now - RECENT)
    context = {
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
        "refusals": MailRefusal.objects.count(),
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
class PeopleOfFirm:
    """One group of the first step."""

    firm: Firm
    team: list[Person]
    contacts: list[Person]
    selected: set[str]

    @property
    def team_selectable(self) -> bool:
        return any(not member.refused for member in self.team)


def _group(firm: Firm, selected: set[str]) -> PeopleOfFirm:
    members = team(firm)
    return PeopleOfFirm(firm, members, outsiders(firm, members), selected)


def _with_contact(request: HttpRequest, firm: Firm, contact: Contact) -> str:
    """The same choice, with the new person ticked in the group of the company."""
    chosen_before = _asked_firms(request)
    chosen_before[firm].add(f"contact-{contact.pk}")
    return "&".join(
        f"{firm_query(each)}&{urlencode([('to', key) for key in sorted(keys)])}"
        for each, keys in chosen_before.items()
    ) + _same_plants(request)


@require_http_methods(["GET", "POST"])
def people(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    asked = _asked_firms(request)
    search = request.GET.get("q", "").strip()[:200]
    matches = find_firms(search) if search else []
    form = ContactForm(form_data(request), firms=[firm.name for firm in asked])

    def add() -> HttpResponse:
        if not asked:
            raise Http404
        firm = list(asked)[form.cleaned_data["company"] or 0]
        contact = operations.add_contact(_platform(request), firm, form.entry())
        messages.success(request, _("%(name)s added.") % {"name": contact.name})
        return redirect(
            f"{reverse('admin:workspace_email_people')}?{_with_contact(request, firm, contact)}"
        )

    if response := submitted(request, form, add):
        return response
    form.asks_about_domain = "domain_confirmed" in form.errors or bool(
        form.data.get("domain_confirmed")
    )
    groups = [_group(firm, selected) for firm, selected in asked.items()]
    contacts = [person for group in groups for person in group.contacts]
    today = timezone.localdate()
    return site.workspace_response(
        request,
        SECTION,
        _("To whom?"),
        {
            "groups": groups,
            "somebody": any(group.team or group.contacts for group in groups),
            "same_choice": _same_choice(request),
            "plants": _chosen_plants(request),
            "search": search,
            "matches": matches,
            "found": [(found, firm_query(found)) for found in matches if found not in asked],
            "more_firms": len(groups) < MOST_FIRMS,
            "unchecked": [person.contact for person in contacts if _unchecked(person)],
            "form": form,
            "firm_form": FirmForm(),
            "register_fine": _fine(REGISTER_FINES, today),
            "personal_data_fine": _fine(PERSONAL_DATA_FINES, today),
        },
        status=400 if request.method == "POST" else 200,
        template="email_people",
    )


def _unchecked(person: Person) -> bool:
    contact = person.contact
    return (
        contact is not None
        and contact.reason == ContactReason.GENERAL_ADDRESS
        and contact.iys_checked_at is None
    )


def _picked_people(request: HttpRequest) -> tuple[list[Person], list[NotWritten]]:
    """Whom we may write to, and who refuses; who is chosen in two companies stands here twice."""
    people: list[Person] = []
    for firm, keys in _asked_firms(request).items():
        if "team" in keys:
            keys |= {member.key for member in team(firm)}
        people += picked(firm, keys)
    return [person for person in people if not person.refused], refusing(people)


def _everyone_chosen(request: HttpRequest) -> list[Person]:
    return _picked_people(request)[0]


def _firms_of(people: Sequence[Person]) -> list[Firm]:
    return list(dict.fromkeys(person.firm for person in people))


def _written_to(people: Sequence[Person]) -> str:
    """The line above the second step."""
    firms = ", ".join(firm.name for firm in _firms_of(people))
    if len(_firms_of(people)) == 1:
        return f"{', '.join(person.label for person in people)} · {firms}"
    persons = len(one_mail_each(people))
    count = ngettext("%(count)s person", "%(count)s people", persons) % {"count": persons}
    return f"{count} · {firms}"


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
    request: HttpRequest, people: Sequence[Person], chosen_kind: OutreachKind
) -> list[KindChoice]:
    """The kinds of mail for the same people; one that cannot go to them has no address."""
    offer = (
        (_("Price, period and terms, with a PDF"), "email_offer")
        if len(people) == 1
        else (_("Goes to one person; choose one in step 1"), None)
    )
    kinds = [
        (OutreachKind.OFFER, _("Offer"), *offer),
        (OutreachKind.OWN_TEXT, _("Your own text"), _("An empty page"), "email_text"),
    ]
    if any(comparable_plants(firm).exists() for firm in _firms_of(people)):
        explanation = _("The KGÜP beside our forecast, hour by hour")
        kinds.insert(0, (OutreachKind.COMPARISON, _("Comparison"), explanation, "email_comparison"))
    query = _same_people(request)
    return [
        KindChoice(
            label,
            explanation,
            f"{reverse(f'admin:workspace_{page}')}?{query}" if page else None,
            kind == chosen_kind,
            # One plant is read in seconds.
            reads_long=kind == OutreachKind.COMPARISON and len(_firms_of(people)) > 1,
        )
        for kind, label, explanation, page in kinds
    ]


def _starting_text(introduced: Plant | None, addressees: Sequence[Person]) -> dict[str, str]:
    greeting = greeting_of_all(addressees)
    if introduced is None:
        return {"message": f"{greeting}\n\n"}
    today = departure.local(timezone.now()).date()
    return introduction(greeting, introduced.name, reads_plan=reads_plan(introduced, today))


@require_http_methods(["GET", "POST"])
def new_text(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    everyone, refused = _picked_people(request)
    addressees = one_mail_each(everyone)
    left = [*refused, *without_a_second_mail(everyone)]
    if not addressees:
        messages.error(request, _("Choose at least one person."))
        return redirect(_first_step(request))
    firm, *others = _firms_of(addressees)
    plants = Plant.objects.none() if others else comparable_plants(firm)
    asked = request.GET.get("introduce", "")
    introduced = next((plant for plant in plants if str(plant.pk) == asked), None)
    form = OwnTextForm(
        form_data(request),
        # An introduction is written because the figures cannot be sent.
        plants=plants.none() if introduced else plants,
        initial={"submission": uuid.uuid4(), **_starting_text(introduced, addressees)},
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


def _draft_rows(offered: operations.Offer) -> list[DraftRow]:
    now, unopened = timezone.now(), {mail.pk for mail in offered.unopened}
    return [DraftRow(mail, now, mail.pk not in unopened) for mail in offered.mails]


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

    return submitted(request, form, rewrite) or form_page(
        site,
        request,
        "email_text",
        _("What do we send?"),
        {
            "form": form,
            "written_to": _written_to([person_of(mail) for mail in waiting]),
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
                messages.success(
                    request, _("The copy goes to %(address)s.") % {"address": copy.address}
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
    offered = operations.offer(waiting, sender, now)
    soon = departure.soon(now)
    copy = OutreachMail.objects.filter(copy_of__in=waiting).order_by("-pk").first()
    names = [mail.recipient_name or mail.address for mail in waiting]
    return site.workspace_response(
        request,
        SECTION,
        _("Look and send"),
        {
            "form": form,
            "submission": submission,
            "mails": _draft_rows(offered),
            "texts_differ": operations.texts_differ(waiting),
            "unopened": len(offered.unopened),
            "left": left_out(request, submission),
            "subject": waiting[0].subject,
            "kind": waiting[0].kind,
            "table": waiting[0].comparison_id,
            "only": names[0] if len(names) == 1 else "",
            "seen": offered.seen,
            "files": [file.name for file in offered.composed.files],
            "offer": getattr(waiting[0], "offer", None),
            "reminded": getattr(waiting[0], "reminded_offer", None),
            "soon": departure_text(soon, now),
            **_places(len(waiting), soon, offered.workday),
            "after_the_morning": departure.after_the_morning(now + departure.TIME_TO_STOP)
            != departure.local(now + departure.TIME_TO_STOP),
            "workday": departure_text(offered.workday, now),
            "workday_date": offered.workday.date(),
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
    mail = operations.drafts(submission).first()
    if mail is None:
        raise Http404
    return _preview(request, operations.offer([mail], _sender(), timezone.now()).composed.html)


@require_GET
def mail_preview(request: HttpRequest, mail_id: int) -> HttpResponse:
    mail = get_object_or_404(OutreachMail.objects.exclude(html=""), pk=mail_id)
    return _preview(request, mail.html)


@require_http_methods(["GET", "POST"])
def mail_page(request: HttpRequest, mail_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    mail = get_object_or_404(_mails(), pk=mail_id)
    if mail.status == OutreachStatus.DRAFT:
        return redirect("admin:workspace_email_look", submission=mail.submission)
    transmitted = mail.status in TRANSMITTED
    if transmitted and mail.kind == OutreachKind.OFFER:
        return redirect("admin:workspace_email_offer_answer", mail_id=mail.pk)
    form = OutcomeForm(form_data(request), initial={"outcome": mail.outcome, "note": mail.note})

    def record() -> HttpResponse:
        chosen_outcome = form.cleaned_data["outcome"]
        operations.record_outcome(
            _platform(request),
            mail.pk,
            OutreachOutcome(chosen_outcome) if chosen_outcome else None,
            form.cleaned_data["note"],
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
    mails = firm.mails().select_related("offer")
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


def _contact_change(
    request: HttpRequest, contact_id: int, change: Callable[[Platform, int], None], done: str
) -> Firm:
    contact = get_object_or_404(Contact.objects.select_related("tenant"), pk=contact_id)
    firm = (
        Firm(contact.tenant.name, contact.tenant.pk) if contact.tenant else Firm(contact.firm_name)
    )
    _done(request, partial(change, _platform(request), contact.pk), done)
    return firm


@require_POST
def contact_deletion(request: HttpRequest, contact_id: int) -> HttpResponse:
    firm = _contact_change(
        request, contact_id, operations.delete_contact, _("The person was deleted.")
    )
    return redirect(f"{reverse('admin:workspace_email_firm')}?{firm_query(firm)}")


@require_POST
def contact_register_check(request: HttpRequest, contact_id: int) -> HttpResponse:
    firm = _contact_change(request, contact_id, operations.record_iys_check, _("Saved."))
    query = _same_choice(request) or firm_query(firm)
    return redirect(f"{reverse('admin:workspace_email_people')}?{query}")


@require_http_methods(["GET", "POST"])
def sender_page(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    sender = _sender()
    fields = ("name", "phone", "address", "registration_number")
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
            "register_fine": _fine(REGISTER_FINES, timezone.localdate()),
        },
        section=SECTION,
    )


@require_POST
def register(request: HttpRequest) -> HttpResponse:
    _done(request, partial(operations.record_iys_registration, _platform(request)), _("Saved."))
    return redirect("admin:workspace_email_sender")


@require_GET
def refusals(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    sender = _sender()
    registered_on = sender.iys_registered_on if sender else None
    rows = MailRefusal.objects.select_related("mail").order_by("-refused_at", "-pk")
    page = Paginator(rows, PAGE_SIZE).get_page(request.GET.get("page"))
    shown = [
        (
            refusal,
            departure.workday_after(refused_on, REFUSAL_REPORT_WORKDAYS)
            if registered_on and refused_on >= registered_on
            else None,
        )
        for refusal in page
        for refused_on in (departure.local(refusal.refused_at).date(),)
    ]
    return site.workspace_response(
        request,
        SECTION,
        _("People who want no emails"),
        {"page_obj": page, "refusals": shown},
        template="email_refusals",
    )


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
        (f"{draft}preview/", draft_preview, "workspace_email_draft_preview"),
        (f"{draft}deletion/", delete_drafts, "workspace_email_draft_deletion"),
        ("emails/company/", partial(firm_page, site=site), "workspace_email_firm"),
        (f"{contact}deletion/", contact_deletion, "workspace_email_contact_deletion"),
        (f"{contact}register/", contact_register_check, "workspace_email_contact_register"),
        ("emails/sender/", partial(sender_page, site=site), "workspace_email_sender"),
        ("emails/sender/register/", register, "workspace_email_register"),
        ("emails/refusals/", partial(refusals, site=site), "workspace_email_refusals"),
        (mail, partial(mail_page, site=site), "workspace_email"),
        (f"{mail}preview/", mail_preview, "workspace_email_preview"),
    )
