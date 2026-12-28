from django.db import models


class DayReason(models.TextChoices):
    """Why a day of the production comparison is not compared."""

    FORECAST_NOT_AVAILABLE = "forecast_not_available"
    NO_FORECAST_AT_TIME = "no_forecast_at_time"
    NO_FORECAST_BEFORE_1530 = "no_forecast_before_1530"
    INVALID_FORECAST_DATA = "invalid_forecast_data"
    INCOMPLETE_OR_INVALID_DAY = "incomplete_or_invalid_day"
    PRODUCTION_NOT_IN_YET = "production_not_in_yet"
    FORECAST_UPDATE_FAILED = "forecast_update_failed"
    FORECAST_UPDATING = "forecast_updating"
    CURTAILED = "curtailed"
