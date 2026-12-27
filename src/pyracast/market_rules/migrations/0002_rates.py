import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def seed(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    decisions = apps.get_model("market_rules", "MarketDecision")
    values = apps.get_model("market_rules", "MarketRuleValue")
    database = schema_editor.connection.alias
    for row in json.loads(Path(__file__).with_name("TR.json").read_text())["decisions"]:
        source = row["source"]
        decision = decisions.objects.using(database).create(
            first_day=date.fromisoformat(row["firstDay"]),
            title=source["title"],
            gazette_url=source["url"],
            read_on=date.fromisoformat(source["readOn"]),
            source_id=row["sourceId"],
            article=row["article"],
            is_final=row["isFinal"],
        )
        values.objects.using(database).bulk_create(
            [
                values(
                    decision=decision,
                    code=code,
                    choice=value if unit == "choice" else None,
                    number=None if unit == "choice" else Decimal(value),
                )
                for code, (value, unit) in row["values"].items()
            ]
        )


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [("market_rules", "0001_initial")]
    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.RunPython(seed),
        migrations.RunSQL("""
            CREATE FUNCTION refuse_market_revision() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Market decisions are append-only';
            END $$;
            CREATE TRIGGER market_decision_history BEFORE UPDATE OR DELETE
                ON market_rules_marketdecision
                FOR EACH ROW EXECUTE FUNCTION refuse_market_revision();
            CREATE TRIGGER market_value_history BEFORE UPDATE OR DELETE
                ON market_rules_marketrulevalue
                FOR EACH ROW EXECUTE FUNCTION refuse_market_revision();
        """),
    ]
