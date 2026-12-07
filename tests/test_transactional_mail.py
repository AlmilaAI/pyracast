import re
from datetime import timedelta
from hashlib import sha256

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.template import TemplateDoesNotExist
from django.template.loader import render_to_string
from django.test import override_settings
from django.utils import dateformat, timezone, translation
from django.utils.html import escape

from pyracast.accounts.adapters import AccountAdapter
from pyracast.accounts.authorization import Member
from pyracast.accounts.invitations import invite_workspace_member
from pyracast.accounts.models import (
    Membership,
    Tenant,
    UserLanguagePreference,
    WorkspaceInvitation,
    WorkspaceRole,
)
from tests.support.account_mail import TIME_FORMATS, TURKIYE
from tests.support.outbox import deliver_mail


def test_unknown_account_mail_template_is_not_rendered_as_a_code_message() -> None:
    with pytest.raises(TemplateDoesNotExist):
        AccountAdapter().render_mail("account/email/unsupported", "member@example.com", {})


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("kind", ["email_confirmation_signup", "password_reset_code", "login_code"])
def test_authentication_code_mail_has_accessible_html_and_matching_plain_text(
    language: str, kind: str
) -> None:
    with translation.override(language):
        message = AccountAdapter().render_mail(
            f"account/email/{kind}",
            "member@example.com",
            {
                "code": "012345",
                "user": User(username="member"),
            },
        )

    assert isinstance(message, EmailMultiAlternatives)
    assert message.to == ["member@example.com"]
    assert "012345" in str(message.body)
    assert len(message.alternatives) == 1
    html, mimetype = message.alternatives[0]
    assert isinstance(html, str)
    assert mimetype == "text/html"
    assert f'<html lang="{language}" dir="ltr">' in html
    assert html.count("012345") == 1
    assert "<h1" in html
    assert "<script" not in html
    assert "<button" not in html
    assert "10" in html
    assert ("dakika" if language == "tr" else "minutes") in html


@pytest.mark.parametrize(
    ("language", "kind", "minutes", "subject", "text_hash", "html_hash"),
    [
        (
            "en",
            "email_confirmation",
            10,
            "Your Pyracast verification code",
            "b51b8e1608e282c5d5cade3442f026effd5cf261f9e474bff282d17bd1a46274",
            "4e6ad21eb6d1fc5eecaddeb3c0d64c172ef79a565b09b009f0ad15db59c489a0",
        ),
        (
            "en",
            "email_confirmation_signup",
            10,
            "Your Pyracast verification code",
            "b51b8e1608e282c5d5cade3442f026effd5cf261f9e474bff282d17bd1a46274",
            "621ab016db04d23f4b18d355c034d8fb1278fb0204d875cd7d06beaced7eb8a9",
        ),
        (
            "en",
            "login_code",
            3,
            "Your Pyracast verification code",
            "497bc68039927d70909c25b5c1dc6ab59b48f3e29caf513a3124c37e4654f5b5",
            "784fdb5d3215e1e6e1ec0d70ce0dc14e4ec2b65e7fe10755b4338c2e71249ee1",
        ),
        (
            "en",
            "password_reset_code",
            10,
            "Password reset code",
            "cd8cdda2bfdd8590e31cbfaa658b21d75bb41947b0caf44c5149b061f128675e",
            "6bb3d85e8d9de6c2bb8013862c5598e434f3d1f7721385e4879424bf9d9e53b8",
        ),
        (
            "tr",
            "email_confirmation",
            10,
            "Pyracast doğrulama kodunuz",
            "91d190d1877c009753333a4ccf492989811def90156ac272877a2f619d75dc9d",
            "72d34c1c29b8d6e33235aaf93ace57a7da9b90ff7d3839ea0a16c50701b6cb76",
        ),
        (
            "tr",
            "email_confirmation_signup",
            10,
            "Pyracast doğrulama kodunuz",
            "91d190d1877c009753333a4ccf492989811def90156ac272877a2f619d75dc9d",
            "bb6ee0d8f5a69c6428281925c150b30cfb4eba65bddccc3ab232cfc5fee7afbb",
        ),
        (
            "tr",
            "login_code",
            3,
            "Pyracast doğrulama kodunuz",
            "a5dfeea66c87664c51cd1ace896bb14b2742c01576c7e1571105b771b3e681cb",
            "884fbc03424964abf123260c7107502a8e0b7ea3a63537f17a86032bed8f53ce",
        ),
        (
            "tr",
            "password_reset_code",
            10,
            "Şifre s\u0131f\u0131rlama kodu",
            "1e44920fd3525785aea2e8a727bc6821de6130640d29f791513cee5a8169c2d5",
            "0f1dc801f9e12df27a181800b531b75f8608606e88586768d1c4a38129a98963",
        ),
    ],
)
def test_authentication_code_mail_preserves_rendered_bytes(
    language: str, kind: str, minutes: int, subject: str, text_hash: str, html_hash: str
) -> None:
    prefix = f"account/email/{kind}"
    context = {"code": "012345", "user": User(username="member")}
    with translation.override(language):
        raw_html = render_to_string(
            f"{prefix}_message.html", {**context, "code_timeout_minutes": minutes}
        )
        message = AccountAdapter().render_mail(prefix, "member@example.com", context)

    assert message.subject == subject
    assert sha256(str(message.body).encode("utf-8")).hexdigest() == text_hash
    assert sha256(raw_html.encode("utf-8")).hexdigest() == html_hash
    assert message.alternatives == [(raw_html.strip(), "text/html")]


