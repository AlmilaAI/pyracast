from collections.abc import Iterator

import pytest
from allauth.core.internal import ratelimit
from allauth.socialaccount.models import SocialAccount
from django.core import mail
from django.test import Client, override_settings

from pyracast.accounts.authorization import Member
from pyracast.accounts.invitations import invite_workspace_member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from tests.support.account_sessions import account, session_user
from tests.support.auth_lifecycle import (
    PASSWORD,
    Clock,
    mailed_code,
    measured,
    measured_session,
    submit,
)
from tests.support.company_registration import signup
from tests.support.outbox import deliver_mail
from tests.support.social_accounts import PROVIDERS, begin, complete, serve_provider_profile
from tests.support.workspaces import ACCEPT, invitation_token

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
NEW = "new@example.com"
VERIFY = "auth/email/verify"


@pytest.fixture(autouse=True)
def local_settings() -> Iterator[None]:
    with override_settings(
        MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}},
        SOCIALACCOUNT_PROVIDERS=PROVIDERS,
    ):
        yield


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock(1_800_000_000.0)
    monkeypatch.setattr(ratelimit, "time", clock.reading())
    return clock


def visitor(index: int) -> Client:
    return Client(enforce_csrf_checks=True, REMOTE_ADDR=f"198.51.100.{index}")


def credentials(email: str, password: str = PASSWORD) -> dict[str, str]:
    return {"email": email, "password": password}


@pytest.mark.usefixtures("clock")
@pytest.mark.parametrize("same_session", [False, True])
def test_a_sign_in_after_a_sign_up_answers_alike_for_a_new_and_a_known_address(
    same_session: bool,
) -> None:
    known = account("known").email
    chosen = PASSWORD + "chosen"
    answers = []
    for index, email in enumerate((NEW, known, "missing@example.com")):
        signer = visitor(index)
        if email != "missing@example.com":
            assert signup(signer, credentials(email, chosen)).status_code == 401
        elif same_session:
            continue
        client = signer if same_session else visitor(10 + index)
        answers.append(
            [measured(client, "auth/login", credentials(email, chosen)) for _ in range(6)]
        )

    assert answers == [answers[0]] * len(answers)
    codes = [body["errors"][0]["code"] for _, body, _ in answers[0]]
    assert codes == ["email_password_mismatch"] * 5 + ["too_many_login_attempts"]


def test_a_wrong_sign_up_code_answers_alike_for_a_new_and_a_known_address() -> None:
    answers = []
    for index, email in enumerate((NEW, account("known").email)):
        client = visitor(index)
        assert signup(client, {"email": email}).status_code == 401
        answers.append(
            [
                measured_session(client),
                *(measured(client, VERIFY, {"key": "WRONG-CODE"}) for _ in range(4)),
            ]
        )

    assert answers[0] == answers[1]
    assert [status for status, _, _ in answers[0]] == [401, 400, 400, 400, 409]


def test_the_session_that_signed_up_keeps_its_code_while_another_is_refused() -> None:
    computer, phone = visitor(1), visitor(2)
    assert signup(computer, {"email": NEW}).status_code == 401

    assert submit(phone, "auth/login", credentials(NEW)).status_code == 400
    assert submit(computer, VERIFY, {"key": mailed_code()}).status_code == 200

    assert submit(phone, "auth/login", credentials(NEW)).status_code == 200


def test_a_second_sign_up_leaves_the_first_session_alike_for_a_new_and_a_known_address(
    clock: Clock,
) -> None:
    answers = []
    for index, email in enumerate((NEW, account("known").email)):
        first = visitor(index)
        assert signup(first, {"email": email}).status_code == 401
        clock.advance(61)
        assert signup(visitor(10 + index), {"email": email}).status_code == 401
        answers.append([measured_session(first), measured(first, VERIFY, {"key": "WRONG-CODE"})])

    assert answers[0] == answers[1]
    assert [status for status, _, _ in answers[0]] == [401, 400]


def test_a_second_sign_up_mails_that_the_account_exists_and_keeps_the_first_code(
    clock: Clock,
) -> None:
    first = visitor(1)
    assert signup(first, {"email": NEW}).status_code == 401
    code = mailed_code()
    clock.advance(61)

    assert signup(visitor(2), {"email": NEW}).status_code == 401

    deliver_mail()
    assert mail.outbox[-1].subject == "Your Pyracast account already exists"
    assert submit(first, VERIFY, {"key": code}).status_code == 200


def reset_password(client: Client, chosen: str) -> None:
    assert submit(client, "auth/password/request", {"email": NEW}).status_code == 401
    reset = {"key": mailed_code(), "password": chosen}
    assert submit(client, "auth/login", credentials(NEW)).status_code == 400
    assert submit(client, "auth/password/reset", reset).status_code == 401


def test_a_person_who_closed_the_window_gets_in_by_a_password_reset() -> None:
    details = {"email": NEW, "company_name": "Sunfield Energy"}
    assert signup(visitor(1), details).status_code == 401
    deliver_mail()
    [message] = mail.outbox
    assert "choose Forgot password on the sign-in screen" in str(message.body)
    client, chosen = visitor(2), PASSWORD + "reset"

    reset_password(client, chosen)

    assert submit(client, "auth/login", credentials(NEW, chosen)).status_code == 200
    membership = Membership.objects.get(user=session_user(client))
    assert (membership.tenant.name, membership.role) == ("Sunfield Energy", WorkspaceRole.ADMIN)


def test_an_invited_person_who_closed_the_window_resets_the_password_and_accepts() -> None:
    administrator = account("administrator")
    tenant = Tenant.objects.create(name="Sunfield Energy")
    Membership.objects.create(tenant=tenant, user=administrator, role=WorkspaceRole.ADMIN)
    invite_workspace_member(Member(administrator), tenant.pk, NEW)
    token = invitation_token()
    details = {"email": NEW, "invitation_token": token}
    assert signup(visitor(1), details).status_code == 401
    guest, chosen = visitor(2), PASSWORD + "reset"

    reset_password(guest, chosen)
    assert submit(guest, "auth/login", credentials(NEW, chosen)).status_code == 200

    csrf = guest.get("/api/session/").json()["csrf_token"]
    accepted = guest.post(
        ACCEPT,
        {"token": token},
        content_type="application/json",
        HTTP_X_CSRFTOKEN=csrf,
    )
    assert accepted.status_code == 200
    assert Membership.objects.filter(tenant=tenant, user__email=NEW).exists()


def test_a_provider_sign_in_with_an_unconfirmed_address_still_mails_a_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = serve_provider_profile(monkeypatch)
    user = account("typed", verified=False)
    SocialAccount.objects.create(user=user, provider="google", uid=profile["sub"])
    client = visitor(1)

    assert complete(client, begin(client)).status_code == 401
    assert submit(client, VERIFY, {"key": mailed_code()}).status_code == 200

    assert session_user(client) == user.pk
