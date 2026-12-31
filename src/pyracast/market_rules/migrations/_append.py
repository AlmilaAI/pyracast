import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from django.apps.registry import Apps
from django.db import transaction
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def append(
    apps: Apps, schema_editor: BaseDatabaseSchemaEditor, seed: str, *, undo: bool = False
) -> None:
    """Enter the decisions of a file beside this module; with `undo` take back those it entered."""
    database = schema_editor.connection.alias
    decisions = apps.get_model("market_rules", "MarketDecision").objects.using(database)
    values = apps.get_model("market_rules", "MarketRuleValue").objects.using(database)
    with transaction.atomic(using=database):
        with schema_editor.connection.cursor() as cursor:
            cursor.execute("LOCK TABLE market_rules_marketdecision IN SHARE ROW EXCLUSIVE MODE")
        # A valued replacement supersedes its entire chain. A cancellation
        # only hides its immediate target, restoring that target's predecessor.
        targets: dict[int, int | None] = dict(
            decisions.order_by("-pk").values_list("pk", "undoes_id")
        )
        active = set(values.values_list("decision_id", flat=True))
        hidden = set[int]()
        for pk, target in targets.items():
            if pk in hidden:
                continue
            while target:
                hidden.add(target)
                target = targets[target] if pk in active else None
        active.difference_update(hidden)
        for row in json.loads(Path(__file__).with_name(seed).read_text()):
            day = date.fromisoformat(row["firstDay"])
            source = row["source"]
            source_id = row["sourceId"]
            # Reversal appends a cancellation. Never replace an operator's decision or correction.
            previous = None
            if undo:
                previous = decisions.filter(
                    pk__in=active,
                    first_day=day,
                    source_id=source_id,
                    recorded_by=None,
                    undoes__isnull=True,
                ).first()
                if previous is None:
                    continue
            elif values.filter(
                decision_id__in=active, decision__first_day=day, code__in=row["values"]
            ).exists():
                continue
            decision = decisions.create(
                first_day=day,
                title=source["title"],
                gazette_url=source["url"],
                read_on=date.fromisoformat(source["readOn"]),
                source_id=source_id,
                article=row["article"],
                is_final=row["isFinal"],
                undoes=previous if undo else None,
            )
            if not undo:
                for code, (number, _unit) in row["values"].items():
                    values.create(decision=decision, code=code, number=Decimal(number))
