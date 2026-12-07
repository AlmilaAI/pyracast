from django.apps import AppConfig
from django.core.checks import Tags, register


class HostedWeatherConfig(AppConfig):
    name = "pyracast.hosted_weather"
    label = "hosted_weather"

    def ready(self) -> None:
        from .checks import check_paid_key

        register(Tags.security, deploy=True)(check_paid_key)
