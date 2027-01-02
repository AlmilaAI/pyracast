import os
from datetime import time
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.utils.csp import CSP

from pyracast.background.deadlines import (
    DATABASE_CONNECT_SECONDS,
    DATABASE_DEAD_PEER_SECONDS,
    DATABASE_IDLE_IN_TRANSACTION_SECONDS,
    DATABASE_KEEPALIVE_COUNT,
    DATABASE_KEEPALIVE_IDLE_SECONDS,
    DATABASE_KEEPALIVE_INTERVAL_SECONDS,
    DATABASE_LOCK_SECONDS,
    DATABASE_STATEMENT_SECONDS,
    MAIL_SOCKET_SECONDS,
)
from pyracast.environment import load_environment
from pyracast.local_time import CLOCK_PATTERN
from pyracast.log_lines import LINE_FORMAT
from pyracast.mail.address import operational_from_email

load_environment()

_cutoff = os.environ.get("PYRACAST_CUTOFF_LOCAL", "16:00")
if not CLOCK_PATTERN.fullmatch(_cutoff):
    raise ImproperlyConfigured("PYRACAST_CUTOFF_LOCAL must be a valid HH:MM time.")
PYRACAST_CUTOFF_LOCAL = time(int(_cutoff[:2]), int(_cutoff[3:]))
PYRACAST_EPIAS_USERNAME = os.environ.get("EPIAS_USERNAME", "")
PYRACAST_EPIAS_PASSWORD = os.environ.get("EPIAS_PASSWORD", "")
PYRACAST_OPENMETEO_API_KEY = os.environ.get("PYRACAST_OPENMETEO_API_KEY", "").strip()
PYRACAST_MARKET_RULES_DIR = os.environ.get("PYRACAST_MARKET_RULES_DIR", "")
# For which plants the stops at low prices of past days are entered: "", "measured" or "all".
PYRACAST_PRICE_STOP_PAST = os.environ.get("PYRACAST_PRICE_STOP_PAST", "")
if PYRACAST_PRICE_STOP_PAST not in {"", "measured", "all"}:
    raise ImproperlyConfigured("PYRACAST_PRICE_STOP_PAST must be empty, measured or all.")
# Which of WeatherNext's runs from before its live ones forecasts read: "", "read" for the dawn
# runs since April 2026, or "all" with the rest of that year (`weather_centres/archive.py`).
PYRACAST_WEATHERNEXT_PAST = os.environ.get("PYRACAST_WEATHERNEXT_PAST", "")
if PYRACAST_WEATHERNEXT_PAST not in {"", "read", "all"}:
    raise ImproperlyConfigured("PYRACAST_WEATHERNEXT_PAST must be empty, read or all.")
# Whether past days are calculated again once their day has another fit: "" or "renew".
PYRACAST_PLANT_LINKS = os.environ.get("PYRACAST_PLANT_LINKS") == "1"
PYRACAST_FITS_PAST = os.environ.get("PYRACAST_FITS_PAST", "")
if PYRACAST_FITS_PAST not in {"", "renew"}:
    raise ImproperlyConfigured("PYRACAST_FITS_PAST must be empty or renew.")
PYRACAST_RABBITMQ_URL = os.environ.get("PYRACAST_RABBITMQ_URL", "")

