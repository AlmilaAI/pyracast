from collections.abc import Sequence
from enum import StrEnum


class MailFailure(StrEnum):
    NOT_SENT = "mail_not_sent"
    CONFIGURATION_INVALID = "mail_configuration_invalid"
    CREDENTIALS_REJECTED = "mail_credentials_rejected"
    AUTHORIZATION_REVOKED = "mail_authorization_revoked"
    RATE_LIMITED = "mail_rate_limited"
    REJECTED = "mail_rejected"
    SENDER_FORBIDDEN = "mail_sender_forbidden"
    PREPARATION_FAILED = "mail_preparation_failed"
    OUTCOME_UNCERTAIN = "mail_outcome_uncertain"


SENDER_FAILURES = (
    MailFailure.CREDENTIALS_REJECTED,
    MailFailure.AUTHORIZATION_REVOKED,
    MailFailure.SENDER_FORBIDDEN,
)


class NotSentError(Exception):
    """The transport guarantees that the message was not accepted for delivery."""

    default_code = MailFailure.NOT_SENT

    def __init__(
        self,
        message: str = "",
        *,
        code: MailFailure | None = None,
        rejected_recipients: Sequence[str] = (),
    ) -> None:
        super().__init__(message)
        self.code = code or self.default_code
        self.rejected_recipients = tuple(rejected_recipients)

    @property
    def refuses_message(self) -> bool:
        """The message itself, not the sender account or the connection."""
        return self.code == MailFailure.REJECTED


class PermanentlyNotSentError(NotSentError):
    """Retrying cannot succeed without a configuration or content change."""

    default_code = MailFailure.REJECTED


class DeliveryUncertainError(Exception):
    """Transmission may have succeeded; retrying can duplicate delivery."""

    code = MailFailure.OUTCOME_UNCERTAIN


class SendCancelledError(Exception):
    """The caller withdrew transmission authority before the mail transaction began."""
