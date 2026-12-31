import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Any, cast

import pytest
from django.db import IntegrityError, connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.executor import MigrationExecutor
from psycopg import sql

from pyracast.outreach.refusals import address_digest
from tests.support.domain import NOW
from tests.support.shared_databases import drop_database, server_session

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [("outreach", "0001_initial")]
AFTER = [("outreach", "0002_mail_recipients")]


@contextmanager
def disposable_db(label: str) -> Iterator[BaseDatabaseWrapper]:
    source = str(connections["default"].settings_dict["NAME"])
    prefix = source.removeprefix("test_")[:20] or "pyracast"
    db_name = f"{prefix}_{label}_{uuid.uuid4().hex[:8]}"
    with server_session() as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    alias = f"disposable_{uuid.uuid4().hex[:12]}"
    base = connections.databases["default"]
    connections.databases[alias] = {
        **base,
        "NAME": db_name,
        "OPTIONS": dict(cast(dict[str, object], base.get("OPTIONS", {}))),
    }
    conn = connections[alias]
    conn.connect()
    try:
        yield conn
    finally:
        try:
            conn.close()
        finally:
            with suppress(AttributeError):
                del connections[alias]
            connections.databases.pop(alias, None)
            drop_database(db_name)


def _columns(conn: BaseDatabaseWrapper, table: str) -> set[str]:
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s",
            [table],
        )
        return {str(name) for (name,) in cursor.fetchall()}


def test_mail_recipients_migration_runs_cleanly_on_an_empty_database() -> None:
    with disposable_db("out5_empty") as conn:
        executor = MigrationExecutor(conn)
        leaves = executor.loader.graph.leaf_nodes()
        executor.migrate(leaves)
        assert "held_back_detail" in _columns(conn, "outreach_outreachmail")
        assert not (
            {"address", "recipient_name", "member_id", "contact_id"}
            & _columns(conn, "outreach_outreachmail")
        )
        assert "recipient_id" in _columns(conn, "outreach_mailrefusal")
        assert "mail_id" not in _columns(conn, "outreach_mailrefusal")
        assert {"mail_id", "role", "address", "name", "member_id", "contact_id"} <= _columns(
            conn, "outreach_outreachrecipient"
        )


