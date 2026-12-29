from threading import Lock

# Shared across heavy workbook/CSV exports so Gunicorn's 2-thread worker always leaves one thread
# free for normal interactive API traffic.
HEAVY_EXPORT_LOCK = Lock()
HEAVY_EXPORT_RETRY_SECONDS = 5
