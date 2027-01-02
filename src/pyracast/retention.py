import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from pyracast.accounts.retention import (
    end_expired_sessions,
    purge_closed_invitations,
    purge_ended_support_visits,
    reclaim_abandoned_signups,
)
from pyracast.links.storage import purge_replies
from pyracast.method_forecasts.stop_light import purge_old_light
from pyracast.notifications.outbox import purge_finished_mail
from pyracast.notifications.retention import trim_rendered_mail
from pyracast.outreach.comparisons import drop_unused_comparisons
from pyracast.outreach.proof_lifecycle import (
    erase_closed_proof_requests,
    expire_elapsed_proof_links,
    trim_expired_proof_payloads,
)
from pyracast.outreach.queue import forget_notes_of_deleted_workspaces
from pyracast.plants.production_import_jobs import expire_abandoned_production_imports

logger = logging.getLogger(__name__)
# Rows one sweep removes or trims per dispatcher cycle, oldest first; the next cycle continues.
SWEEP_BATCH = 500


@dataclass(frozen=True)
class Retention:
    rows: str
    period: timedelta
    # Removes or trims at most `limit` rows that ended before the cutoff; returns how many.
    sweep: Callable[[datetime, int], int]

    def run(self, now: datetime) -> int:
        count = self.sweep(now - self.period, SWEEP_BATCH)
        if count:
            logger.info("retention_swept rows=%s count=%s", self.rows, count)
        return count


def _erase_proof_requests(cutoff: datetime, limit: int) -> int:
    period = next(entry.period for entry in RETENTION if entry.sweep is _erase_proof_requests)
    return erase_closed_proof_requests(cutoff, limit, closed_period=period)


# How long each kind of row is kept after it ended: the owner's privacy decision, changed only
# with the owner.
RETENTION = (
    Retention("source_replies", timedelta(days=35), purge_replies),
    Retention("abandoned_production_imports", timedelta(0), expire_abandoned_production_imports),
    Retention("sessions", timedelta(0), end_expired_sessions),
    Retention("abandoned_signups", timedelta(days=7), reclaim_abandoned_signups),
    Retention("deleted_workspace_notes", timedelta(0), forget_notes_of_deleted_workspaces),
    Retention("unused_comparisons", timedelta(0), drop_unused_comparisons),
    Retention("expired_proof_links", timedelta(0), expire_elapsed_proof_links),
    Retention("expired_proof_payloads", timedelta(days=30), trim_expired_proof_payloads),
    Retention("closed_proof_requests", timedelta(days=90), _erase_proof_requests),
    Retention("finished_mail", timedelta(days=7), purge_finished_mail),
    Retention("closed_invitations", timedelta(days=90), purge_closed_invitations),
    Retention("rendered_reminder_mail", timedelta(days=90), trim_rendered_mail),
    Retention("satellite_light", timedelta(days=150), purge_old_light),
    Retention("ended_support_visits", timedelta(days=730), purge_ended_support_visits),
)

