from copy import copy

from django.core.exceptions import FieldError
from django.db import connections, models, transaction
from django.db.models import Manager, QuerySet
from psycopg import sql


def replace_rows[M: models.Model](rows: QuerySet[M] | Manager[M], **changes: object) -> int:
    """Replace immutable test rows in place inside one transaction while deferred FKs stay valid."""
    queryset = rows.all()
    model = queryset.model
    for name in changes:
        field = model._meta.get_field(name)
        if not isinstance(field, models.Field) or not field.concrete or field.many_to_many:
            raise FieldError(f"{model._meta.object_name} has no concrete field named {name!r}")
    existing = list(queryset)
    if not existing:
        return 0
    pk_field = model._meta.pk
    assert pk_field is not None
    assert pk_field.column is not None
    using = queryset.db
    with transaction.atomic(using=using):
        with connections[using].cursor() as cursor:
            cursor.execute(
                sql.SQL("DELETE FROM {} WHERE {} = ANY(%s)").format(
                    sql.Identifier(model._meta.db_table),
                    sql.Identifier(pk_field.column),
                ),
                [[row.pk for row in existing]],
            )
        for row in existing:
            clone = copy(row)
            for name, value in changes.items():
                setattr(clone, name, value)
            clone.save_base(raw=True, force_insert=True, using=using)
    return len(existing)
