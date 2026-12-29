import json
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.http import Http404

from pyracast.accounts.authorization import Platform
from pyracast.errors import DomainError
from pyracast.operator_commands import operator
from pyracast.outreach.pack_payload import (
    evidence_pack_payload,
    refusal_payload,
    trial_pack_payload,
)
from pyracast.outreach.pack_render import render_evidence_html, render_trial_html
from pyracast.outreach.pack_types import (
    EvidencePack,
    EvidenceRequest,
    PackRefused,
    PackScope,
    TrialPack,
    TrialRequest,
    YieldBasis,
)
from pyracast.outreach.pack_workbook import evidence_pack_workbook, trial_pack_workbook
from pyracast.outreach.sales_packs import build_evidence_pack, build_trial_pack


def _parse_decimal(raw: str) -> Decimal:
    try:
        return Decimal(raw)
    except InvalidOperation as error:
        raise CommandError(f"Invalid decimal value: {raw}", returncode=2) from error


class Command(BaseCommand):
    help = (
        "Generate verified 1-page Evidence or CFO Trial Approval packs (platform operators only)."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        sub = parser.add_subparsers(dest="pack_kind", required=True)
        for name in ("evidence", "trial"):
            child = sub.add_parser(name)
            child.add_argument("--username", required=True)
            child.add_argument("--tenant-id", required=True, type=int)
            child.add_argument("--plant-id", required=True, type=int)
            child.add_argument("--month", default=None)
            child.add_argument("--from", dest="first_day", type=date.fromisoformat, default=None)
            child.add_argument("--to", dest="last_day", type=date.fromisoformat, default=None)
            child.add_argument("--final-confirmation-ref", default=None)
            child.add_argument(
                "--format", dest="output_format", choices=("html", "json", "xlsx"), default="json"
            )
            child.add_argument("--output", type=Path, default=None)
            if name == "evidence":
                child.add_argument("--allow-provisional", action="store_true")
            else:
                child.add_argument("--annual-price-tl", required=True)
                child.add_argument("--vat-included", action="store_true")
                child.add_argument("--allow-annualized-period", action="store_true")
                child.add_argument("--capacity-ac-mw", default=None)
                child.add_argument("--capacity-dc-mw", default=None)
                child.add_argument("--capacity-source", default=None)
                child.add_argument("--annual-yield-mwh-per-mw", default=None)
                child.add_argument("--annual-yield-basis", choices=("ac", "dc"), default=None)
                child.add_argument("--annual-yield-source", default=None)

    def handle(self, *args: Any, **options: Any) -> None:
        actor = operator(options["username"])
        scope = PackScope(tenant_id=options["tenant_id"], plant_id=options["plant_id"])
        output_format: str = options["output_format"]
        output_path: Path | None = options["output"]

        if output_format == "xlsx" and output_path is None:
            raise CommandError("--output PATH is required for --format xlsx.", returncode=2)

        try:
            if options["pack_kind"] == "evidence":
                result: EvidencePack | TrialPack | PackRefused = build_evidence_pack(
                    Platform(actor),
                    scope,
                    EvidenceRequest(
                        month=options["month"],
                        first_day=options["first_day"],
                        last_day=options["last_day"],
                        allow_provisional=bool(options["allow_provisional"]),
                        final_confirmation_ref=options["final_confirmation_ref"],
                    ),
                )
            else:
                yield_raw = options["annual_yield_mwh_per_mw"]
                basis_raw = options["annual_yield_basis"]
                result = build_trial_pack(
                    Platform(actor),
                    scope,
                    TrialRequest(
                        annual_price_tl=_parse_decimal(options["annual_price_tl"]),
                        vat_included=bool(options["vat_included"]),
                        month=options["month"],
                        first_day=options["first_day"],
                        last_day=options["last_day"],
                        allow_annualized_period=bool(options["allow_annualized_period"]),
                        capacity_ac_mw_override=(
                            _parse_decimal(options["capacity_ac_mw"])
                            if options["capacity_ac_mw"] is not None
                            else None
                        ),
                        capacity_dc_mw_override=(
                            _parse_decimal(options["capacity_dc_mw"])
                            if options["capacity_dc_mw"] is not None
                            else None
                        ),
                        capacity_source_note=options["capacity_source"],
                        annual_yield_mwh_per_mw=(
                            _parse_decimal(yield_raw) if yield_raw is not None else None
                        ),
                        annual_yield_basis=cast(YieldBasis | None, basis_raw),
                        annual_yield_source=options["annual_yield_source"],
                        final_confirmation_ref=options["final_confirmation_ref"],
                    ),
                )
        except (DomainError, Http404) as error:
            raise CommandError(str(error), returncode=2) from None

        if isinstance(result, PackRefused):
            self.stderr.write(json.dumps(refusal_payload(result), ensure_ascii=False, indent=2))
            raise CommandError(
                "Pack refused: " + ", ".join(item.code.value for item in result.refusals),
                returncode=2,
            )

        if output_format == "xlsx":
            assert output_path is not None  # noqa: S101 -- validated above.
            data = (
                evidence_pack_workbook(result)
                if isinstance(result, EvidencePack)
                else trial_pack_workbook(result)
            )
            output_path.write_bytes(data)
            self.stdout.write(str(output_path))
            return

        rendered = (
            json.dumps(
                evidence_pack_payload(result)
                if isinstance(result, EvidencePack)
                else trial_pack_payload(result),
                ensure_ascii=False,
                indent=2,
            )
            if output_format == "json"
            else (
                render_evidence_html(result)
                if isinstance(result, EvidencePack)
                else render_trial_html(result)
            )
        )
        if output_path is not None:
            output_path.write_text(rendered, encoding="utf-8")
            self.stdout.write(str(output_path))
        else:
            self.stdout.write(rendered)
