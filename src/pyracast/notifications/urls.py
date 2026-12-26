from django.urls import path

from pyracast.notifications.stop_views import (
    ForecastMailStopPreviewView,
    ForecastMailStopView,
    OneClickStopView,
    ResumeForecastMailView,
)
from pyracast.notifications.views import ReminderPreviewView, RemindersView

urlpatterns = [
    path("forecast-email/stop/", ForecastMailStopView.as_view()),
    path("forecast-email/stop/preview/", ForecastMailStopPreviewView.as_view()),
    path("forecast-email/one-click/<str:token>/", OneClickStopView.as_view()),
    path(
        "tenants/<int:tenant_id>/regions/<int:region_id>/reminders/resume/",
        ResumeForecastMailView.as_view(),
    ),
    path("tenants/<int:tenant_id>/regions/<int:region_id>/reminders/", RemindersView.as_view()),
    path(
        "tenants/<int:tenant_id>/regions/<int:region_id>/reminders/preview/",
        ReminderPreviewView.as_view(),
    ),
]