SECRET_KEY = os.environ.get("PYRACAST_SECRET_KEY", "")
SECRET_KEY_FALLBACKS = os.environ.get("PYRACAST_SECRET_KEY_FALLBACKS", "").split()
DEBUG = os.environ.get("PYRACAST_DEBUG") == "1"
# The synthetic provider answers outside development only where a deployment opts in (the smoke).
ALLOWED_HOSTS = os.environ.get("PYRACAST_HOSTS", "localhost,127.0.0.1").split(",")
CSRF_TRUSTED_ORIGINS = os.environ.get("PYRACAST_CSRF_ORIGINS", "").split()
ROOT_URLCONF = "pyracast.urls"
WSGI_APPLICATION = "pyracast.wsgi.application"
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.admin.apps.SimpleAdminConfig",
    "django.contrib.postgres",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
    "allauth.socialaccount.providers.microsoft",
    "allauth.mfa",
    "allauth.headless",
    "allauth.usersessions",
    "rest_framework",
    "drf_spectacular",
    "pyracast.accounts",
    "pyracast.regions",
    "pyracast.plants",
    "pyracast.incidents",
    "pyracast.notifications",
    "pyracast.outreach",
    "pyracast.metering",
    "pyracast.links",
    "pyracast.market_rules",
    "pyracast.hosted_weather",
    "pyracast.weather_centres",
    "pyracast.method_forecasts",
    "pyracast.change_requests",
    "pyracast.orchestration",
    "pyracast.platform_admin",
]
MIDDLEWARE = [
    "pyracast.api.request_context.RequestContextMiddleware",
    "pyracast.proxy.TrustedProxyHeaders",
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
    "pyracast.api.middleware.PrivateAPIResponses",
    # Outside the session lock, so a sign-up's session is free while its answer waits.
    "pyracast.accounts.signup.SignupMinimumAnswerTime",
    "pyracast.accounts.middleware.SessionRequestSerialization",
    "pyracast.accounts.session_cookie.SessionCookie",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "pyracast.accounts.session_tag.SessionTagCheck",
    "pyracast.accounts.middleware.SessionLifetime",
    "pyracast.accounts.processes.PendingProcessAuthority",
    "pyracast.accounts.language.RequestLanguage",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("PGDATABASE", "pyracast"),
        "USER": os.environ.get("PGUSER", "pyracast"),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "127.0.0.1"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
        "OPTIONS": {
            "connect_timeout": DATABASE_CONNECT_SECONDS,
            # A call to a gone peer fails instead of waiting for ever; ignored on a Unix socket.
            "keepalives": 1,
            "keepalives_idle": DATABASE_KEEPALIVE_IDLE_SECONDS,
            "keepalives_interval": DATABASE_KEEPALIVE_INTERVAL_SECONDS,
            "keepalives_count": DATABASE_KEEPALIVE_COUNT,
            "tcp_user_timeout": DATABASE_DEAD_PEER_SECONDS * 1000,
            "options": (
                f"-c lock_timeout={DATABASE_LOCK_SECONDS}s"
                f" -c statement_timeout={DATABASE_STATEMENT_SECONDS}s"
                f" -c idle_in_transaction_session_timeout={DATABASE_IDLE_IN_TRANSACTION_SECONDS}s"
            ),
        },
    }
}
DATABASES["auth_cache"] = {
    **DATABASES["default"],
    "ATOMIC_REQUESTS": False,
    "TEST": {"MIRROR": "default"},
}
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [
            Path(__file__).resolve().parent / "accounts" / "templates",
            Path(__file__).resolve().parent / "brand" / "templates",
        ],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.template.context_processors.csp",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ]
        },
    }
]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 15},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
]
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
]
AUTHENTICATION_BACKENDS = ["pyracast.accounts.authentication.AuthenticationBackend"]
ACCOUNT_ADAPTER = "pyracast.accounts.adapters.AccountAdapter"
ACCOUNT_DEFAULT_HTTP_PROTOCOL = "http" if DEBUG else "https"
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*"]
ACCOUNT_SIGNUP_FORM_CLASS = "pyracast.accounts.forms.AccountSignupForm"
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
ACCOUNT_EMAIL_VERIFICATION_SUPPORTS_RESEND = 3
ACCOUNT_EMAIL_VERIFICATION_BY_CODE_ENABLED = True
ACCOUNT_EMAIL_VERIFICATION_BY_CODE_TIMEOUT = 600
ACCOUNT_EMAIL_VERIFICATION_BY_CODE_MAX_ATTEMPTS = 3
ACCOUNT_PASSWORD_RESET_BY_CODE_ENABLED = True
ACCOUNT_PASSWORD_RESET_BY_CODE_TIMEOUT = 600
ACCOUNT_PASSWORD_RESET_BY_CODE_MAX_ATTEMPTS = 3
ACCOUNT_LOGIN_BY_CODE_TIMEOUT = 180
ACCOUNT_EMAIL_SUBJECT_PREFIX = ""
ACCOUNT_UNIQUE_EMAIL = True
ACCOUNT_CHANGE_EMAIL = True
ACCOUNT_PREVENT_ENUMERATION = True
ACCOUNT_EMAIL_NOTIFICATIONS = True
ACCOUNT_REAUTHENTICATION_REQUIRED = True
ACCOUNT_REAUTHENTICATION_TIMEOUT = 300
PYRACAST_CONSOLE_PROOF_SECONDS = 2 * 60 * 60
ACCOUNT_REAUTHENTICATION_METHODS = {"password", "code", "mfa"}
SOCIALACCOUNT_ADAPTER = "pyracast.accounts.social.SocialAccountAdapter"
SOCIALACCOUNT_AUTO_SIGNUP = False
SOCIALACCOUNT_EMAIL_AUTHENTICATION = False
SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT = False
SOCIALACCOUNT_REAUTHENTICATION_REQUIRED = True
SOCIALACCOUNT_STORE_TOKENS = False
SOCIALACCOUNT_PROVIDERS: dict[str, dict[str, object]] = {}
for _provider in ("google", "microsoft"):
    _client_id = os.environ.get(f"PYRACAST_{_provider.upper()}_CLIENT_ID", "").strip()
    _client_secret = os.environ.get(f"PYRACAST_{_provider.upper()}_CLIENT_SECRET", "").strip()
    if bool(_client_id) != bool(_client_secret):
        raise ImproperlyConfigured(f"Both {_provider} client ID and secret are required.")
    if _client_id:
        SOCIALACCOUNT_PROVIDERS[_provider] = {
            "APP": {"client_id": _client_id, "secret": _client_secret},
            "SCOPE": ["openid", "email"] if _provider == "google" else ["User.Read"],
            "OAUTH_PKCE_ENABLED": True,
            "VERIFIED_EMAIL": False,
        }
