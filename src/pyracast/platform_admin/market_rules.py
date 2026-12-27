from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.contrib import messages
from django.contrib.auth.models import User
from django.core import signing
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from pyracast.accounts.console_proof import has_console_passkey_proof
from pyracast.accounts.support import has_live_support_visit
from pyracast.market_rules.catalog import RULES
from pyracast.market_rules.models import MarketDecision
from pyracast.market_rules.preview import preview
from pyracast.market_rules.publication import destination, published_revision
from pyracast.market_rules.register import (
    Entry,
    active,
    history,
    on_day,
    record,
    timeline,
    valid_prices,
)
from pyracast.platform_admin.rate_forms import GROUPS, DecisionForm, display, group_of

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite

SALT = "console.market-decision"


def _published(revision: int) -> datetime | None:
    file = destination()
    if file and published_revision(file) == revision:
        try:
            return datetime.fromtimestamp(file.stat().st_mtime, timezone.get_current_timezone())
        except OSError:
            return None
    return None


def _list(entries: list[Entry], today: date) -> dict[str, Any]:
    lines = timeline(entries)
    current = on_day(lines, today)
    groups: dict[str, list[dict[str, Any]]] = {group: [] for group in GROUPS}
    alerts = []
    for code, rule in RULES.items():
        versions = lines.get(code, [])
        now = current.get(code)
        future = [v for v in versions if v.decision.first_day > today]
        following = next(iter(future), None)
        groups[group_of(code)].append(
            {
                "title": _(rule.title),
                "code": code,
                "now": display(code, now),
                "current": now,
                "next": following,
                "later": display(code, following),
            }
        )
        for entry in versions:
            day = entry.decision.first_day
            if not entry.decision.is_final and (entry is now or day > today):
                alerts.append((_(rule.title), day, group_of(code), code, "confirm"))
            elif (
                entry.values[code] is None
                and today <= day <= today + timedelta(days=30)
                and entry is versions[-1]
            ):
                alerts.append((_(rule.title), day, group_of(code), code, "end"))
    return {
        "sections": [(GROUPS[g], rows) for g, rows in groups.items()],
        "alerts": alerts,
        "published": _published(entries[0].decision.pk if entries else 0),
    }


def effective_ids(entries: list[Entry]) -> set[int]:
    return {row.decision.pk for rows in timeline(entries).values() for row in rows}


def _history(entries: list[Entry]) -> list[dict[str, Any]]:
    visible = effective_ids(entries)
    users = User.objects.in_bulk(
        [e.decision.recorded_by for e in entries if e.decision.recorded_by]
    )
    return [
        {
            "row": e.decision,
            "values": [(_(RULES[k].title), display(k, e)) for k in e.values],
            "user": users.get(e.decision.recorded_by or 0),
            "can_move": e.decision.pk in visible,
            "can_undo": e.decision.pk in visible and e.decision.recorded_by is not None,
        }
        for e in entries
    ]


def _undo(target: Entry, operator: int, today: date) -> Entry:
    row = target.decision
    return Entry(
        MarketDecision(
            first_day=row.first_day,
            title=row.title,
            gazette_url=row.gazette_url,
            article=row.article,
            read_on=today,
            recorded_by=operator,
            is_final=row.is_final,
            undoes=row,
        ),
        {},
    )


def _check(entries: list[Entry], proposal: Entry, today: date, group: str) -> dict[str, Any]:
    first = proposal.decision.first_day
    previous = proposal.decision.undoes
    moved = previous and first != previous.first_day
    if moved and previous:
        first = min(first, previous.first_day)
    if previous and not proposal.values and previous.undoes_id:
        original = next(e.decision for e in entries if e.decision.pk == previous.undoes_id)
        first = min(first, original.first_day)
    before = on_day(timeline(entries), first)
    after = on_day(timeline([proposal, *entries]), first)
    codes = proposal.values or next(
        e.values for e in entries if e.decision.pk == proposal.decision.undoes_id
    )
    changes = [
        (_(RULES[k].title), display(k, before.get(k)), display(k, after.get(k)), after.get(k))
        for k in codes
    ]
    return {
        "decision": proposal.decision,
        "moved": moved,
        "changes": changes,
        "past": first < today,
        "effect": preview(before, after, group, today),
        "group": group,
    }


