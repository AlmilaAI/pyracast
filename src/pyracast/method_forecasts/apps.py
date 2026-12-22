from django.apps import AppConfig


class MethodForecastsConfig(AppConfig):
    name = "pyracast.method_forecasts"
    label = "method_forecasts"

    def ready(self) -> None:
        from pyracast.plants.stop_checks import open_stop_check_due

        from .open_stop_runtime import check_changed_plant

        open_stop_check_due.connect(check_changed_plant, dispatch_uid="pyracast.check_open_stop")
