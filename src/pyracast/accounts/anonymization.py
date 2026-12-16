from typing import Any

from django.contrib.auth.models import User


def anonymized(account_id: int) -> dict[str, Any]:
    # Keep platform flags so customers still see past actions attributed to support.
    return {
        "username": f"erased-{account_id}",
        "email": "",
        "first_name": "",
        "last_name": "",
        "is_active": False,
        "last_login": None,
    }


def is_erased(account: User) -> bool:
    return not account.has_usable_password() and all(
        getattr(account, field) == value for field, value in anonymized(account.pk).items()
    )