# Retention or reason every table in public stays; checked against the live schema in
# tests/test_schema_catalog.py so every new table states its lifecycle before landing.
TABLE_RETENTION: Mapping[str, str] = {
    # Framework and authentication metadata
    "account_emailaddress": "Deleted on account erasure or abandoned signup reclaim (7 days).",
    "account_emailconfirmation": (
        "Unused while email verification uses session codes; cascades from account_emailaddress."
    ),
    "auth_group": "Bounded Django auth group catalog; kept permanently.",
    "auth_group_permissions": "Bounded Django group-permission links; kept permanently.",
    "auth_permission": "Bounded Django permission catalog; kept permanently.",
    "auth_user": (
        "Anonymized in place on account erasure so audit links stay; reclaimed after 7 days "
        "if abandoned unverified signup (retention.py)."
    ),
    "auth_user_groups": "Deleted on account erasure or abandoned signup reclaim.",
    "auth_user_user_permissions": "Deleted on account erasure or abandoned signup reclaim.",
    "django_admin_log": "Console audit and final-deletion record; kept permanently.",
    "django_content_type": "Bounded Django content-type catalog; kept permanently.",
    "django_migrations": "Applied migration ledger; kept permanently.",
    "django_session": (
        "Expired rows swept every cycle (retention.py); cleared on logout, account erasure "
        "and restore hold."
    ),
    "mfa_authenticator": ("Deleted on account erasure, reset_mfa or abandoned signup reclaim."),
    "socialaccount_socialaccount": (
        "Deleted on disconnect, account erasure or abandoned signup reclaim."
    ),
    "socialaccount_socialapp": "Unused; OAuth clients load from environment variables.",
    "socialaccount_socialtoken": "Unused; SOCIALACCOUNT_STORE_TOKENS is false.",
    "usersessions_usersession": (
        "Orphans swept every cycle (retention.py); cleared on logout, account erasure and "
        "restore hold."
    ),
    # Accounts and workspaces
    "accounts_membership": (
        "Deleted on member removal, account erasure, abandoned signup reclaim or workspace purge."
    ),
    "accounts_portfoliofeedtoken": (
        "Cascades on membership removal, account erasure or workspace purge; revoked on restore "
        "hold."
    ),
    "accounts_servicecursor": (
        "Workspace cursors deleted on workspace purge/reclaim; transient markers deleted when "
        "cleared; fixed lanes stay bounded."
    ),
    "accounts_supportchange": (
        "Immutable for 365 days by trigger; swept 730 days after visit end (retention.py)."
    ),
    "accounts_supportediting": (
        "Immutable for 365 days by trigger; swept 730 days after visit end (retention.py)."
    ),
    "accounts_supportread": (
        "Immutable for 365 days by trigger; swept 730 days after visit end (retention.py)."
    ),
    "accounts_supportvisit": (
        "Immutable for 365 days by trigger; swept 730 days after visit end (retention.py)."
    ),
    "accounts_tenant": (
        "Purged 30 days after soft-deletion once running offers end (workspace_deletion.py), "
        "or after 7 days if abandoned signup (retention.py)."
    ),
    "accounts_termsacceptance": (
        "Legal record of accepted terms; kept permanently (cascades only on abandoned signup "
        "reclaim)."
    ),
    "accounts_useractivity": "Deleted on account erasure or abandoned signup reclaim.",
    "accounts_userlanguagepreference": "Deleted on account erasure or abandoned signup reclaim.",
    "accounts_workspaceadminchange": "Deleted on workspace purge (workspace_deletion.py).",
    "accounts_workspaceinvitation": (
        "Swept 90 days after close (retention.py); also deleted on account erasure or workspace "
        "purge."
    ),
    "accounts_workspacememberremoval": "Deleted on workspace purge (workspace_deletion.py).",
    "accounts_workspacetrialroles": (
        "Personal addresses scrubbed on account erasure; cascade-deleted on workspace purge."
    ),
    "pyracast_authentication_cache": (
        "Expired entries deleted on every write (accounts/cache.py) and on account erasure."
    ),
    # Change requests
    "change_requests_changerequest": "Purged with plant after 30 days in recycle bin (trash.py).",
    "change_requests_incidentchange": "Purged with plant after 30 days in recycle bin (trash.py).",
    "change_requests_productionchangeitem": (
        "Purged with plant after 30 days in recycle bin (trash.py)."
    ),
    # Hosted weather (shared archive, provenance and quota accounting)
    "hosted_weather_hostedrun": (
        "Shared weather archive; immutable by trigger, kept permanently for forecast replay."
    ),
    "hosted_weather_hostedrunavailability": (
        "Shared weather availability log; immutable by trigger, kept permanently for replay."
    ),
    "hosted_weather_hostedrunevidence": (
        "Shared weather contract evidence; immutable by trigger, kept permanently for replay."
    ),
    "hosted_weather_hostedrunrecheck": (
        "Shared weather recheck state; kept permanently to prevent duplicate point-day purchases."
    ),
    "hosted_weather_hostedrunwithdrawal": (
        "Shared weather withdrawal log; immutable by trigger, kept permanently for audit."
    ),
    "hosted_weather_morningopportunity": (
        "Sealed/superseded rows pruned after 7 days (morning_schedule.py; trigger keeps 2 days)."
    ),
    "hosted_weather_satellitelightday": "Swept after 150 days (retention.py).",
    "hosted_weather_weatheracquisitionconflict": (
        "Conflicting provider reply evidence; immutable by trigger, kept permanently for audit."
    ),
    "hosted_weather_weatherarchivefloor": "Bounded 8-row model archive floor state; stays.",
    "hosted_weather_weatherdiscoverycursor": "Singleton discovery cursor; bounded 1-row state.",
    "hosted_weather_weatherextensionday": (
        "Shared history extension day outcomes; kept permanently for weather history accounting."
    ),
    "hosted_weather_weatherextensionspan": (
        "Admitted history extension spans; merged on update, kept per active weather point."
    ),
    "hosted_weather_weatherfeed": (
        "Shared weather point feeds; bounded per coordinate/mode, kept permanently."
    ),
    "hosted_weather_weathergridchange": (
        "Detected grid shifts; immutable by trigger, kept permanently for provenance."
    ),
    "hosted_weather_weathergriddisposition": (
        "Grid shift review dispositions; immutable by trigger, kept permanently for audit."
    ),
    "hosted_weather_weatherhistorysettings": "Singleton history budget config; bounded 1-row.",
    "hosted_weather_weatherincident": (
        "Weather provider incidents; immutable once resolved by trigger, kept permanently."
    ),
    "hosted_weather_weatherperiod": (
        "Weather quota billing periods; kept permanently for provider cost accounting."
    ),
    "hosted_weather_weatherpointrepairallowance": (
        "Monthly per-point repair allowance counters; kept permanently for quota audit."
    ),
    "hosted_weather_weatherpointspend": (
        "Per-point call spend counters; kept permanently for quota accounting."
    ),
    "hosted_weather_weatherpurchaseattempt": (
        "Weather purchase attempts; non-deletable by trigger, kept permanently for billing audit."
    ),
    "hosted_weather_weatherreceipt": (
        "Weather purchase receipts; non-deletable by trigger, kept permanently for billing audit."
    ),
    "hosted_weather_weatherservice": "Bounded 4-row weather service config/state; stays.",
    "hosted_weather_weatherterms": (
        "Provider quota terms; immutable by trigger, kept permanently for billing audit."
    ),
    "hosted_weather_weatherusage": (
        "Monthly/daily weather call totals; kept permanently for provider cost accounting."
    ),
    # Incidents
    "incidents_incidentacknowledgement": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "incidents_incidentrevision": "Purged with plant after 30 days in recycle bin (trash.py).",
    "incidents_openlossanswer": (
        "Replaced same day on re-answer; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "incidents_outagecandidate": "Purged with plant after 30 days in recycle bin (trash.py).",
    "incidents_outagecandidateevidence": (
        "Purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "incidents_partiallosscontradiction": (
        "Purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "incidents_plantincident": "Purged with plant after 30 days in recycle bin (trash.py).",
    "incidents_pricestopsetting": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "incidents_stopdecision": "Purged with plant after 30 days in recycle bin (trash.py).",
    # Inverter and meter links
    "links_device": "Purged with plant after 30 days in recycle bin (trash.py).",
    "links_deviceday": "Purged with plant after 30 days in recycle bin (trash.py).",
    "links_linkedhour": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "links_sourceaccount": (
        "Secrets wiped when last active grant revokes (links/accounts.py); account row stays "
        "for reconnect and audit."
    ),
    "links_sourcegrant": (
        "Revoked on plant trash; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "links_sourceinvite": "Purged with plant after 30 days in recycle bin (trash.py).",
    "links_sourcereply": (
        "Raw maker replies swept after 35 days (retention.py), excluded from dumps and purged "
        "with plant (trash.py)."
    ),
    # Market rules
    "market_rules_dollarrate": (
        "Daily TCMB USD exchange rates; kept permanently for historical imbalance calculations."
    ),
    "market_rules_marketdecision": (
        "Regulatory market rule decisions; kept permanently for historical cost calculations."
    ),
    "market_rules_marketrulevalue": (
        "Rate values per market decision; kept permanently for historical cost calculations."
    ),
    # Metering: shared public market/directory/meter/official feeds and plant-owned records
    "metering_directoryconflict": (
        "Active directory conflicts; deleted when resolved or obsolete (directory_reconcile.py)."
    ),
    "metering_directorycontent": (
        "Shared EPIAS directory payloads; immutable by trigger, kept permanently for provenance."
    ),
    "metering_directoryedition": (
        "Shared EPIAS directory editions; immutable by trigger, kept permanently for provenance."
    ),
    "metering_directoryentry": (
        "Shared EPIAS directory entries; immutable by trigger, kept permanently for provenance."
    ),
    "metering_directoryhead": "Bounded 2-row directory head pointers; stays.",
    "metering_directorynamenotice": (
        "Shared directory name-change notices; immutable by trigger, kept permanently."
    ),
    "metering_directoryrefresh": "Shared directory refresh history; kept permanently for audit.",
    "metering_eicverification": (
        "Deleted on verification close/cancel and purged with plant (trash.py)."
    ),
    "metering_epiascollectionjob": "Purged with plant after 30 days in recycle bin (trash.py).",
    "metering_epiasconnection": "Purged with plant after 30 days in recycle bin (trash.py).",
    "metering_epiasconnectionrevision": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "metering_epiasmeterevidence": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "metering_epiassnapshot": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "metering_marketaccount": "Singleton EPIAS account lease/pause state; bounded 1-row.",
    "metering_marketdispatchcleanup": (
        "Transient cleanup queue; deleted immediately once applied (market_admission.py)."
    ),
    "metering_marketprice": (
        "Hourly market prices; kept permanently for historical imbalance calculations."
    ),
    "metering_marketpricefeed": "Bounded per-feed price cursor state; stays.",
    "metering_metercollection": (
        "Shared public meter feeds; survive plant removal, kept permanently for replay."
    ),
    "metering_meteredition": (
        "Shared meter editions; non-deletable by trigger, kept permanently for replay."
    ),
    "metering_meterincident": (
        "Shared meter feed incidents; survive plant removal, kept permanently for audit."
    ),
    "metering_meterperiod": (
        "Shared meter periods; survive plant removal, kept permanently for replay."
    ),
    "metering_meterpublication": (
        "Shared meter publications; non-deletable by trigger, kept permanently for replay."
    ),
    "metering_meterreceipt": (
        "Shared meter receipts; non-deletable by trigger, kept permanently for provenance."
    ),
    "metering_meterrequest": (
        "Shared meter requests; non-deletable by trigger, kept permanently for provenance."
    ),
    "metering_meterrequirement": (
        "Shared meter requirements; survive plant removal, kept permanently for replay."
    ),
    "metering_metersend": (
        "Shared meter sends; non-deletable by trigger, kept permanently for provenance."
    ),
    "metering_metersubscription": "Purged with plant after 30 days in recycle bin (trash.py).",
    "metering_metertransmission": (
        "Shared meter transmissions; non-deletable by trigger, kept permanently for audit."
    ),
    "metering_meterwithdrawal": (
        "Shared meter withdrawals; non-deletable by trigger, kept permanently for audit."
    ),
    "metering_officialattempt": (
        "Shared official KGUP fetch attempts; kept permanently for acquisition audit."
    ),
    "metering_officialedition": (
        "Shared official KGUP editions; non-deletable by trigger, kept permanently for replay."
    ),
    "metering_officialincident": (
        "Shared official KGUP incidents; non-deletable by trigger, kept permanently for audit."
    ),
    "metering_officialinput": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "metering_officialreceipt": (
        "Shared official KGUP receipts; non-deletable by trigger, kept permanently for provenance."
    ),
    "metering_officialrequest": (
        "Shared official KGUP requests; kept permanently for acquisition audit."
    ),
    "metering_officialresource": (
        "Shared official KGUP resources; survive plant removal, kept permanently."
    ),
    "metering_officialschedulebasis": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "metering_officialschedulehour": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "metering_officialschedulejob": "Purged with plant after 30 days in recycle bin (trash.py).",
    "metering_officialschedulemapping": (
        "Purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "metering_officialschedulesnapshot": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "metering_officialscheduleunit": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "metering_officialsubscription": "Purged with plant after 30 days in recycle bin (trash.py).",
    "metering_plantcodeproposal": "Purged with plant after 30 days in recycle bin (trash.py).",
    "metering_schedulediscoveryjob": "Purged with plant after 30 days in recycle bin (trash.py).",
    "metering_scheduleknowledge": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "metering_schedulereceipt": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "metering_schedulestate": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "metering_systemdirection": (
        "Hourly balancing system directions; kept permanently for imbalance calculations."
    ),
    # Method forecasts
    "method_forecasts_keptpast": (
        "Unlogged fitted-past cache excluded from dumps; rows before Istanbul yesterday deleted "
        "(past_schedule.py), also purged with plant."
    ),
    "method_forecasts_methodcheck": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "method_forecasts_methodslotjob": "Purged with plant after 30 days in recycle bin (trash.py).",
    "method_forecasts_retrospectiverequest": (
        "Purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "method_forecasts_retrospectiveunit": (
        "Purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "method_forecasts_settledtermsmonth": (
        "Purged with plant after 30 days in recycle bin (trash.py)."
    ),
    # Notifications
    "notifications_deliveryrecipient": (
        "Deleted 90 days after scheduled send (retention.py), on account erasure and on plant "
        "purge."
    ),
    "notifications_notificationdelivery": (
        "Rendered body cleared after 90 days (retention.py); delivery record stays until plant "
        "purge (trash.py)."
    ),
    "notifications_notificationsettings": "Singleton global recipient-cap config; bounded 1-row.",
    "notifications_outboundmail": (
        "Finished mail swept after 7 days (retention.py); notices scrubbed on plant purge; "
        "account mail deleted on erasure."
    ),
    "notifications_remindermemberrole": (
        "Purged with plant (trash.py) or deleted on membership removal."
    ),
    "notifications_reminderrecipient": (
        "Deleted on account erasure or purged with plant (trash.py)."
    ),
    "notifications_reminderrecipienttie": (
        "Deleted on account erasure, membership removal or plant purge (trash.py)."
    ),
    "notifications_reminderschedule": "Purged with plant after 30 days in recycle bin (trash.py).",
    # Orchestration
    "orchestration_dispatcherstatus": "Bounded 7-row last dispatcher phase status; stays.",
    "orchestration_healthfault": (
        "Ended faults deleted after 30 days (standing_faults.py); also purged with region or "
        "delivery."
    ),
    "orchestration_restorehold": "Database restore hold audit log; kept permanently.",
    "orchestration_statementtotals": "Singleton hourly statement-time baseline; bounded 1-row.",
    # Outreach and commercial records
    "outreach_comparison": (
        "Unused drafts swept (retention.py); comparisons tied to sent outreach stay permanently "
        "(plant detached and table cleared on purge)."
    ),
    "outreach_contact": "Deleted on account erasure or workspace purge (workspace_deletion.py).",
    "outreach_invoice": "Commercial invoice records; kept permanently as financial record.",
    "outreach_lastmailday": "Purged with plant after 30 days in recycle bin (trash.py).",
    "outreach_mailrefusal": (
        "Opted-out addresses; kept permanently so refused recipients are never mailed again."
    ),
    "outreach_offer": (
        "Commercial offers; kept permanently as commercial record (plant detached on purge)."
    ),
    "outreach_offercounter": "Yearly offer sequence counter; bounded one row per year, stays.",
    "outreach_outreachfile": (
        "Deleted when draft resets/deletes; frozen attachments of sent mail kept permanently."
    ),
    "outreach_outreachmail": (
        "Unsent drafts deleted on account erasure; sent mail kept permanently as commercial "
        "record (tenant detached on purge)."
    ),
    "outreach_outreachrecipient": (
        "Deleted with unsent mail; recipients of sent outreach mail kept permanently."
    ),
    "outreach_proofrequest": (
        "Links expire at deadline, payloads trimmed at 30 days, personal data erased at 90 days "
        "closed or 180 days open (retention.py); anonymized audit row stays permanently."
    ),
    "outreach_senderdetails": "Singleton outreach sender signature config; bounded 1-row.",
    "outreach_workspacecallrecord": (
        "Call note cleared on workspace deletion (retention.py); cascade-deleted on workspace "
        "purge."
    ),
    # Plants
    "plants_filedplanconfirmation": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "plants_filedplanconfirmationhour": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "plants_forecastupdatestate": (
        "Deleted on completion/reconcile and purged with plant (trash.py)."
    ),
    "plants_methodissue": (
        "Immutable by trigger; shadow/superseded issues replaced and all rows purged with plant "
        "(trash.py)."
    ),
    "plants_methodissuerefusal": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "plants_methodissueversion": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "plants_pastdaysstart": (
        "Global past-days cutoff history; non-deletable by trigger, kept permanently."
    ),
    "plants_plant": "Purged with region after 30 days in recycle bin (trash.py).",
    "plants_plantcapacity": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "plants_plantcapacityarray": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "plants_plantcapacityrow": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "plants_plantcapacitystation": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "plants_plantconfiguration": "Purged with plant after 30 days in recycle bin (trash.py).",
    "plants_plantevent": "Purged with plant after 30 days in recycle bin (trash.py).",
    "plants_plantfactsvalidity": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "plants_plantmethodfacts": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "plants_plantproductionplan": "Purged with plant after 30 days in recycle bin (trash.py).",
    "plants_plantproductionplanhour": "Purged with plant after 30 days in recycle bin (trash.py).",
    "plants_plantregime": "Purged with plant after 30 days in recycle bin (trash.py).",
    "plants_plantregimeevidence": "Purged with plant after 30 days in recycle bin (trash.py).",
    "plants_plantregimerow": "Purged with plant after 30 days in recycle bin (trash.py).",
    "plants_plantsensorreading": (
        "Replaced on overlapping re-import and purged with plant (trash.py)."
    ),
    "plants_plantsubmission": "Purged with plant after 30 days in recycle bin (trash.py).",
    "plants_productionimport": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    "plants_productionimportjob": (
        "Uploaded file bytes cleared on finish or expiry (1 day, or 30 days awaiting approval; "
        "retention.py); job record purged with plant (trash.py)."
    ),
    "plants_productionobservation": (
        "Immutable revision chain by trigger; purged with plant after 30 days in recycle bin "
        "(trash.py)."
    ),
    "plants_withdrawalissueimpact": (
        "Immutable by trigger; purged with plant after 30 days in recycle bin (trash.py)."
    ),
    # Regions
    "regions_auditevent": "Purged with region after 30 days in recycle bin (trash.py).",
    "regions_region": (
        "Soft-deleted and purged after 30 days in recycle bin once running offers end (trash.py)."
    ),
    "regions_regionlocationchangerequest": (
        "Purged with region after 30 days in recycle bin (trash.py)."
    ),
    # Weather centres (shared archive)
    "weather_centres_centrerun": (
        "Shared weather-centre forecast archive; kept permanently for replay and model fitting."
    ),
    "weather_centres_centrerunstate": (
        "Shared weather-centre run schedule and backoff state; kept permanently per run."
    ),
    "weather_centres_countryrun": (
        "Shared country-wide ECMWF archive; kept permanently to seed new plant locations."
    ),
    "weather_centres_weathernextbox": (
        "Shared WeatherNext bounding-box archive; kept permanently for point extraction and replay."
    ),
    "weather_centres_weathernextrenewal": (
        "WeatherNext renewal buffer; days before Istanbul today deleted on each run "
        "(weather_centres/collection.py)."
    ),
}
