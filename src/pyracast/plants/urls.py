from django.urls import path

from pyracast.change_requests.api import IncidentRequestsView, ProductionRequestsView
from pyracast.incidents.acknowledgements_api import (
    OutageAcknowledgementHistoryView,
    OutageAcknowledgeView,
)
from pyracast.incidents.api import (
    CancelView,
    IncidentsView,
    IncidentView,
    PriceStopsView,
    ResolveView,
    StillOpenView,
)
from pyracast.incidents.candidate_api import (
    OutageCandidateConfirmView,
    OutageCandidateLinkView,
    OutageCandidateRejectView,
    OutageCandidatesView,
    OutageCandidateTakeBackView,
)
from pyracast.plants.api import (
    CapacityView,
    ErrorCostExportView,
    ErrorCostView,
    PanelCareView,
    PerformanceExportView,
    PerformanceView,
    PlantDaysView,
    PlantExportView,
    PlantForecastExportView,
    PlantForecastIntervalView,
    PlantForecastReturnHoursView,
    PlantForecastView,
    PlantsView,
    PlantView,
    ProductionChangesPreviewView,
    ProductionChangesView,
    ProductionView,
    RegimeView,
)
from pyracast.plants.code_api import PlantCodeView
from pyracast.plants.epias_api import EpiasConnectionView
from pyracast.plants.filed_plan_api import FiledPlanRetractView, FiledPlanView
from pyracast.plants.inverter_api import InvertersView
from pyracast.plants.production_import_api import (
    ImportAnswersView,
    ImportCancelView,
    ImportConfirmView,
    ProductionImportDetailView,
    ProductionImportsView,
    RefusedRowsView,
)
from pyracast.plants.production_plan_api import ProductionPlanImportView

urlpatterns = [
    path("", PlantsView.as_view()),
    path("<int:plant_id>/", PlantView.as_view()),
    path("<int:plant_id>/panel-care/", PanelCareView.as_view()),
    path("<int:plant_id>/forecast-interval/", PlantForecastIntervalView.as_view()),
    path("<int:plant_id>/capacity/", CapacityView.as_view()),
    path("<int:plant_id>/regime/", RegimeView.as_view()),
    path("<int:plant_id>/code/", PlantCodeView.as_view()),
    path("<int:plant_id>/change-requests/production/", ProductionRequestsView.as_view()),
    path("<int:plant_id>/change-requests/incidents/", IncidentRequestsView.as_view()),
    path("<int:plant_id>/outage-candidates/", OutageCandidatesView.as_view()),
    path(
        "<int:plant_id>/outage-candidates/<int:candidate_id>/confirm/",
        OutageCandidateConfirmView.as_view(),
    ),
    path(
        "<int:plant_id>/outage-candidates/<int:candidate_id>/link/",
        OutageCandidateLinkView.as_view(),
    ),
    path(
        "<int:plant_id>/outage-candidates/<int:candidate_id>/reject/",
        OutageCandidateRejectView.as_view(),
    ),
    path(
        "<int:plant_id>/outage-candidates/<int:candidate_id>/take-back/",
        OutageCandidateTakeBackView.as_view(),
    ),
    path("<int:plant_id>/outages/", IncidentsView.as_view()),
    path("<int:plant_id>/outages/price-stops/", PriceStopsView.as_view()),
    path("<int:plant_id>/outages/<int:incident_id>/", IncidentView.as_view()),
    path("<int:plant_id>/outages/<int:incident_id>/resolve/", ResolveView.as_view()),
    path("<int:plant_id>/outages/<int:incident_id>/cancel/", CancelView.as_view()),
    path("<int:plant_id>/outages/<int:incident_id>/still-open/", StillOpenView.as_view()),
    path("<int:plant_id>/outages/<int:incident_id>/acknowledge/", OutageAcknowledgeView.as_view()),
    path(
        "<int:plant_id>/outages/<int:incident_id>/acknowledgements/",
        OutageAcknowledgementHistoryView.as_view(),
    ),
    path("<int:plant_id>/inverters/", InvertersView.as_view()),
    path("<int:plant_id>/production/", ProductionView.as_view()),
    path("<int:plant_id>/production/changes/", ProductionChangesView.as_view()),
    path("<int:plant_id>/production/changes/preview/", ProductionChangesPreviewView.as_view()),
    path("<int:plant_id>/production/imports/", ProductionImportsView.as_view()),
    path("<int:plant_id>/production/imports/<int:job_id>/", ProductionImportDetailView.as_view()),
    path("<int:plant_id>/production/imports/<int:job_id>/answers/", ImportAnswersView.as_view()),
    path("<int:plant_id>/production/imports/<int:job_id>/confirm/", ImportConfirmView.as_view()),
    path("<int:plant_id>/production/imports/<int:job_id>/cancel/", ImportCancelView.as_view()),
    path("<int:plant_id>/production/imports/<int:job_id>/refused.xlsx", RefusedRowsView.as_view()),
    path("<int:plant_id>/production-source/", EpiasConnectionView.as_view()),
    path("<int:plant_id>/filed-plan/", FiledPlanView.as_view()),
    path("<int:plant_id>/filed-plan/retract/", FiledPlanRetractView.as_view()),
    path("<int:plant_id>/production-plan/", ProductionPlanImportView.as_view()),
    path("<int:plant_id>/performance/", PerformanceView.as_view()),
    path("<int:plant_id>/performance/export/", PerformanceExportView.as_view()),
    path("<int:plant_id>/error-cost/", ErrorCostView.as_view()),
    path("<int:plant_id>/error-cost/export/", ErrorCostExportView.as_view()),
    path("<int:plant_id>/export/", PlantExportView.as_view()),
    path("<int:plant_id>/forecast/", PlantForecastView.as_view()),
    path("<int:plant_id>/forecast/export/", PlantForecastExportView.as_view()),
    path("<int:plant_id>/forecast/return-hours/", PlantForecastReturnHoursView.as_view()),
    path("<int:plant_id>/days/", PlantDaysView.as_view()),
]
