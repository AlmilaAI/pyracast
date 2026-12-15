import hashlib
import json
from typing import Any, ClassVar

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

from pyracast.db import fire_deferred_checks


def _original_version(row: Any, link: Any) -> str:
    connection: dict[str, object] = {"state": "none"}
    if link and (link.enabled or (link.reconnect_required and link.disconnect_cause != "bin")):
        connection = {
            "state": "connected" if link.enabled else "held",
            "code": link.eic,
            "revision": link.revision,
            "registered_name": link.name,
            "realtime_id": link.provider_plant_id,
            "settlement_id": link.settlement_plant_id,
            "settlement_candidates": sorted(
                [c["directory"], c["id"], c["name"]] for c in link.settlement_candidates
            ),
        }
    proposal = {
        "state": "found",
        "id": row.pk,
        "code": row.eic,
        "realtime_id": row.provider_plant_id,
        "settlement_id": row.settlement_plant_id,
        "registered_name": row.epias_name,
        "candidates": [],
        "manual_error": "",
        "accepted": False,
        "review_reason": "",
    }
    data = json.dumps(
        {"connection": connection, "proposal": proposal}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(data.encode()).hexdigest()


def _proven(row: Any, link: Any) -> bool:
    if (
        row.manual_only
        or row.operator_verified
        or row.manual_error
        or hasattr(row, "verification")
        or row.accepted_origin not in ("workspace", "support_visit")
    ):
        return False
    if link and link.eic == row.eic:
        if not link.enabled and link.disconnect_cause == "operator":
            return False
        if (link.enabled or link.reconnect_required) and (
            link.provider_plant_id != row.provider_plant_id
            or (
                link.settlement_plant_id
                and row.settlement_plant_id not in (None, link.settlement_plant_id)
            )
        ):
            return False
    if row.accepted_version != _original_version(row, link):
        return False
    source = row.restored_from
    if source is None:
        return True
    return bool(
        link
        and not link.enabled
        and link.reconnect_required
        and link.disconnect_cause == "bin"
        and source.resolution == "connected"
        and source.connected_revision == link.revision
        and source.plant_id == row.plant_id
        and source.accepted_by_id == row.accepted_by_id
        and source.accepted_at == row.accepted_at
        and source.accepted_origin == row.accepted_origin
        and source.eic == link.eic == row.eic
        and source.provider_plant_id == row.provider_plant_id
        and source.epias_name == row.epias_name
        and len(
            {source.settlement_plant_id, link.settlement_plant_id, row.settlement_plant_id} - {None}
        )
        <= 1
    )


def _confirmation_fields(row: Any) -> dict[str, object]:
    changes: dict[str, object] = {}
    if (
        row.outcome in ("matched", "pending")
        and row.provider_plant_id
        and row.epias_name.strip()
        and row.settlement_plant_id != 0
    ):
        changes.update(
            offer_realtime_id=row.provider_plant_id,
            offer_settlement_id=row.settlement_plant_id,
            offer_registered_name=row.epias_name,
        )
    if row.accepted_at is None:
        return changes
    if changes and _proven(row, getattr(row.plant, "epiasconnection", None)):
        changes.update(
            accepted_eic=row.eic,
            accepted_realtime_id=row.provider_plant_id,
            accepted_settlement_id=row.settlement_plant_id,
            accepted_registered_name=row.epias_name,
        )
        if row.restored_from_id:
            changes["accepted_version"] = ""
    else:
        changes.update(
            accepted_by_id=None, accepted_at=None, accepted_origin="", accepted_version=""
        )
    return changes


def migrate_market_confirmations(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    proposals = apps.get_model("metering", "PlantCodeProposal")._default_manager.using(
        schema_editor.connection.alias
    )
    current = proposals.filter(retired_at__isnull=True).select_related(
        "verification", "restored_from", "plant__epiasconnection"
    )
    for row in current.iterator():
        changes = _confirmation_fields(row)
        if changes:
            proposals.filter(pk=row.pk).update(**changes)
    fire_deferred_checks(schema_editor)


def refuse_lossy_rollback(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    proposals = apps.get_model("metering", "PlantCodeProposal")._default_manager.using(
        schema_editor.connection.alias
    )
    protected = proposals.filter(
        models.Q(retired_at__isnull=True) | models.Q(accepted_version=""), accepted_at__isnull=False
    ).count()
    if protected:
        raise ValueError(
            f"Cannot reverse market confirmation with {protected} protected decisions."
        )


class Migration(migrations.Migration):
    dependencies: ClassVar = [("metering", "0018_plant_code_proposal")]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_eic",
            field=models.CharField(blank=True, default="", max_length=16),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_realtime_id",
            field=models.PositiveBigIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_registered_name",
            field=models.CharField(blank=True, default="", max_length=300),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_settlement_id",
            field=models.PositiveBigIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="offer_realtime_id",
            field=models.PositiveBigIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="offer_registered_name",
            field=models.CharField(blank=True, default="", max_length=300),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="offer_settlement_id",
            field=models.PositiveBigIntegerField(null=True),
        ),
        migrations.RemoveConstraint(
            model_name="plantcodeproposal",
            name="plantcodeproposal_accepted_chk",
        ),
        migrations.RunPython(migrate_market_confirmations, refuse_lossy_rollback),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("offer_realtime_id__isnull", True),
                        ("offer_registered_name", ""),
                        ("offer_settlement_id__isnull", True),
                    ),
                    models.Q(
                        ("offer_realtime_id__gte", 1),
                        ("offer_realtime_id__isnull", False),
                        ("offer_registered_name__regex", "\\S"),
                        models.Q(
                            ("offer_settlement_id__isnull", True),
                            ("offer_settlement_id__gte", 1),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="plantcodeproposal_offer_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("accepted_eic", ""),
                        ("accepted_realtime_id__isnull", True),
                        ("accepted_registered_name", ""),
                        ("accepted_settlement_id__isnull", True),
                    ),
                    models.Q(
                        ("accepted_eic", models.F("eic")),
                        ("accepted_realtime_id__gte", 1),
                        ("accepted_realtime_id__isnull", False),
                        ("accepted_registered_name__regex", "\\S"),
                        models.Q(
                            ("accepted_settlement_id__isnull", True),
                            ("accepted_settlement_id__gte", 1),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="plantcodeproposal_accepted_proof_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("accepted_at__isnull", True),
                        ("accepted_by__isnull", True),
                        ("accepted_origin", ""),
                        ("accepted_realtime_id__isnull", True),
                        ("accepted_version", ""),
                    ),
                    models.Q(
                        ("accepted_at__isnull", False),
                        ("accepted_by__isnull", False),
                        models.Q(("accepted_origin", ""), _negated=True),
                        models.Q(
                            ("accepted_version__regex", "^[0-9a-f]{64}$"),
                            models.Q(("accepted_version", ""), ("restored_from__isnull", False)),
                            _connector="OR",
                        ),
                        models.Q(
                            ("retired_at__isnull", False),
                            models.Q(
                                ("accepted_realtime_id__isnull", False),
                                ("offer_realtime_id__isnull", False),
                            ),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="plantcodeproposal_accepted_chk",
            ),
        ),
    ]
