from typing import Any

import dramatiq
from dramatiq import Broker
from dramatiq.broker import MessageProxy

from pyracast.log_context import bind_context, clear_context


class LogContextMiddleware(dramatiq.Middleware):
    """Bind actor/queue/message_id (and integer job_id) around Dramatiq execution."""

    def before_process_message(self, broker: Broker, message: MessageProxy) -> None:
        clear_context()
        fields: dict[str, object] = {
            "actor": message.actor_name,
            "queue": message.queue_name,
            "message_id": message.message_id,
        }
        if message.args and type(message.args[0]) is int:
            fields["job_id"] = message.args[0]
        bind_context(**fields)

    def after_process_message(
        self,
        broker: Broker,
        message: MessageProxy,
        *,
        result: Any | None = None,
        exception: BaseException | None = None,
    ) -> None:
        clear_context()

    def after_skip_message(self, broker: Broker, message: MessageProxy) -> None:
        clear_context()
