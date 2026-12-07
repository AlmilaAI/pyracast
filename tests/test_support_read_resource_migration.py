import pytest
from django.db import connection

from pyracast.accounts.models import Tenant
from tests.support.migrations import checks, constraints, migrate, reset_to_leaf
from tests.support.support_visits import operator_in_visit

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

PREVIOUS = ("accounts", "0012_platform_accounts_hold_no_membership")
BY_RESOURCE = ("accounts", "0013_support_reads_by_resource")


def test_reads_stored_by_screen_keep_their_word_as_resource() -> None:
    _, visit = operator_in_visit(Tenant.objects.create(name="Visited workspace"))
    migrate(PREVIOUS)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO accounts_supportread (visit_id, screen, site_id, read_at) "
                "VALUES (%s, 'forecast', 7, %s)",
                [visit.pk, visit.started_at],
            )
        migrate(BY_RESOURCE)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT resource, site_id FROM accounts_supportread WHERE visit_id = %s",
                [visit.pk],
            )
            assert cursor.fetchall() == [("forecast", 7)]
        assert "supportread_screen_chk" not in checks("accounts_supportread")
        assert constraints("accounts_supportread")["supportread_once_uniq"]["columns"] == [
            "visit_id",
            "resource",
            "site_id",
        ]
    finally:
        reset_to_leaf()
