from django.db import connection

PUBLISH_LOCK = 0x50595254
FORWARD_UPDATE_LOCK = 0x50595255


def try_admission_lock() -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [PUBLISH_LOCK])
        return bool(cursor.fetchone() == (True,))


def try_forward_update_lock() -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [FORWARD_UPDATE_LOCK])
        return bool(cursor.fetchone() == (True,))


def lock_admission() -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [PUBLISH_LOCK])
