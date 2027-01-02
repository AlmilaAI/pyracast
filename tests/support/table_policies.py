from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pyracast.accounts.cache import AuthenticationCache
from pyracast.accounts.retention import (
    end_expired_sessions,
    purge_closed_invitations,
    purge_ended_support_visits,
    reclaim_abandoned_signups,
)
from pyracast.links.discovery import expire_disabled_stations
from pyracast.links.installers import expire_installer_links
from pyracast.links.storage import purge_replies
from pyracast.metering.directory_reconcile import _discard_obsolete_conflicts
from pyracast.metering.market_admission import flush_reservation_cleanups
from pyracast.method_forecasts.morning_schedule import prune_old_morning_opportunities
from pyracast.method_forecasts.past_schedule import fleet_look
from pyracast.method_forecasts.stop_light import purge_old_light
from pyracast.notifications.outbox import purge_finished_mail
from pyracast.notifications.retention import (
    close_unlisted_addresses,
    purge_closed_unreachable,
    trim_rendered_mail,
)
from pyracast.orchestration.standing_faults import record as record_standing_fault
from pyracast.outreach.comparisons import drop_unused_comparisons
from pyracast.outreach.proof_lifecycle import (
    expire_elapsed_proof_links,
    trim_expired_proof_payloads,
)
from pyracast.outreach.queue import forget_notes_of_deleted_workspaces
from pyracast.plants.production_import_jobs import expire_abandoned_production_imports
from pyracast.retention import _erase_proof_requests
from pyracast.weather_centres.collection import _run_weathernext

type SweepFunction = Callable[..., Any]
type PolicyKind = Literal["plant", "workspace", "evidence", "reference", "framework"]


@dataclass(frozen=True)
class Swept:
    days: int
    sweeps: tuple[SweepFunction, ...]
    tables: tuple[str, ...]
    note: str = ""


@dataclass(frozen=True)
class PolicyGroup:
    policy: PolicyKind
    tables: tuple[str, ...]


_GROUPS: dict[PolicyKind, str] = {
    "plant": """
        change_requests_changerequest change_requests_incidentchange
        change_requests_productionchangeitem incidents_incidentacknowledgement
        incidents_incidentrevision incidents_openlossanswer incidents_outagecandidate
        incidents_outagecandidateevidence incidents_partiallosscontradiction
        incidents_plantincident incidents_pricestopsetting incidents_stopdecision links_device
        links_deviceday links_linkedhour links_sourcegrant links_sourceinvite
        metering_eicverification metering_epiascollectionjob metering_epiasconnection
        metering_epiasconnectionrevision metering_epiasmeterevidence metering_epiassnapshot
        metering_metersubscription metering_officialinput metering_officialschedulebasis
        metering_officialschedulehour metering_officialschedulejob metering_officialschedulemapping
        metering_officialschedulesnapshot metering_officialscheduleunit
        metering_officialsubscription metering_plantcodeproposal metering_schedulediscoveryjob
        metering_scheduleknowledge metering_schedulereceipt metering_schedulestate
        method_forecasts_methodcheck method_forecasts_methodslotjob
        method_forecasts_retrospectiverequest method_forecasts_retrospectiveunit
        method_forecasts_settledtermsmonth notifications_remindermemberrole
        notifications_reminderrecipient notifications_reminderrecipienttie
        notifications_reminderschedule outreach_lastmailday plants_filedplanconfirmation
        plants_filedplanconfirmationhour plants_forecastupdatestate plants_methodissue
        plants_methodissuerefusal plants_methodissueversion plants_plant plants_plantcapacity
        plants_plantcapacityarray plants_plantcapacityrow plants_plantcapacitystation
        plants_plantconfiguration plants_plantevent plants_plantfactsvalidity
        plants_plantmethodfacts plants_plantproductionplan plants_plantproductionplanhour
        plants_plantregime plants_plantregimeevidence plants_plantregimerow
        plants_plantsensorreading plants_plantsubmission plants_productionimport
        plants_productionobservation plants_withdrawalissueimpact regions_auditevent regions_region
        regions_regionlocationchangerequest""",
    "workspace": """
        account_emailaddress account_emailconfirmation accounts_membership
        accounts_portfoliofeedtoken accounts_servicecursor accounts_tenant accounts_useractivity
        accounts_userlanguagepreference accounts_workspaceadminchange
        accounts_workspacememberremoval accounts_workspacetrialroles auth_user_groups
        auth_user_user_permissions mfa_authenticator outreach_contact outreach_workspacecallrecord
        socialaccount_socialaccount""",
    "evidence": """
        accounts_termsacceptance django_admin_log orchestration_restorehold plants_pastdaysstart
        outreach_invoice outreach_mailrefusal outreach_offer outreach_outreachfile
        outreach_outreachrecipient hosted_weather_hostedrun hosted_weather_hostedrunavailability
        hosted_weather_hostedrunevidence hosted_weather_hostedrunrecheck
        hosted_weather_hostedrunwithdrawal hosted_weather_weatheracquisitionconflict
        hosted_weather_weatherextensionday hosted_weather_weathergridchange
        hosted_weather_weathergriddisposition hosted_weather_weatherincident
        hosted_weather_weatherperiod hosted_weather_weatherpointrepairallowance
        hosted_weather_weatherpointspend hosted_weather_weatherpurchaseattempt
        hosted_weather_weatherreceipt hosted_weather_weatherterms hosted_weather_weatherusage
        metering_directorycontent metering_directoryedition
        metering_directoryentry metering_directorynamenotice metering_directoryrefresh
        metering_metercollection metering_meteredition metering_meterincident metering_meterperiod
        metering_meterpublication metering_meterreceipt metering_meterrequest
        metering_meterrequirement metering_metersend metering_metertransmission
        metering_meterwithdrawal metering_officialattempt metering_officialedition
        metering_officialincident metering_officialreceipt metering_officialrequest
        metering_officialresource weather_centres_centrerun weather_centres_centrerunstate
        weather_centres_countryrun weather_centres_weathernextbox""",
    "reference": """
        hosted_weather_weatherarchivefloor hosted_weather_weatherdiscoverycursor
        hosted_weather_weatherextensionspan hosted_weather_weatherfeed
        hosted_weather_weatherhistorysettings hosted_weather_weatherservice market_rules_dollarrate
        market_rules_marketdecision market_rules_marketrulevalue metering_directoryhead
        metering_marketaccount metering_marketprice metering_marketpricefeed
        metering_systemdirection notifications_notificationsettings orchestration_dispatcherstatus
        orchestration_statementtotals outreach_offercounter outreach_senderdetails""",
    "framework": """
        auth_group auth_group_permissions auth_permission django_content_type django_migrations
        socialaccount_socialapp socialaccount_socialtoken""",
}
_SUPPORT = (
    "accounts_supportchange",
    "accounts_supportediting",
    "accounts_supportread",
    "accounts_supportvisit",
)
_DELIVERY = ("notifications_deliveryrecipient", "notifications_notificationdelivery")
_UNREACHABLE = (close_unlisted_addresses, purge_closed_unreachable)
_PROOF = (expire_elapsed_proof_links, trim_expired_proof_payloads, _erase_proof_requests)

