from datetime import datetime

from pyracast.accounts.authorization import Platform
from pyracast.method_forecasts import weather_withdrawal as operations
from pyracast.notifications.issue_mail_status import live_issue_mail_statuses


def preview_run_withdrawal(
    access: Platform, run_id: int, *, now: datetime
) -> operations.WithdrawalPreview:
    return operations.preview_run_withdrawal(
        access, run_id, now=now, mail_statuses=live_issue_mail_statuses
    )


def withdraw_hosted_run(
    access: Platform, run_id: int, *, reason: str, preview_token: str, now: datetime
) -> operations.HostedRunWithdrawal:
    return operations.withdraw_hosted_run(
        access,
        run_id,
        reason=reason,
        preview_token=preview_token,
        now=now,
        mail_statuses=live_issue_mail_statuses,
    )