@pytest.mark.parametrize(
    ("kind", "minutes"),
    [("email_confirmation", 30), ("password_reset_code", 20), ("login_code", 5)],
)
@override_settings(
    ACCOUNT_EMAIL_VERIFICATION_BY_CODE_TIMEOUT=1800,
    ACCOUNT_PASSWORD_RESET_BY_CODE_TIMEOUT=1200,
    ACCOUNT_LOGIN_BY_CODE_TIMEOUT=300,
)
def test_code_mail_expiry_matches_the_configured_flow(kind: str, minutes: int) -> None:
    with translation.override("en"):
        message = AccountAdapter().render_mail(
            f"account/email/{kind}", "member@example.com", {"code": "012345"}
        )

    assert f"{minutes} minutes" in str(message.body)
    assert f"{minutes} minutes" in str(message.alternatives[0][0])


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
@override_settings(
    MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
)
def test_invitation_mail_has_private_action_and_escaped_workspace(language: str) -> None:
    tenant = Tenant.objects.create(name='<img src=x onerror="unsafe"> & Solar')
    actor = User.objects.create_user(username="administrator", email="admin@example.com")
    Membership.objects.create(tenant=tenant, user=actor, role=WorkspaceRole.ADMIN)
    UserLanguagePreference.objects.create(user=actor, language=language)

    invitation = invite_workspace_member(Member(actor), tenant.pk, "guest@example.com")

    deliver_mail()
    message = mail.outbox[-1]
    assert isinstance(message, EmailMultiAlternatives)
    invitation.refresh_from_db()
    assert invitation.delivery_status == "sent"
    assert message.to == ["guest@example.com"]
    assert tenant.name in str(message.body)
    html = message.alternatives[0][0]
    assert isinstance(html, str)
    assert f'<html lang="{language}" dir="ltr">' in html
    assert '<img src=x onerror="unsafe">' not in html
    assert "&lt;img" in html
    assert "/app/invitation/#token=" in html
    assert "?token=" not in html
    assert ("Daveti incele" if language == "tr" else "Review invitation") in html


INVITATION_TEXT = {
    "en": (
        "Workspace invitation",
        "You are invited to Solar.",
        "Invited role: Member\nInvitation expires: {deadline} (UTC+3)",
        "Sign in or create an account with guest@example.com, then verify your email to "
        "accept the invitation.",
        "Review invitation: ",
    ),
    "tr": (
        "Çal\u0131şma alan\u0131 daveti",
        "Solar çal\u0131şma alan\u0131na davet edildiniz.",
        "Davet edildiğiniz rol: Üye\nDavetin son geçerlilik zaman\u0131: {deadline} (UTC+3)",
        "guest@example.com adresiyle giriş yap\u0131n veya hesap oluşturun, "
        "ard\u0131ndan daveti kabul "
        "etmek için e-posta adresinizi doğrulay\u0131n.",
        "Daveti incele: ",
    ),
}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
@override_settings(
    MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
)
def test_invitation_mail_names_the_role_and_the_stored_deadline_in_both_parts(
    language: str,
) -> None:
    tenant = Tenant.objects.create(name="Solar")
    actor = User.objects.create_user(username="administrator", email="admin@example.com")
    Membership.objects.create(tenant=tenant, user=actor, role=WorkspaceRole.ADMIN)
    invitation = invite_workspace_member(
        Member(actor), tenant.pk, "guest@example.com", language=language
    )
    deadline = (timezone.now() + timedelta(days=3)).replace(second=0, microsecond=0)
    WorkspaceInvitation.objects.filter(pk=invitation.pk).update(expires_at=deadline)

    deliver_mail()

    message = mail.outbox[-1]
    with translation.override(language):
        shown = dateformat.format(deadline.astimezone(TURKIYE), TIME_FORMATS[language])
    heading, invited, lines, step, action = INVITATION_TEXT[language]
    lines = lines.format(deadline=shown)
    assert str(message.body).startswith(
        "\n\n".join(["Pyracast", heading, invited, lines, step, action])
    )
    assert isinstance(message, EmailMultiAlternatives)
    html = message.alternatives[0][0]
    assert isinstance(html, str)
    assert re.findall(r"<h1[^>]*>(.*?)</h1>", html) == [escape(heading)]
    shown_lines = [escape(line).replace(": ", ":</strong> ", 1) for line in lines.split("\n")]
    position = html.index("</h1>")
    for part in [escape(invited), *shown_lines, escape(step), escape(action.removesuffix(": "))]:
        found = html.find(part, position)
        assert found >= 0, part
        position = found + len(part)
