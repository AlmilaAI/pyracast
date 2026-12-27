from django.apps import AppConfig


class OrchestrationConfig(AppConfig):
    name = "pyracast.orchestration"

    def ready(self) -> None:
        from pyracast import slow_statements

        slow_statements.install()
