from datetime import datetime, timedelta

from .contract import Member

# Inferred provider publication lags from the observed morning runs.
PUBLICATION_LAG = {
    Member.ICON_GLOBAL: timedelta(hours=5),
    Member.GFS: timedelta(hours=5, minutes=30),
    Member.AIFS025: timedelta(hours=6, minutes=30),
    Member.IFS025: timedelta(hours=8),
}


def published_at(member: Member, run_time: datetime) -> datetime:
    return run_time + PUBLICATION_LAG[member]
