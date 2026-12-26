import smtplib
from collections.abc import Buffer, Sequence


class SMTP(smtplib.SMTP):
    def __init__(self) -> None:
        super().__init__()
        self.does_esmtp = True
        self.esmtp_features = {"size": "1000000"}
        self.recipient_responses: dict[str, tuple[int, bytes]] = {}
        self.sender_response = (250, b"ok")
        self.data_response = (250, b"accepted")
        self.data_error: Exception | None = None
        self.helo_error: Exception | None = None
        self.sender_error: Exception | None = None
        self.reset_error: Exception | None = None
        self.reset_response = (250, b"reset")
        self.envelope: list[str] = []
        self.content: list[bytes] = []
        self.options: Sequence[str] = []
        self.resets = 0
        self.closed = False

    def ehlo_or_helo_if_needed(self) -> None:
        if self.helo_error is not None:
            raise self.helo_error

    def mail(self, sender: str, options: Sequence[str] = ()) -> tuple[int, bytes]:
        if self.sender_error is not None:
            raise self.sender_error
        self.options = options
        return self.sender_response

    def rcpt(self, recip: str, options: Sequence[str] = ()) -> tuple[int, bytes]:
        self.envelope.append(recip)
        return self.recipient_responses.get(recip, (250, b"ok"))

    def data(self, msg: Buffer | str) -> tuple[int, bytes]:
        assert isinstance(msg, bytes)
        self.content.append(msg)
        if self.data_error is not None:
            raise self.data_error
        return self.data_response

    def rset(self) -> tuple[int, bytes]:
        self.resets += 1
        if self.reset_error is not None:
            raise self.reset_error
        return self.reset_response

    def quit(self) -> tuple[int, bytes]:
        self.close()
        return 221, b"bye"

    def close(self) -> None:
        self.closed = True
