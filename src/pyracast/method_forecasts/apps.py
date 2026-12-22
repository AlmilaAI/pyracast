from django.apps import AppConfig


def _check_changed_plant(*, plant_id: int, **_signal: object) -> None:
    from .open_stop_runtime import check_changed_plant

    check_changed_plant(plant_id)


class MethodForecastsConfig(AppConfig):
    name = "pyracast.method_forecasts"
    label = "method_forecasts"

    def ready(self) -> None:
        from pyracast.plants.stop_checks import open_stop_check_due

        open_stop_check_due.connect(_check_changed_plant, dispatch_uid="pyracast.check_open_stop")
