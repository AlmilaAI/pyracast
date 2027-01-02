from django.urls import include, path

from pyracast import health
from pyracast.accounts.social_views import provider_callback
from pyracast.api import error_pages
from pyracast.api.csp_reports import CSPReportView
from pyracast.api.feed_tokens import (
    WorkspaceFeedTokenRotateView,
    WorkspaceFeedTokensView,
    WorkspaceFeedTokenView,
)
from pyracast.api.links import ConnectionsView, InstallerView, ShareView
from pyracast.api.portfolio import (
    FeedPortfolioCsvView,
    FeedPortfolioWorkbookView,
    WorkspacePortfolioCsvView,
    WorkspacePortfolioWorkbookView,
)
from pyracast.api.session import (
    SessionLanguageView,
    SessionSupportEditingView,
    SessionSupportEndView,
    SessionView,
)
from pyracast.api.trash import RestoreRegionView, TrashedRegionsView
from pyracast.api.unreachable_addresses import UnreachableAddressesView, UnreachableAddressView
from pyracast.api.views import (
    LocationChangeRequestsView,
    LocationChangeWithdrawView,
    RegionResubmitView,
    RegionView,
    TenantsView,
)
from pyracast.api.workspaces import (
    InvitationAcceptanceView,
    InvitationPreviewView,
    WorkspaceInvitationResendView,
    WorkspaceInvitationsView,
    WorkspaceInvitationView,
    WorkspaceMembersView,
    WorkspaceMemberView,
    WorkspaceTermsView,
)
from pyracast.incidents.acknowledgements_api import WorkspaceOutageAcknowledgementsView
from pyracast.outreach.api import MailRefusalPreviewView, MailRefusalView
from pyracast.outreach.proof_api import ProofExportAPIView, ProofRequestCreateView, ProofViewAPIView
from pyracast.plants.code_api import RegisteredPlantsView
from pyracast.plants.site_api import SiteLocationCheckView, SitePreviewView, SitesView
from pyracast.platform_admin.site import site

handler400 = error_pages.bad_request
handler403 = error_pages.permission_denied
handler404 = error_pages.page_not_found
handler500 = error_pages.server_error

urlpatterns = [
    path("health/live/", health.live),
    path("health/ready/", health.ready),
    path("admin/", site.urls),
    path("api/auth/browser/v1/", include("pyracast.accounts.auth_urls")),
    path(
        "api/accounts/google/login/callback/",
        provider_callback,
        {"provider": "google"},
        name="google_callback",
    ),
    path(
        "api/accounts/microsoft/login/callback/",
        provider_callback,
        {"provider": "microsoft"},
        name="microsoft_callback",
    ),
    path("api/csp-reports/", CSPReportView.as_view()),
    path("api/session/", SessionView.as_view()),
    path("api/session/language/", SessionLanguageView.as_view()),
    path("api/session/support/end/", SessionSupportEndView.as_view()),
    path("api/session/support/editing/", SessionSupportEditingView.as_view()),
    path("api/", include("pyracast.notifications.urls")),
    path("api/tenants/", TenantsView.as_view()),
    path("api/feeds/<int:tenant_id>/portfolio.csv", FeedPortfolioCsvView.as_view()),
    path("api/feeds/<int:tenant_id>/portfolio.xlsx", FeedPortfolioWorkbookView.as_view()),
    path("api/tenants/<int:tenant_id>/change-requests/", include("pyracast.change_requests.urls")),
    path("api/tenants/<int:tenant_id>/feed-tokens/", WorkspaceFeedTokensView.as_view()),
    path(
        "api/tenants/<int:tenant_id>/feed-tokens/<int:token_id>/",
        WorkspaceFeedTokenView.as_view(),
    ),
    path(
        "api/tenants/<int:tenant_id>/feed-tokens/<int:token_id>/rotate/",
        WorkspaceFeedTokenRotateView.as_view(),
    ),
    path(
        "api/tenants/<int:tenant_id>/outage-acknowledgements/",
        WorkspaceOutageAcknowledgementsView.as_view(),
    ),
    path("api/tenants/<int:tenant_id>/portfolio.csv", WorkspacePortfolioCsvView.as_view()),
    path("api/tenants/<int:tenant_id>/portfolio.xlsx", WorkspacePortfolioWorkbookView.as_view()),
    path("api/tenants/<int:tenant_id>/terms/", WorkspaceTermsView.as_view()),
    path("api/installer/", InstallerView.as_view()),
    path("api/tenants/<int:tenant_id>/links/installer/", ShareView.as_view()),
    path("api/tenants/<int:tenant_id>/links/", ConnectionsView.as_view()),
    path("api/tenants/<int:tenant_id>/members/", WorkspaceMembersView.as_view()),
    path("api/tenants/<int:tenant_id>/members/<int:user_id>/", WorkspaceMemberView.as_view()),
    path("api/tenants/<int:tenant_id>/unreachable-addresses/", UnreachableAddressesView.as_view()),
    path(
        "api/tenants/<int:tenant_id>/unreachable-addresses/<int:entry_id>/",
        UnreachableAddressView.as_view(),
    ),
    path("api/tenants/<int:tenant_id>/invitations/", WorkspaceInvitationsView.as_view()),
    path(
        "api/tenants/<int:tenant_id>/invitations/<int:invitation_id>/",
        WorkspaceInvitationView.as_view(),
    ),
    path(
        "api/tenants/<int:tenant_id>/invitations/<int:invitation_id>/resend/",
        WorkspaceInvitationResendView.as_view(),
    ),
    path("api/invitations/accept/", InvitationAcceptanceView.as_view()),
    path("api/invitations/preview/", InvitationPreviewView.as_view()),
    path("api/email-refusals/", MailRefusalView.as_view()),
    path("api/email-refusals/preview/", MailRefusalPreviewView.as_view()),
    path("api/proof-requests/", ProofRequestCreateView.as_view()),
    path("api/proofs/view/", ProofViewAPIView.as_view()),
    path("api/proofs/export/", ProofExportAPIView.as_view()),
    path("api/tenants/<int:tenant_id>/registered-plants/", RegisteredPlantsView.as_view()),
    path("api/tenants/<int:tenant_id>/sites/", SitesView.as_view()),
    path("api/tenants/<int:tenant_id>/sites/location-check/", SiteLocationCheckView.as_view()),
    path("api/tenants/<int:tenant_id>/sites/preview/", SitePreviewView.as_view()),
    path("api/tenants/<int:tenant_id>/trash/regions/", TrashedRegionsView.as_view()),
    path("api/tenants/<int:tenant_id>/regions/<int:region_id>/", RegionView.as_view()),
    path(
        "api/tenants/<int:tenant_id>/regions/<int:region_id>/location-change-requests/",
        LocationChangeRequestsView.as_view(),
    ),
    path(
        "api/tenants/<int:tenant_id>/regions/<int:region_id>/location-change-requests/"
        "<int:request_id>/withdraw/",
        LocationChangeWithdrawView.as_view(),
    ),
    path(
        "api/tenants/<int:tenant_id>/regions/<int:region_id>/restore/",
        RestoreRegionView.as_view(),
    ),
    path(
        "api/tenants/<int:tenant_id>/regions/<int:region_id>/resubmit/",
        RegionResubmitView.as_view(),
    ),
    path(
        "api/tenants/<int:tenant_id>/regions/<int:region_id>/plants/",
        include("pyracast.plants.urls"),
    ),
]
