from django.apps import AppConfig


def _wake_forward_forecast_updates(*, plant_id: int, **_signal: object) -> None:
    from .background import wake_forward_forecast_updates

    wake_forward_forecast_updates(plant_id)


def _publish_forward_forecast_updates(**_signal: object) -> None:
    from .background import publish_forward_forecast_updates

    publish_forward_forecast_updates()


def _publish_next_weather(**_signal: object) -> None:
    from .background import publish_next_weather

    publish_next_weather()


def _publish_late_stops(*, plant_id: int, **_signal: object) -> None:
    from .background import publish_late_stops

    publish_late_stops(plant_id)


class OrchestrationConfig(AppConfig):
    name = "pyracast.orchestration"

    def ready(self) -> None:
        from pyracast import slow_statements
        from pyracast.method_forecasts.weather_history_state import weather_place_freed
        from pyracast.plants.forecast_update_wakes import (
            forecast_update_due,
            forward_forecast_update_ready,
        )
        from pyracast.plants.stop_checks import late_stops_due

        slow_statements.install()
        forecast_update_due.connect(
            _wake_forward_forecast_updates,
            dispatch_uid="pyracast.wake_forward_forecast_updates",
        )
        forward_forecast_update_ready.connect(
            _publish_forward_forecast_updates,
            dispatch_uid="pyracast.publish_forward_forecast_updates",
        )
        weather_place_freed.connect(
            _publish_next_weather, dispatch_uid="pyracast.publish_next_weather"
        )
        late_stops_due.connect(_publish_late_stops, dispatch_uid="pyracast.publish_late_stops")