# Retention and lifecycle register for every table in public; tests/test_schema_catalog.py checks
# that every table is listed once and that every linked sweep function names its tables.
TABLE_POLICIES: tuple[Swept | PolicyGroup, ...] = (
    Swept(
        0,
        (expire_disabled_stations,),
        ("links_sourceaccount",),
        "When links are off, expiry clears the station list and keeps the account.",
    ),
    Swept(0, (expire_installer_links,), ("links_installerlink",)),
    Swept(35, (purge_replies,), ("links_sourcereply",)),
    Swept(0, (expire_abandoned_production_imports,), ("plants_productionimportjob",), "bytes"),
    Swept(0, (end_expired_sessions,), ("django_session", "usersessions_usersession")),
    Swept(7, (reclaim_abandoned_signups,), ("auth_user",), "active anonymized on erasure"),
    Swept(0, (forget_notes_of_deleted_workspaces,), ("outreach_outreachmail",), "note cleared"),
    Swept(0, (drop_unused_comparisons,), ("outreach_comparison",), "sent kept as evidence"),
    Swept(90, _PROOF, ("outreach_proofrequest",), "30 d payloads, 90/180 d personal data"),
    Swept(7, (purge_finished_mail,), ("notifications_outboundmail",), "except last_told"),
    Swept(90, (purge_closed_invitations,), ("accounts_workspaceinvitation",)),
    Swept(90, (trim_rendered_mail,), _DELIVERY, "delivery row purged with plant"),
    Swept(90, (trim_rendered_mail,), ("notifications_mailreturn",), "with its email"),
    Swept(90, _UNREACHABLE, ("notifications_unreachableaddress",), "once closed; open ones stay"),
    Swept(150, (purge_old_light,), ("hosted_weather_satellitelightday",)),
    Swept(730, (purge_ended_support_visits,), _SUPPORT),
    Swept(7, (prune_old_morning_opportunities,), ("hosted_weather_morningopportunity",)),
    Swept(1, (fleet_look,), ("method_forecasts_keptpast",)),
    Swept(0, (_run_weathernext,), ("weather_centres_weathernextrenewal",)),
    Swept(0, (flush_reservation_cleanups,), ("metering_marketdispatchcleanup",)),
    Swept(0, (_discard_obsolete_conflicts,), ("metering_directoryconflict",)),
    Swept(0, (AuthenticationCache._write,), ("pyracast_authentication_cache",)),
    Swept(30, (record_standing_fault,), ("orchestration_healthfault",)),
    *(PolicyGroup(policy, tuple(names.split())) for policy, names in _GROUPS.items()),
)
