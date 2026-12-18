from datetime import timedelta

DAY = timedelta(days=1)
DAILY_RETRY = timedelta(days=1, hours=9)
PUBLICATION_DEADLINE = DAILY_RETRY + 2 * DAY
RETURN_PAUSES = (timedelta(hours=1), timedelta(hours=6), DAY)
HISTORY_DAYS = 366
