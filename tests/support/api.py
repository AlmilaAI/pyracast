from uuid import uuid4

from allauth.account.internal.flows.login import get_authentication_records, record_authentication
from allauth.mfa.models import Authenticator
from django.conf import settings
from django.contrib.auth.models import User
from django.test import Client, RequestFactory

from tests.support.step_up import stamped


def verified_admin(
    *, enforce_csrf_checks: bool = False, confirmed: bool = True, proof_age: float = 0
) -> tuple[Client, User]:
    username = (
        f"operator-{uuid4().hex[:8]}"
        if User.objects.filter(username="operator").exists()
        else "operator"
    )
    user = User.objects.create_user(username=username, is_superuser=True, is_staff=True)
    authenticator = Authenticator.objects.create(user=user, type="totp", data={})
    client = Client(enforce_csrf_checks=enforce_csrf_checks)
    client.force_login(user)
    request = RequestFactory().get("/admin/")
    request.user = user
    request.session = client.session
    record_authentication(request, user, method="mfa", type="totp", id=authenticator.pk)
    record = get_authentication_records(request, user)[-1]
    record["at"] -= proof_age
    if confirmed:
        record["reauthenticated"] = True
    stamped(request, user)
    request.session.save()
    return client, user


def expired_admin() -> tuple[Client, User]:
    """An operator still signed in whose console proof just ended."""
    return verified_admin(proof_age=settings.PYRACAST_CONSOLE_PROOF_SECONDS)
