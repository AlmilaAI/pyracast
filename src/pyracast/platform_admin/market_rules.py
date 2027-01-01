from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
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
from pyracast.market_rules.models import DollarRate, MarketDecision
from pyracast.market_rules.preview import preview
from pyracast.market_rules.publication import destination, published_revision
from pyracast.market_rules.rates import first_unpriced_day
from pyracast.market_rules.register import (
    Entry,
    history,
    on_day,
    record,
    timeline,
    valid_prices,
)
from pyracast.platform_admin.rate_forms import (
    GROUPS,
    DecisionForm,
    OfficialSourceField,
    display,
    group_of,
)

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
        if group_of(code) == "grid" and all(
            entry.decision.first_day.year < today.year for entry in versions
        ):
            alerts.append((_(rule.title), today.replace(month=1, day=1), "grid", code, "renew"))
    return {
        "sections": [(g, GROUPS[g], rows) for g, rows in groups.items()],
        "alerts": alerts,
        "published": _published(entries[0].decision.pk if entries else 0),
        "dollar": DollarRate.objects.filter(buying__isnull=False).order_by("-day").first(),
    }


def _visible_counts(entries: list[Entry]) -> Counter[int]:
    return Counter(row.decision.pk for rows in timeline(entries).values() for row in rows)


def _history(entries: list[Entry]) -> list[dict[str, Any]]:
    visible = _visible_counts(entries)
    return [
        {
            "row": e.decision,
            "values": [(_(RULES[k].title), display(k, e)) for k in e.values],
            "can_update_source": bool(e.values) and visible[e.decision.pk] == len(e.values),
            "can_move": e.decision.pk in visible,
            "can_undo": e.decision.pk in visible and e.decision.recorded_by_id is not None,
        }
        for e in entries
    ]


def _replacement(data: dict[str, str], entries: list[Entry], operator: int) -> Entry | None:
    """The decision that takes back or moves an earlier one."""
    moving = "move" in data
    if moving and "undo" in data:
        return None
    target = data["move"] if moving else data["undo"]
    shown = _visible_counts(entries)
    found = next(
        (e for e in entries if e.decision.pk in shown and str(e.decision.pk) == target), None
    )
    if not found or not (moving or found.decision.recorded_by_id):
        return None
    row = found.decision
    day = row.first_day
    if moving:
        try:
            day = forms.DateField().clean(data.get("first_day"))
        except forms.ValidationError:
            return None
        if day == row.first_day:
            return None
    return Entry(_successor(row, day, operator), found.values if moving else {})


def _successor(row: MarketDecision, day: date, operator: int) -> MarketDecision:
    return MarketDecision(
        first_day=day,
        title=row.title,
        gazette_url=row.gazette_url,
        article=row.article,
        source_id=row.source_id or f"decision{row.pk}",
        note=row.note,
        read_on=row.read_on,
        recorded_by_id=operator,
        is_final=row.is_final,
        undoes=row,
    )


def _affected_days(proposal: Entry) -> list[date]:
    days = {proposal.decision.first_day}
    if target := proposal.decision.undoes:
        days.add(target.first_day)
        if not proposal.values and target.undoes:
            days.add(target.undoes.first_day)
    return sorted(days)


def _check(entries: list[Entry], proposal: Entry, today: date) -> dict[str, Any]:
    old, new = timeline(entries), timeline([proposal, *entries])
    target = proposal.decision.undoes_id
    codes = proposal.values or next(e.values for e in entries if e.decision.pk == target)
    days = _affected_days(proposal)
    source_only = bool(target and proposal.values and len(days) == 1)
    group = group_of(next(iter(codes)))

    def changes(day: date) -> Iterator[dict[str, Any]]:
        before, after = on_day(old, day), on_day(new, day)
        for code in codes:
            later = next((v for v in new.get(code, []) if v.decision.first_day > day), None)
            yield {
                "title": _(RULES[code].title),
                "before": display(code, before.get(code)),
                "after": display(code, after.get(code)),
                "rate": after.get(code),
                "later": later,
                "later_value": display(code, later),
            }

    return {
        "decision": proposal.decision,
        "group": group,
        "source_only": source_only,
        "moved": bool(target and proposal.values and len(days) > 1),
        "days": [(day, list(changes(day))) for day in days],
        "past": days[0] < today,
        "unpriced": first_unpriced_day(entries, proposal),
        # A grid fee enters no error cost.
        "effect": None
        if source_only or group == "grid"
        else preview(on_day(old, days[0]), on_day(new, days[0]), group, today),
    }


