from collections.abc import Iterator

from cryptography.fernet import InvalidToken
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.views.decorators.debug import sensitive_variables

from pyracast.encryption import secret_cipher
from pyracast.links.models import SourceAccount, SourceReply


def _has_discovery() -> bool:
    with connection.cursor() as cursor:
        columns = connection.introspection.get_table_description(
            cursor, SourceAccount._meta.db_table
        )
    return any(column.name == "discovery" for column in columns)


@sensitive_variables()
def link_secrets(*, rotate: bool = False) -> Iterator[tuple[str, str]]:
    tables = connection.introspection.table_names()
    for model, fields in (
        (
            SourceAccount,
            {
                "secret": b"link-secret",
                "candidate": b"link-secret",
                "session": b"link-session",
                "discovery": b"link-sites",
            },
        ),
        (SourceReply, {"payload": b"link-reply"}),
    ):
        if model._meta.db_table not in tables:
            if ("links", "0001_initial") not in MigrationRecorder(connection).applied_migrations():
                return
            yield "unreadable", model._meta.db_table
            continue
        # Release checks the old schema before applying the new migration.
        if model is SourceAccount and not _has_discovery():
            applied = MigrationRecorder(connection).applied_migrations()
            if ("links", "0002_workspace_connections") in applied:
                yield "unreadable", "links_sourceaccount discovery"
            del fields["discovery"]
        rows = model.objects.order_by("pk").values_list("pk", *fields)
        if rotate:
            rows = rows.select_for_update()
        ciphers = {
            key: (secret_cipher(key, primary_only=True), secret_cipher(key))
            for key in fields.values()
        }
        for pk, *values in rows.iterator(chunk_size=16):
            for name, value in zip(fields, values, strict=True):
                if value:
                    primary, all_keys = ciphers[fields[name]]
                    token = bytes(value)
                    label = f"{model._meta.db_table} {pk} {name}"
                    try:
                        primary.decrypt(token)
                    except InvalidToken:
                        try:
                            clear = all_keys.decrypt(token)
                        except InvalidToken:
                            yield "unreadable", label
                        else:
                            if rotate:
                                model.objects.filter(pk=pk).update(**{name: primary.encrypt(clear)})
                            yield "fallback", label
                    else:
                        yield "primary", label