def test_mail_recipients_migration_moves_rows_refusals_and_duplicate_submissions() -> None:
    with disposable_db("out5_filled") as conn:
        executor = MigrationExecutor(conn)
        targets = [
            node for node in executor.loader.graph.leaf_nodes() if node[0] != "outreach"
        ] + BEFORE
        executor.migrate(targets)
        old = MigrationExecutor(conn).loader.project_state(targets).apps

        def create(label: str, **values: Any) -> Any:
            return old.get_model(label)._default_manager.using(conn.alias).create(**values)

        operator = create(
            "auth.User",
            username="operator",
            email="deniz@pyracast.example",
            is_staff=True,
            is_superuser=True,
            is_active=True,
        )
        member_a = create(
            "auth.User",
            username="ayse",
            email="ayse@firma.example",
            is_active=True,
        )
        member_b = create(
            "auth.User",
            username="mehmet",
            email="mehmet@firma.example",
            is_active=True,
        )
        tenant = create("accounts.Tenant", name="Örnek Enerji")
        contact_1 = create(
            "outreach.Contact",
            firm_name="Göl Enerji",
            name="Ali Tan",
            address="ali@gol.example",
            reason="asked",
            request="Telefonda istedi",
            created_by=operator,
            created_at=NOW,
        )
        contact_2 = create(
            "outreach.Contact",
            firm_name="Göl Enerji",
            name="Ece Kaya",
            address="ece@gol.example",
            reason="asked",
            request="Telefonda istedi",
            created_by=operator,
            created_at=NOW,
        )

        # Two workspace mails sharing one submission (historical one-mail-per-person batch).
        ws_sub = uuid.uuid4()
        mail_a = create(
            "outreach.OutreachMail",
            submission=ws_sub,
            tenant=tenant,
            of_workspace=True,
            firm_name=tenant.name,
            member=member_a,
            recipient_name="Ayşe Gök",
            address="ayse@firma.example",
            subject="Konu",
            message="Merhaba",
            author=operator,
            created_at=NOW,
        )
        mail_b = create(
            "outreach.OutreachMail",
            submission=ws_sub,
            tenant=tenant,
            of_workspace=True,
            firm_name=tenant.name,
            member=member_b,
            recipient_name="Mehmet Demir",
            address="mehmet@firma.example",
            subject="Konu",
            message="Merhaba",
            author=operator,
            created_at=NOW,
        )
        # Copy pointing to mail_a shares ws_sub.
        copy_mail = create(
            "outreach.OutreachMail",
            submission=ws_sub,
            copy_of=mail_a,
            of_workspace=False,
            firm_name=tenant.name,
            recipient_name="Ayşe Gök",
            address="deniz@pyracast.example",
            subject="Konu",
            message="Merhaba",
            author=operator,
            created_at=NOW,
        )
        # Two typed-firm mails sharing one submission.
        typed_sub = uuid.uuid4()
        typed_1 = create(
            "outreach.OutreachMail",
            submission=typed_sub,
            of_workspace=False,
            firm_name="Göl Enerji",
            contact=contact_1,
            recipient_name="Ali Tan",
            address="ali@gol.example",
            subject="Konu",
            message="Merhaba",
            author=operator,
            created_at=NOW,
        )
        typed_2 = create(
            "outreach.OutreachMail",
            submission=typed_sub,
            of_workspace=False,
            firm_name="Göl Enerji",
            contact=contact_2,
            recipient_name="Ece Kaya",
            address="ece@gol.example",
            subject="Konu",
            message="Merhaba",
            author=operator,
            created_at=NOW,
        )
        deleted_tenant = create("accounts.Tenant", name="Eski Enerji")
        reserved = uuid.uuid5(ws_sub, f"mail-{mail_b.pk}")
        orphan = create(
            "outreach.OutreachMail",
            submission=reserved,
            tenant=deleted_tenant,
            of_workspace=True,
            firm_name=deleted_tenant.name,
            address="info@eski.example",
            subject="Konu",
            message="Merhaba",
            author=operator,
            created_at=NOW,
        )
        deleted_tenant.delete(using=conn.alias)
        refusal = create(
            "outreach.MailRefusal",
            address_digest=address_digest("mehmet@firma.example"),
            source="link",
            mail=mail_b,
            refused_at=NOW,
        )

        MigrationExecutor(conn).migrate(AFTER)
        new = MigrationExecutor(conn).loader.project_state(AFTER).apps
        mail_model = new.get_model("outreach", "OutreachMail")
        recipient_model = new.get_model("outreach", "OutreachRecipient")
        refusal_model = new.get_model("outreach", "MailRefusal")
        contact_model = new.get_model("outreach", "Contact")

        recipients = {row.mail_id: row for row in recipient_model.objects.using(conn.alias).all()}
        assert len(recipients) == 6
        assert (
            recipients[mail_a.pk].role,
            recipients[mail_a.pk].address,
            recipients[mail_a.pk].name,
            recipients[mail_a.pk].member_id,
            recipients[mail_a.pk].contact_id,
        ) == ("to", "ayse@firma.example", "Ayşe Gök", member_a.pk, None)
        assert (
            recipients[typed_1.pk].role,
            recipients[typed_1.pk].address,
            recipients[typed_1.pk].contact_id,
        ) == ("to", "ali@gol.example", contact_1.pk)
        assert recipients[copy_mail.pk].address == "deniz@pyracast.example"

        moved_refusal = refusal_model.objects.using(conn.alias).get(pk=refusal.pk)
        assert moved_refusal.recipient_id == recipients[mail_b.pk].pk
        assert moved_refusal.address_digest == address_digest("mehmet@firma.example")

        # Primary rows kept their submission; secondary duplicate rows received distinct ones.
        new_mail_a = mail_model.objects.using(conn.alias).get(pk=mail_a.pk)
        new_mail_b = mail_model.objects.using(conn.alias).get(pk=mail_b.pk)
        new_copy = mail_model.objects.using(conn.alias).get(pk=copy_mail.pk)
        new_typed_1 = mail_model.objects.using(conn.alias).get(pk=typed_1.pk)
        new_typed_2 = mail_model.objects.using(conn.alias).get(pk=typed_2.pk)
        assert new_mail_a.submission == ws_sub
        assert new_mail_b.submission == uuid.uuid5(ws_sub, f"mail-{mail_b.pk}-1")
        assert new_copy.submission == ws_sub
        assert new_typed_1.submission == typed_sub
        assert new_typed_2.submission != typed_sub

        new_orphan = mail_model.objects.using(conn.alias).get(pk=orphan.pk)
        assert (new_orphan.tenant_id, new_orphan.of_workspace, new_orphan.submission) == (
            None,
            True,
            reserved,
        )
        assert recipients[orphan.pk].address == "info@eski.example"

        # Case-insensitive unique constraint on (Lower(address), mail) rejects duplicates.
        with pytest.raises(IntegrityError):
            recipient_model.objects.using(conn.alias).create(
                mail_id=mail_a.pk,
                role="cc",
                address="AYSE@FIRMA.EXAMPLE",
                name="Duplicate",
            )

        # Contact name and reason are now optional.
        blank_contact = contact_model.objects.using(conn.alias).create(
            firm_name="Göl Enerji",
            name="",
            address="yeni@gol.example",
            reason="",
            created_by_id=operator.pk,
            created_at=NOW,
        )
        assert (blank_contact.name, blank_contact.reason) == ("", "")