ACCOUNT_SESSION_REMEMBER = False
ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE = True
ACCOUNT_LOGIN_ON_PASSWORD_RESET = False
ACCOUNT_LOGIN_TIMEOUT = 900
# A password sign-up not refused by a rate limit answers no sooner than this after it arrives.
PYRACAST_SIGNUP_MINIMUM_ANSWER_SECONDS = 1.0
HEADLESS_ONLY = True
HEADLESS_CLIENTS = ("browser",)
PYRACAST_PUBLIC_ORIGIN = os.environ.get("PYRACAST_PUBLIC_ORIGIN", "http://127.0.0.1:3000").rstrip(
    "/"
)
HEADLESS_FRONTEND_URLS = {
    "account_login": f"{PYRACAST_PUBLIC_ORIGIN}/app/",
    "account_reset_password": f"{PYRACAST_PUBLIC_ORIGIN}/app/",
    "account_signup": f"{PYRACAST_PUBLIC_ORIGIN}/app/?signup=1",
}
HEADLESS_ADAPTER = "pyracast.accounts.social.HeadlessAdapter"
MFA_SUPPORTED_TYPES = ["totp", "webauthn", "recovery_codes"]
MFA_PASSKEY_LOGIN_ENABLED = True
MFA_WEBAUTHN_USER_VERIFICATION = "required"
MFA_ADAPTER = "pyracast.accounts.mfa.MFAAdapter"
MFA_REAUTHENTICATION_REQUIRED = True
MFA_RECOVERY_CODES_SHOW_ONCE = True
MFA_TOTP_ISSUER = "Pyracast"
PASSWORD_CHANGE_MAX_ATTEMPTS = 5
PASSWORD_CHANGE_WINDOW_MINUTES = 10
# allauth clears every rate of `login_failed` after a second-factor success or a password reset,
# so that action stays per address and the per-IP failure count is a project action of its own.
ACCOUNT_RATE_LIMITS = {
    "login": "20/m/ip",
    "login_failed": "5/10m/key,100/d/key",
    "login_failed_ip": "10/10m/ip",
    "signup": "5/h/ip",
    "reset_password": "5/h/ip,3/h/key",
    "reset_password_from_key": "10/h/ip",
    "confirm_email": "1/1m/key,6/h/key,30/d/ip",
    "change_password": f"{PASSWORD_CHANGE_MAX_ATTEMPTS}/{PASSWORD_CHANGE_WINDOW_MINUTES}m/user",
    "request_email_change": "3/10m/user,10/d/user,20/h/ip",
    "manage_sessions": "30/m/user",
}
CACHES = {
    "default": {
        "BACKEND": "pyracast.accounts.cache.AuthenticationCache",
        "LOCATION": "pyracast_authentication_cache",
        "KEY_PREFIX": "pyracast-auth",
    },
    # Throttle counters live in each API process and are lost on restart.
    "throttle": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
}
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["pyracast.api.authentication.SessionAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["pyracast.api.permissions.RoutePolicy"],
    "DEFAULT_THROTTLE_CLASSES": ["pyracast.api.throttling.RouteThrottle"],
    # Per scope and signed-in user, or client address when signed out; generous until the logged
    # refusals show the real need.
    "DEFAULT_THROTTLE_RATES": {
        "forecast": "60/min",
        "days": "120/hour",
        "plant_export": "20/hour",
        "production_import": "120/hour",
        "refused_rows": "20/hour",
        "submission": "30/hour",
        "plant_search": "60/min",
        "installer": "90/min",
        "invitation": "60/hour",
        "feed_read": "60/min",
        "proof_request": "60/hour",
        "proof_view": "120/min",
    },
    "DEFAULT_SCHEMA_CLASS": "pyracast.api.schema.AutoSchema",
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 50,
    "DEFAULT_PARSER_CLASSES": ["pyracast.api.parsers.JSONParser"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "EXCEPTION_HANDLER": "pyracast.api.errors.exception_handler",
}
SPECTACULAR_SETTINGS = {
    "TITLE": "Pyracast API",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "POSTPROCESSING_HOOKS": [
        "drf_spectacular.hooks.postprocess_schema_enums",
        "pyracast.api.schema.error_components",
        "pyracast.api.schema.stored_vocabularies",
    ],
    "ENUM_NAME_OVERRIDES": {
        "ProductionBasisEnum": ("settled", "provisional", "none"),
        "ProvisionalProductionEnum": ("none", "some", "all"),
        "ErrorCode": "pyracast.errors.ErrorCode",
        "LanguageEnum": "pyracast.accounts.models.Language",
        "RequesterRoleEnum": "pyracast.outreach.models.RequesterRole",
        "WorkspaceRoleEnum": "pyracast.accounts.models.WorkspaceRole",
        "InvitationDeliveryStatusEnum": "pyracast.accounts.models.InvitationDeliveryStatus",
        "InvitationStateEnum": "pyracast.accounts.models.InvitationState",
        "RegionStatusEnum": "pyracast.regions.models.RegionStatus",
        "LocationChangeStatusEnum": "pyracast.regions.models.LocationChangeStatus",
        "AuditActionEnum": "pyracast.regions.models.AuditAction",
        "ChangeRequestKindEnum": "pyracast.change_requests.models.ChangeRequestKind",
        "ChangeRequestStatusEnum": "pyracast.change_requests.models.ChangeRequestStatus",
        "ProductionChangeActionEnum": "pyracast.change_requests.models.ProductionChangeAction",
        "IncidentChangeActionEnum": "pyracast.change_requests.models.IncidentChangeAction",
        "BaselineSourceKindEnum": "pyracast.change_requests.models.BaselineSourceKind",
        "DispatcherPhaseEnum": "pyracast.orchestration.models.DispatcherPhase",
        "MeasurementBasisEnum": "pyracast.plants.models.MeasurementBasis",
        "PanelWashingEnum": "pyracast.plants.models.PanelWashing",
        "SnowClearingEnum": "pyracast.plants.models.SnowClearing",
        "MountingTypeEnum": "pyracast.plants.models.MountingType",
        "ArrayPlacementEnum": "pyracast.plants.models.ArrayPlacement",
        "MountKindEnum": "pyracast.plants.models.MountKind",
        "ThermalClassEnum": "pyracast.plants.models.ThermalClass",
        "StorageCouplingEnum": "pyracast.plants.models.StorageCoupling",
        "LicenceKindEnum": "pyracast.plants.models.LicenceKind",
        "SellerKindEnum": "pyracast.plants.models.SellerKind",
        "SchemeKindEnum": "pyracast.plants.models.SchemeKind",
        "SupportPriceUnitEnum": "pyracast.plants.models.SupportPriceUnit",
        "GridLevelEnum": "pyracast.plants.models.GridLevel",
        "ValueSourceEnum": "pyracast.plants.models.ValueSource",
        "RegimeWarningEnum": "pyracast.plants.regime.RegimeWarning",
        "MountCardEnum": "pyracast.plants.registration_rules.MountCard",
        "PanelDirectionEnum": "pyracast.plants.registration_rules.PanelDirection",
        "RegistrationLicenceChoiceEnum": (
            "pyracast.plants.registration_rules.RegistrationLicenceChoice"
        ),
        "ZeroExportDeviceEnum": "pyracast.plants.registration_rules.ZeroExportDevice",
        "SiteEquipmentChoiceEnum": "pyracast.plants.registration_rules.SiteEquipmentChoice",
        "RegistrationNotKnownEnum": "pyracast.plants.registration_rules.RegistrationNotKnown",
        "RegistrationWarningEnum": "pyracast.plants.registration_rules.RegistrationWarning",
        "DatedRowOperationEnum": ["add", "correct", "delete"],
        "DatedRowStateEnum": ["current", "planned", "past"],
        "DisplayRegimeEnum": ["licensed", "unlicensed", "not_recorded"],
        "UnitEnum": ["MWh", "kWh"],
        "PowerUnitEnum": ["MW", "kW"],
        "DcPowerUnitEnum": ["MWp", "kWp"],
        "AcPowerUnitEnum": ["MW AC", "kW AC"],
        "UnitScaleEnum": [(1, "1"), (1000, "1000")],
        "ForecastIntervalMinutesEnum": [(15, "15"), (60, "60")],
        "ComparisonSideEnum": ["forecast", "plan"],
        "PlanComparisonStateEnum": ["none", "paired", "missing"],
        "MarketChoiceEnum": ["sale", "plan", "intraday"],
        "ForecastNameEnum": ["sale", "plan", "intraday", "model", "forecast"],
        "ComparedBesideEnum": ["plan", "plan_forecast"],
        "ObservationQualityEnum": "pyracast.plants.models.ObservationQuality",
        "FiledPlanActionEnum": "pyracast.plants.models.FiledPlanAction",
        "FiledPlanKindEnum": "pyracast.plants.models.FiledPlanKind",
        "ProductionPlanSourceEnum": "pyracast.plants.models.ProductionPlanSource",
        "PlantEventActionEnum": "pyracast.plants.models.PlantEventAction",
        "PlantEditBlockEnum": "pyracast.plants.operations.PlantEditBlock",
        "SiteAttentionEnum": "pyracast.plants.sites.SiteAttention",
        "IncidentKindEnum": "pyracast.incidents.models.IncidentKind",
        "OutageEffectEnum": "pyracast.incidents.models.OutageEffect",
        "CountedOutageEffectEnum": "pyracast.plants.serializers.COUNTED_OUTAGE_EFFECTS",
        "OutageCandidateKindEnum": "pyracast.incidents.models.OutageCandidateKind",
        "OutageCandidateStatusEnum": "pyracast.incidents.models.OutageCandidateStatus",
        "OpenLossQuestionKindEnum": "pyracast.incidents.open_losses.OpenLossQuestionKind",
        "OutagePriorityEnum": "pyracast.incidents.models.OutagePriority",
        "OutageReviewStatusEnum": "pyracast.incidents.models.OutageReviewStatus",
        "AcknowledgementStatusEnum": "pyracast.incidents.acknowledgements.AcknowledgementStatus",
        "UnreachableStateEnum": "pyracast.notifications.models.UnreachableState",
        "ReturnKindEnum": "pyracast.notifications.models.ReturnKind",
        "IncidentStatusEnum": "pyracast.incidents.models.IncidentStatus",
        "NotificationDeliveryStatusEnum": (
            "pyracast.notifications.models.NotificationDeliveryStatus"
        ),
        "NotificationDeliveryErrorEnum": "pyracast.notifications.models.NotificationDeliveryError",
        "PreparedMessageFormatEnum": "pyracast.notifications.models.PreparedMessageFormat",
        "PreparedMessageKindEnum": "pyracast.notifications.models.PreparedMessageKind",
        "PlantLinkStateEnum": "pyracast.links.overview.STATES",
        "ReminderStateEnum": "pyracast.notifications.models.ReminderState",
        "RecipientRoleEnum": "pyracast.notifications.models.RecipientRole",
        "ForecastUpdatesEnum": "pyracast.notifications.models.ForecastUpdates",
        "ReminderMemberKindEnum": ["administrator", "member"],
        "FreshnessEnum": "pyracast.api.serializers.Freshness",
        "StaleReasonEnum": "pyracast.api.serializers.StaleReason",
        "PerformanceDayReasonEnum": "pyracast.plants.day_reason.DayReason",
        "DaylightStatusEnum": ["normal", "polar_day", "polar_night"],
        "OutageScenarioStatusEnum": "pyracast.plants.forecasting.SCENARIO_STATUSES",
        "AffectedDayStatusEnum": "pyracast.plants.serializers.AFFECTED_DAY_STATUSES",
        "UnavailableReasonEnum": [
            "configuration_unavailable",
            "forecast_unavailable",
        ],
        "DayUnavailableReasonEnum": "pyracast.plants.serializers.DayUnavailableReason",
        "ForecastWaitCodeEnum": "pyracast.method_forecasts.readiness.ForecastWaitCode",
        "ForecastReasonActorEnum": "pyracast.method_forecasts.readiness.ForecastReasonActor",
        "ProductionDataRemedyEnum": "pyracast.method_forecasts.readiness.ProductionDataRemedy",
        "MissingPowerFieldEnum": "pyracast.method_forecasts.readiness.MissingPowerField",
        "ProgressBasisEnum": "pyracast.method_forecasts.readiness.ProgressBasis",
        "SelectionModeEnum": "pyracast.plants.forecast_selection.SELECTION_MODES",
        "SelectionRuleEnum": "pyracast.plants.forecast_selection.SELECTION_RULES",
    },
}
LANGUAGE_CODE = "en"
LANGUAGES = (("en", "English"), ("tr", "Türkçe"))
USE_I18N = True
TIME_ZONE = "UTC"
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
STATIC_URL = "static/"
STATIC_ROOT = os.environ.get("PYRACAST_STATIC_ROOT", "staticfiles")
SESSION_ENGINE = "pyracast.accounts.session_cookie"
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_NAME = "sessionid" if DEBUG else "__Host-pyracast-sessionid"
CSRF_COOKIE_NAME = "csrftoken" if DEBUG else "__Host-pyracast-csrftoken"
PYRACAST_SESSION_IDLE_SECONDS = 30 * 24 * 60 * 60
PYRACAST_SESSION_ABSOLUTE_SECONDS = 90 * 24 * 60 * 60
SESSION_COOKIE_AGE = PYRACAST_SESSION_ABSOLUTE_SECONDS
# Only a session without a sign-in ends with the browser; start_session sets a signed-in one's end.
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
CSRF_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_HTTPONLY = True
CSRF_FAILURE_VIEW = "pyracast.api.error_pages.csrf_failure"
SECURE_REFERRER_POLICY = "same-origin"
SECURE_CSP = {
    "default-src": [CSP.SELF],
    "script-src": [CSP.SELF, CSP.NONCE],
    "style-src": [CSP.SELF, CSP.NONCE],
    "object-src": [CSP.NONE],
    "base-uri": [CSP.NONE],
    "frame-ancestors": [CSP.NONE],
    "form-action": [CSP.SELF],
    "report-uri": ["/api/csp-reports/"],
}
SECURE_SSL_REDIRECT = not DEBUG
SECURE_REDIRECT_EXEMPT = [r"^health/(live|ready)/$"]
PYRACAST_TRUST_PROXY = os.environ.get("PYRACAST_TRUST_PROXY") == "1"
PYRACAST_TRUSTED_PROXY_CIDRS = (
    os.environ.get("PYRACAST_TRUSTED_PROXY_CIDRS", "").replace(",", " ").split()
)
PYRACAST_TRUSTED_UPSTREAM_PROXY_CIDRS = (
    os.environ.get("PYRACAST_TRUSTED_UPSTREAM_PROXY_CIDRS", "").replace(",", " ").split()
)
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https") if PYRACAST_TRUST_PROXY else None
ALLAUTH_TRUSTED_CLIENT_IP_HEADER = "X-Pyracast-Client-IP" if PYRACAST_TRUST_PROXY else None
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
LOGIN_URL = "/app/"
LOGIN_REDIRECT_URL = "/app/"
_email_backend = os.environ.get("PYRACAST_EMAIL_BACKEND", "smtp")
if _email_backend not in {"smtp", "console", "gmail"}:
    raise ImproperlyConfigured("PYRACAST_EMAIL_BACKEND must be smtp, console or gmail.")
if _email_backend == "console" and not DEBUG:
    raise ImproperlyConfigured("PYRACAST_EMAIL_BACKEND=console requires PYRACAST_DEBUG=1.")
PYRACAST_SMTP_DKIM_LIST_HEADERS = (
    _email_backend == "smtp" and os.environ.get("PYRACAST_SMTP_DKIM_LIST_HEADERS") == "1"
)
DEFAULT_FROM_EMAIL = operational_from_email(
    os.environ.get("PYRACAST_FROM_EMAIL", "Pyracast <noreply@localhost>")
)
if _email_backend == "smtp":
    _email_ssl = os.environ.get("PYRACAST_EMAIL_SSL", "0") == "1"
    try:
        _email_port = int(os.environ.get("PYRACAST_EMAIL_PORT", "465" if _email_ssl else "587"))
    except ValueError:
        raise ImproperlyConfigured("PYRACAST_EMAIL_PORT must be an integer.") from None
    _mailer: dict[str, object] = {
        "BACKEND": "pyracast.mail.smtp.EmailBackend",
        "OPTIONS": {
            "host": os.environ.get("PYRACAST_EMAIL_HOST", ""),
            "port": _email_port,
            "username": os.environ.get("PYRACAST_EMAIL_USER", ""),
            "password": os.environ.get("PYRACAST_EMAIL_PASSWORD", ""),
            "use_tls": os.environ.get("PYRACAST_EMAIL_TLS", "0" if _email_ssl else "1") == "1",
            "use_ssl": _email_ssl,
            "timeout": MAIL_SOCKET_SECONDS,
        },
    }
elif _email_backend == "gmail":
    _mailer = {
        "BACKEND": "pyracast.mail.gmail.EmailBackend",
        "OPTIONS": {
            "client_id": os.environ.get("PYRACAST_GMAIL_CLIENT_ID", ""),
            "client_secret": os.environ.get("PYRACAST_GMAIL_CLIENT_SECRET", ""),
            "refresh_token": os.environ.get("PYRACAST_GMAIL_REFRESH_TOKEN", ""),
            "timeout": MAIL_SOCKET_SECONDS,
        },
    }
else:
    _mailer = {"BACKEND": "django.core.mail.backends.console.EmailBackend"}
MAILERS = {"default": _mailer}
# Mail the platform operator writes to firms leaves through a mailbox of its own; without all of
# its values there is no such mailer, and the mail stays a draft.
PYRACAST_OUTREACH_FROM_EMAIL = os.environ.get("PYRACAST_OUTREACH_FROM_EMAIL", "")
_outreach_credential = {
    "client_id": os.environ.get("PYRACAST_OUTREACH_CLIENT_ID", ""),
    "client_secret": os.environ.get("PYRACAST_OUTREACH_CLIENT_SECRET", ""),
    "refresh_token": os.environ.get("PYRACAST_OUTREACH_REFRESH_TOKEN", ""),
}
if PYRACAST_OUTREACH_FROM_EMAIL and all(_outreach_credential.values()):
    MAILERS["outreach"] = {
        "BACKEND": "pyracast.mail.gmail.EmailBackend",
        "OPTIONS": {
            **_outreach_credential,
            "sender": PYRACAST_OUTREACH_FROM_EMAIL,
            "timeout": MAIL_SOCKET_SECONDS,
        },
    }
# A command run through `docker compose exec` writes to its own stream, which the log driver
# never sees; deployments point this at PID 1's stdout so every security line is shipped.
_security_log_path = os.environ.get("PYRACAST_SECURITY_LOG_PATH")
_log_console = DEBUG and os.environ.get("PYRACAST_LOG_FORMAT") == "console"
LOGGING_CONFIG = "pyracast.log_lines.configure"
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {"class": "pyracast.log_lines.LineFormatter", "format": LINE_FORMAT},
        "structured": {
            "class": "pyracast.log_lines.StructuredLineFormatter",
            "console": _log_console,
        },
    },
    "handlers": {
        # stdout belongs to what a command prints, such as the health check's JSON document.
        "console": {
            "class": "pyracast.log_lines.LineHandler",
            "formatter": "structured",
            "stream": "ext://sys.stderr",
        },
        "discard": {"class": "logging.NullHandler"},
        "security": (
            {
                "class": "pyracast.log_lines.LineFileHandler",
                "formatter": "standard",
                "filename": _security_log_path,
                "delay": True,
                "raise_errors": True,
            }
            if _security_log_path
            else {
                "class": "pyracast.log_lines.LineHandler",
                "formatter": "standard",
                "stream": "ext://sys.stdout",
                "raise_errors": True,
            }
        ),
    },
    # Records of loggers configured nowhere else, which Python would print without a format.
    "root": {"handlers": ["console"], "level": "WARNING"},
    "loggers": {
        "pyracast": {
            "handlers": ["console"],
            "level": os.environ.get("PYRACAST_LOG_LEVEL", "INFO"),
            "propagate": False,
        },
        "pyracast.security": {"handlers": ["security"], "level": "INFO", "propagate": False},
        "django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False},
        "django.security": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "django.security.DisallowedHost": {"handlers": ["discard"], "propagate": False},
    },
}
