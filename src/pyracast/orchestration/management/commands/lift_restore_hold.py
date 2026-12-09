import uuid
from datetime import datetime

from django.core.management import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.orchestration.restore_hold import (
    lift,
    operator,
    preview,
    require_cutoff,
    standing_hold,
)


def moment(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except ValueError as error:
        raise CommandError(f"{value} is not an ISO 8601 time.", returncode=2) from error


def recovery_id(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as error:
        raise CommandError(f"{value} is not a recovery id.", returncode=2) from error


class Command(BaseCommand):
    help = (
        "Preview, then lift, the hold a database restore set. Everything an older writer could "
        "have sent at or before --suppress-through is recorded as possibly sent, never sent again."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--recovery")
        parser.add_argument("--suppress-through")

    def handle(
        self,
        *args: object,
        username: str,
        dry_run: bool,
        recovery: str | None,
        suppress_through: str | None,
        **options: object,
    ) -> None:
        lifting = not dry_run and recovery is not None and suppress_through is not None
        if not lifting and not (dry_run and recovery is None):
            raise CommandError(
                "Give --dry-run [--suppress-through TIME], or --recovery ID --suppress-through "
                "TIME.",
                returncode=2,
            )
        user = operator(username)
        cutoff = None if suppress_through is None else moment(suppress_through)
        now = timezone.now()
        if recovery is not None and cutoff is not None:
            lifted = lift(user, recovery_id(recovery), cutoff, now)
            self.stdout.write(
                f"The hold is lifted: {lifted.deliveries} deliveries and {lifted.mail} mails were "
                f"recorded as possibly sent, {len(lifted.postponed)} trashed plants are kept for "
                "a new warning, and scheduled work resumes at the next dispatcher cycle."
            )
            return
        hold = standing_hold()
        if hold is None:
            raise CommandError("No restore hold stands.", returncode=2)
        chosen = hold.restored_at if cutoff is None else cutoff
        require_cutoff(hold, chosen)
        self.stdout.write("\n".join(preview(hold, chosen, now)))
