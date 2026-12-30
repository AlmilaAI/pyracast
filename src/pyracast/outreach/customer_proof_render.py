from datetime import date, datetime
from decimal import Decimal

from django.template.loader import render_to_string
from django.utils.translation import override

from pyracast.forecast_credits import forecast_credits
from pyracast.outreach.customer_proof_payload import CustomerProofPayload
from pyracast.outreach.pack_copy import format_tr_date, format_tr_datetime


def render_customer_proof_html(payload: CustomerProofPayload) -> str:
    context: dict[str, object] = {
        "proof": payload,
        "generated_at": format_tr_datetime(datetime.fromisoformat(payload["generated_at"])),
    }
    if payload["status"] == "ready":
        basis = payload["source_basis"]
        metrics = payload["metrics"]
        delta = payload["costs"]["forecast_minus_plan_tl"]
        context.update(
            credits=forecast_credits(historical=True, language="tr"),
            cost_delta_sign="+" if delta is not None and Decimal(delta) > 0 else "",
            meter_read_at=format_tr_datetime(datetime.fromisoformat(basis["meter_last_read_at"])),
            strongest_days=[
                (format_tr_date(date.fromisoformat(row["day"])), row["lead_mwh"])
                for row in metrics["strongest_days"]
            ],
            worst_days=[
                (format_tr_date(date.fromisoformat(row["day"])), row["forecast_mae_mwh"])
                for row in metrics["worst_days"]
            ],
            worst_hours=[
                (
                    format_tr_datetime(datetime.fromisoformat(row["start"])),
                    row["forecast_error_mwh"],
                )
                for row in metrics["worst_hours"]
            ],
        )
    with override("tr"):
        return render_to_string("sales_packs/customer_proof.html", context)