def test_a_refusal_gets_its_own_address_and_goes_back_with_the_former_ways() -> None:
    with disposable_db("iys_ways") as conn:
        executor = MigrationExecutor(conn)
        leaves = [node for node in executor.loader.graph.leaf_nodes() if node[0] != "outreach"]
        before = [*leaves, ("outreach", "0005_closed_by_deletion")]
        after = [*leaves, ("outreach", "0006_register")]
        executor.migrate(before)
        old = MigrationExecutor(conn).loader.project_state(before).apps

        def create(label: str, **values: Any) -> Any:
            return old.get_model(label)._default_manager.using(conn.alias).create(**values)

        operator = create("auth.User", username="operator", email="deniz@pyracast.example")
        mail = create(
            "outreach.OutreachMail",
            submission=uuid.uuid4(),
            firm_name="Örnek Enerji",
            subject="Konu",
            message="Merhaba",
            author=operator,
            created_at=NOW,
        )
        for number in range(4):
            recipient = create(
                "outreach.OutreachRecipient",
                mail=mail,
                role="to",
                address=f"Kisi{number}@Firma.example",
            )
            create(
                "outreach.MailRefusal",
                address_digest=address_digest(recipient.address),
                recipient=recipient,
                source="link",
                refused_at=NOW,
            )

        MigrationExecutor(conn).migrate(after)
        new = MigrationExecutor(conn).loader.project_state(after).apps
        refusals = new.get_model("outreach", "MailRefusal").objects.using(conn.alias)
        rows = refusals.order_by("address")
        assert list(rows.values_list("address", "firm_name")) == [
            (f"kisi{number}@firma.example", "Örnek Enerji") for number in range(4)
        ]
        ways = ("link", "typed", "reply", "phone")
        for row, way in zip(rows, ways, strict=True):
            refusals.filter(pk=row.pk).update(source=way)
        mails = new.get_model("outreach", "OutreachMail").objects.using(conn.alias)
        mails.update(held_back="no_refusal_link")

        MigrationExecutor(conn).migrate(before)
        former = old.get_model("outreach", "MailRefusal").objects.using(conn.alias)
        assert list(former.order_by("pk").values_list("source", flat=True)) == [
            "link",
            "link",
            "told",
            "told",
        ]
        assert type(mail)._default_manager.using(conn.alias).get().held_back == "not_sent"
