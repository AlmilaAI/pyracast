from dataclasses import dataclass

from django.urls import reverse

from pyracast.outreach.people import firm_of
from pyracast.outreach.waiting import Task, WaitingLine
from pyracast.platform_admin.outreach import firm_query


@dataclass(frozen=True)
class WaitingRow:
    line: WaitingLine

    @property
    def page(self) -> str:
        """Where it is done; the calendar has no page."""
        if self.line.task == Task.PROOF:
            return reverse("admin:workspace_proof_requests")
        if self.line.task == Task.REGISTER:
            return reverse("admin:workspace_email_refusals")
        if self.line.task == Task.ADMINISTRATOR:
            return reverse("admin:workspace_returned_mail")
        if self.line.tenant is not None:
            return reverse("admin:workspace_tenant", args=(self.line.tenant.pk,))
        if self.line.plant is not None:
            stopped = self.line.task == Task.STOPPED
            page = "admin:workspace_plant" if stopped else "admin:workspace_plant_last_mail"
            return reverse(page, args=(self.line.plant.region_id,))
        if self.line.offer is None:
            restored = self.line.task == Task.AFTER_RESTORE
            return reverse("admin:workspace_emails") if restored else ""
        if self.line.task == Task.RENEW:
            people = reverse("admin:workspace_email_people")
            return f"{people}?{firm_query(firm_of(self.line.offer.mail))}"
        return reverse("admin:workspace_email_offer_answer", args=(self.line.offer.mail_id,))
