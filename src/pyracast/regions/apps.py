from django.apps import AppConfig


class RegionsConfig(AppConfig):
    name = "pyracast.regions"

    def ready(self) -> None:
        from pyracast.accounts.invitations import register_approved_workspaces
        from pyracast.regions.models import approved_workspace_ids

        register_approved_workspaces(approved_workspace_ids)