def _proposal(
    data: dict[str, str], entries: list[Entry], operator: int, today: date
) -> tuple[Entry | None, DecisionForm | None, str]:
    if "undo" in data and "move" in data:
        return None, None, ""
    if target := data.get("undo") or data.get("move"):
        row = next(
            (e for e in active(entries) if str(e.decision.pk) == target),
            None,
        )
        if (
            not row
            or row.decision.pk not in effective_ids(entries)
            or ("undo" in data and not row.decision.recorded_by)
        ):
            return None, None, ""
        change = _undo(row, operator, today)
        if "move" in data:
            try:
                day = forms.DateField().clean(data.get("first_day"))
            except forms.ValidationError:
                return None, None, ""
            if day == row.decision.first_day:
                return None, None, ""
            change.decision.first_day = day
            change = Entry(change.decision, row.values)
        return change, None, group_of(next(iter(row.values)))
    group = data.get("group", "")
    if group not in GROUPS:
        return None, None, ""
    form = DecisionForm(group, on_day(timeline(entries), today), data=data)
    if not form.is_valid():
        return None, form, group
    proposal = form.proposal(operator, today)
    return proposal, form, group


def _initial(
    request: HttpRequest, entries: list[Entry], today: date, latest: int
) -> dict[str, Any]:
    day = request.GET.get("day")
    code = request.GET.get("code", "")
    initial: dict[str, Any] = {"revision": latest, "first_day": day or today}
    source = next(
        (v for v in timeline(entries).get(code, []) if str(v.decision.first_day) == day), None
    )
    if source and (value := source.values[code]) is not None:
        row = source.decision
        initial.update(title=row.title, gazette_url=row.gazette_url, article=row.article)
        if isinstance(value, Decimal):
            scale = 100 if RULES[code].unit == "ratio" else 1
            initial[code] = format((value * scale).normalize(), "f").replace(".", ",")
        else:
            initial[code] = value
    return initial


def _save(
    request: HttpRequest, site: PlatformAdminSite, proposal: Entry, latest: int
) -> HttpResponse:
    if not has_console_passkey_proof(request):
        return site.demand_confirmation(request)
    if record(proposal, latest):
        messages.success(request, _("Decision recorded."))
    else:
        messages.error(request, _("Rates changed. Review the latest decision and try again."))
    return redirect("admin:workspace_market_rules")


@require_http_methods(["GET", "POST"])
def index(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    operator = cast(User, request.user).pk
    entries = history()
    latest = entries[0].decision.pk if entries else 0
    today = timezone.localdate()
    context: dict[str, Any] = {
        "revision": latest,
        "groups": GROUPS,
        "today": today,
        "can_change": not has_live_support_visit(operator),
    }

    def page(mode: str, **values: Any) -> HttpResponse:
        return site.workspace_response(
            request, "market_rules", _("Market rates"), {**context, "mode": mode, **values}
        )

    def stale() -> HttpResponse:
        messages.error(request, _("Rates changed. Review the latest decision and try again."))
        return redirect("admin:workspace_market_rules")

    if request.method == "GET":
        if "history" in request.GET:
            return page("history", decisions=_history(entries))
        group = request.GET.get("add", "")
        if group in GROUPS:
            initial = _initial(request, entries, today, latest)
            return page(
                "add",
                group=group,
                form=DecisionForm(group, on_day(timeline(entries), today), initial=initial),
            )
        return page("list", **_list(entries, today))

    if not context["can_change"]:
        return HttpResponseForbidden()
    data = request.POST.dict()
    data.pop("csrfmiddlewaretoken", None)
    ticket = data.get("ticket")
    if ticket:
        try:
            owner, data = signing.loads(ticket, salt=SALT, max_age=1800)
        except signing.BadSignature:
            return stale()
        if owner != operator or request.POST.get("confirm") != "yes":
            return HttpResponseBadRequest()
    if data.get("revision") != str(latest):
        return stale()
    proposal, form, group = _proposal(data, entries, operator, today)
    if not proposal:
        return page("add", group=group, form=form) if form else HttpResponseBadRequest()
    if not valid_prices([proposal, *entries]):
        message = _("The ceiling must exceed the minimum price.")
        if form:
            form.add_error(None, message)
            return page("add", group=group, form=form)
        messages.error(request, message)
        return redirect("admin:workspace_market_rules")
    if ticket:
        return _save(request, site, proposal, latest)
    return page(
        "check",
        ticket=signing.dumps((operator, data), salt=SALT),
        **_check(entries, proposal, today, group),
    )