@dataclass(frozen=True)
class RatesPage:
    request: HttpRequest
    site: PlatformAdminSite
    entries: list[Entry]
    today: date

    @property
    def operator(self) -> int:
        return cast(User, self.request.user).pk

    @property
    def latest(self) -> int:
        return self.entries[0].decision.pk if self.entries else 0

    def render(self, mode: str, **values: Any) -> HttpResponse:
        return self.site.workspace_response(
            self.request,
            "market_rules",
            _("Market rates"),
            {
                "revision": self.latest,
                "can_change": not has_live_support_visit(self.operator),
                "mode": mode,
                **values,
            },
        )

    def refuse(self, message: str) -> HttpResponse:
        messages.error(self.request, message)
        return redirect("admin:workspace_market_rules")

    def stale(self) -> HttpResponse:
        return self.refuse(_("Rates changed. Review the latest decision and try again."))

    def form(self, group: str, **kwargs: Any) -> DecisionForm:
        return DecisionForm(group, on_day(timeline(self.entries), self.today), **kwargs)

    def write(self, group: str, form: DecisionForm) -> HttpResponse:
        return self.render("add", group=group, group_name=GROUPS[group], form=form)

    def prefilled(self) -> dict[str, Any]:
        day = self.request.GET.get("day")
        code = self.request.GET.get("code", "")
        initial: dict[str, Any] = {"revision": self.latest, "first_day": day or self.today}
        versions = timeline(self.entries).get(code, [])
        source = next((v for v in versions if str(v.decision.first_day) == day), None)
        if source and (value := source.values[code]) is not None:
            row = source.decision
            initial.update(title=row.title, gazette_url=row.gazette_url, article=row.article)
            if isinstance(value, Decimal):
                scale = 100 if RULES[code].unit == "ratio" else 1
                initial[code] = format((value * scale).normalize(), "f").replace(".", ",")
            else:
                initial[code] = value
        return initial

    def show(self) -> HttpResponse:
        if "history" in self.request.GET:
            return self.render("history", decisions=_history(self.entries))
        group = self.request.GET.get("add", "")
        if group in GROUPS:
            return self.write(group, self.form(group, initial=self.prefilled()))
        return self.render("list", **_list(self.entries, self.today))

    def submit(self) -> HttpResponse:
        data = self.request.POST.dict()
        data.pop("csrfmiddlewaretoken", None)
        editing = data.pop("edit", "")
        if ticket := data.get("ticket"):
            try:
                owner, data = signing.loads(ticket, salt=SALT, max_age=1800)
            except signing.BadSignature:
                return self.stale()
            if owner != self.operator:
                return HttpResponseBadRequest()
        group = data.get("group", "")
        if editing and group in GROUPS:
            initial = {**data, "revision": self.latest}
            return self.write(group, self.form(group, initial=initial))
        if data.get("revision") != str(self.latest):
            return self.stale()
        if "source" in data:
            proposal = self.source(data)
        elif "undo" in data or "move" in data:
            proposal = self.replacement(data)
        else:
            proposal = self.decision(data)
        if isinstance(proposal, HttpResponse):
            return proposal
        if ticket:
            return self.save(proposal)
        return self.render(
            "check",
            ticket=signing.dumps((self.operator, data), salt=SALT),
            **_check(self.entries, proposal, self.today),
        )

    def replacement(self, data: dict[str, str]) -> Entry | HttpResponse:
        proposal = _replacement(data, self.entries, self.operator)
        if not proposal:
            return HttpResponseBadRequest()
        if not valid_prices([proposal, *self.entries]):
            return self.refuse(_("The ceiling must exceed the minimum price."))
        return proposal

    def source(self, data: dict[str, str]) -> Entry | HttpResponse:
        original = next((e for e in self.entries if str(e.decision.pk) == data["source"]), None)
        if not original:
            return HttpResponseBadRequest()
        row = original.decision
        # Replacing a partially superseded decision would revive the overridden values.
        if not original.values or _visible_counts(self.entries)[row.pk] != len(original.values):
            return self.stale()
        try:
            url = OfficialSourceField(max_length=500).clean(data.get("gazette_url", ""))
        except forms.ValidationError as error:
            return self.refuse(error.messages[0])
        if row.gazette_url == url:
            return self.stale()
        replacement = _successor(row, row.first_day, self.operator)
        replacement.gazette_url = url
        replacement.read_on = self.today
        return Entry(replacement, original.values)

    def decision(self, data: dict[str, str]) -> Entry | HttpResponse:
        group = data.get("group", "")
        if group not in GROUPS:
            return HttpResponseBadRequest()
        form = self.form(group, data=data)
        if form.is_valid():
            proposal = form.proposal(self.operator, self.today)
            if valid_prices([proposal, *self.entries]):
                return proposal
            form.add_error(None, _("The ceiling must exceed the minimum price."))
        return self.write(group, form)

    def save(self, proposal: Entry) -> HttpResponse:
        ticks = self.request.POST
        if ticks.get("confirm") != "yes":
            return HttpResponseBadRequest()
        if ticks.get("unpriced") != "yes" and first_unpriced_day(self.entries, proposal):
            return HttpResponseBadRequest()
        if not has_console_passkey_proof(self.request):
            return self.site.demand_confirmation(self.request)
        if not record(proposal, self.latest):
            return self.stale()
        messages.success(self.request, _("Decision recorded."))
        return redirect("admin:workspace_market_rules")


@require_http_methods(["GET", "POST"])
def index(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    page = RatesPage(request, site, history(), timezone.localdate())
    if request.method == "GET":
        return page.show()
    if has_live_support_visit(page.operator):
        return HttpResponseForbidden()
    return page.submit()
