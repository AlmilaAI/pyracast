from collections.abc import Mapping
from datetime import datetime, timedelta

from .contract import Member

# Inferred provider publication lags from the observed morning runs, by the number under which past
# days record them. A changed lag is a new entry: the days calculated by an older one name it.
PUBLICATION_LAGS: Mapping[int, Mapping[Member, timedelta]] = {
    1: {
        Member.ICON_GLOBAL: timedelta(hours=5),
        Member.GFS: timedelta(hours=5, minutes=30),
        Member.AIFS025: timedelta(hours=6, minutes=30),
        Member.IFS025: timedelta(hours=8),
    }
}
PRESENT_LAGS = max(PUBLICATION_LAGS)
PUBLICATION_LAG = PUBLICATION_LAGS[PRESENT_LAGS]


def published_at(member: Member, run_time: datetime, lags: int = PRESENT_LAGS) -> datetime:
    return run_time + PUBLICATION_LAGS[lags][member]
