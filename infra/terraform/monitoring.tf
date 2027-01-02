resource "google_monitoring_notification_channel" "operator" {
  display_name = "${var.name} operator email"
  type         = "email"
  labels = {
    email_address = var.acme_email
  }
  depends_on = [google_project_service.required]
}

resource "google_monitoring_uptime_check_config" "readiness" {
  display_name       = "${var.name} HTTPS readiness"
  timeout            = "10s"
  period             = "300s"
  selected_regions   = ["EUROPE", "USA", "ASIA_PACIFIC"]
  log_check_failures = true

  http_check {
    path           = "/health/ready/"
    port           = 443
    use_ssl        = true
    validate_ssl   = true
    request_method = "GET"

    accepted_response_status_codes {
      status_value = 200
    }
  }

  monitored_resource {
    type = "uptime_url"
    labels = {
      project_id = var.project_id
      host       = var.domain
    }
  }

  depends_on = [google_project_service.required]
}

resource "google_monitoring_alert_policy" "readiness" {
  display_name          = "${var.name} HTTPS readiness failure"
  combiner              = "OR"
  enabled               = true
  notification_channels = [google_monitoring_notification_channel.operator.name]
  user_labels           = local.labels

  conditions {
    display_name = "At least two checker locations fail for five minutes"
    condition_threshold {
      filter = join(" AND ", [
        "metric.type=\"monitoring.googleapis.com/uptime_check/check_passed\"",
        "metric.label.check_id=\"${google_monitoring_uptime_check_config.readiness.uptime_check_id}\"",
        "resource.type=\"uptime_url\"",
      ])
      comparison      = "COMPARISON_GT"
      threshold_value = 1
      duration        = "300s"

      aggregations {
        alignment_period     = "60s"
        per_series_aligner   = "ALIGN_NEXT_OLDER"
        cross_series_reducer = "REDUCE_COUNT_FALSE"
        group_by_fields      = ["resource.label.host"]
      }

      trigger {
        count = 1
      }
    }
  }

  documentation {
    mime_type = "text/markdown"
    content   = "Pyracast HTTPS readiness has failed from at least two checker locations for five minutes. Inspect the VM, local PostgreSQL and the latest release. Check /var/lib/pyracast/release-blocked before restarting the application."
  }
}

locals {
  # Every operations event a log-match policy alerts on, each with its own policy. A key names an
  # existing policy (backup, runtime, host, certificate, secrets and origin_pull existed first):
  # renaming one replaces that policy. rate_limit overrides the hourly notification rate; label
  # names the line field whose values are rate-limited apart, shown in the mail as label_title.
  # labels names several, of which `notice` numbers each mail; content is then the whole mail.
  operations_alerts = {
    backup            = { event = "pyracast_backup_failed", description = "A database backup failed or the latest verified snapshot is over 90 minutes old, including time in maintenance." }
    backup_setting    = { event = "pyracast_backup_setting_invalid", description = "daily_backups in the host configuration is neither true nor false; an hourly backup run ends failed." }
    backup_daily_copy = { event = "pyracast_backup_daily_copy_failed", description = "The hourly backup succeeded, but its daily copy failed." }
    content_sync      = { event = "pyracast_content_sync_unhealthy", description = "The content sync timer is inactive or has not completed a successful check within ten minutes." }
    rehearsal         = { event = "pyracast_rehearsal_unhealthy", description = "The restore rehearsal failed or none passed within eight days." }
    runtime           = { event = "pyracast_runtime_unhealthy", description = "A service stays unhealthy and the watchdog does not heal it: the heal failed, three heals within an hour were spent, or it is not restarted (heal and reason say which); or pyracast.service is stopped outside a release." }
    container_restart = { event = "pyracast_container_restarted", description = "Docker restarted a container after it crashed or was killed for memory; the line gives restarts, restart_count, oom_killed and exit_code.", label = "container", label_title = "Container" }
    fault_began       = { event = "pyracast_fault_began", content = "$${log.extracted_label.advice}\n\nAyrıntılar: https://${var.domain}/admin/\nSüren bir arıza bitince ayrıca e-posta gelir.", rate_limit = "86400s", labels = "notice,faults,advice", subject = "Pyracast: $${log.extracted_label.faults}" }
    fault_ended       = { event = "pyracast_fault_ended", content = "Yapmanız gereken bir şey yok.", rate_limit = "86400s", labels = "notice,faults", subject = "Pyracast, sona erdi: $${log.extracted_label.faults}" }
    watchdog_step     = { event = "pyracast_watchdog_step_failed", description = "One watchdog check could not run; the line names the step." }
    release_blocked   = { event = "pyracast_release_blocked", description = "A release keeps the site in maintenance and the host cannot recover it by itself, or has for more than 30 minutes.", label = "recovery", label_title = "State" }
    host              = { event = "pyracast_host_capacity", description = "The VM has less than 15 percent disk space or 10 percent available memory." }
    reboot_required   = { event = "pyracast_reboot_required", description = "The host has needed a reboot for more than seven days; the line gives days.", rate_limit = "86400s" }
    certificate       = { event = "pyracast_certificate_expiring", description = "The origin certificate has less than a quarter of its lifetime left, so its renewal is failing." }
    secrets           = { event = "pyracast_secrets_failed", description = "The runtime secret helper could not prepare a release's environment files; the line names the category." }
    origin_pull       = { event = "pyracast_origin_pull_unenforced", description = "Origin pulls are required, but port 443 no longer refuses a handshake without the edge's certificate." }
  }
}

resource "google_monitoring_alert_policy" "operations" {
  for_each              = local.operations_alerts
  display_name          = "${var.name} ${each.key} failure"
  combiner              = "OR"
  enabled               = true
  notification_channels = [google_monitoring_notification_channel.operator.name]
  user_labels           = local.labels

  conditions {
    display_name = "${each.key} operational warning"
    condition_matched_log {
      filter = join(" AND ", [
        "resource.type=\"gce_instance\"",
        "logName=\"projects/${var.project_id}/logs/pyracast-operations\"",
        "jsonPayload.event=\"${each.value.event}\"",
      ])
      label_extractors = { for name in compact(split(",", lookup(each.value, "labels", lookup(each.value, "label", "")))) : name => "EXTRACT(jsonPayload.${name})" }
    }
  }

  alert_strategy {
    notification_rate_limit {
      period = lookup(each.value, "rate_limit", "3600s")
    }
    auto_close = "86400s"
  }

  documentation {
    mime_type = "text/markdown"
    subject   = lookup(each.value, "subject", null)
    content   = lookup(each.value, "content", "${each.value.event}: ${lookup(each.value, "description", "")} What to check first and how to recover: the event's row under Alert events in DEPLOYMENT.md. A line with test set to true is a test alert.${lookup(each.value, "label", null) == null ? "" : " ${each.value.label_title}: $${log.extracted_label.${each.value.label}}."}")
  }
}

resource "google_logging_metric" "watchdog_heartbeat" {
  name = "${var.name}-watchdog-heartbeat"

  filter = join(" AND ", [
    "resource.type=\"gce_instance\"",
    "logName=\"projects/${var.project_id}/logs/pyracast-operations\"",
    "jsonPayload.event=\"pyracast_watchdog_heartbeat\"",
    "NOT jsonPayload.test=true",
  ])

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }

  depends_on = [google_project_service.required]
}

resource "google_monitoring_alert_policy" "watchdog_heartbeat" {
  display_name          = "${var.name} watchdog heartbeat missing"
  combiner              = "OR"
  enabled               = true
  notification_channels = [google_monitoring_notification_channel.operator.name]
  user_labels           = local.labels

  conditions {
    display_name = "No watchdog heartbeat for fifteen minutes"
    condition_absent {
      filter = join(" AND ", [
        "metric.type=\"logging.googleapis.com/user/${google_logging_metric.watchdog_heartbeat.name}\"",
        "resource.type=\"gce_instance\"",
      ])
      duration = "900s"

      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  alert_strategy {
    auto_close = "86400s"
  }

  documentation {
    mime_type = "text/markdown"
    content   = "The host watchdog has reported nothing for fifteen minutes: the VM is down or pyracast-watchdog.timer stopped. Inspect systemctl status pyracast-watchdog.timer and journalctl -u pyracast-watchdog.service."
  }
}

# One line per watchdog run that restarted containers which then recovered. Counted in total:
# `services` is a list, and a label holds one value, so per service would miss a run that
# restarted two.
resource "google_logging_metric" "runtime_restarts" {
  name = "${var.name}-runtime-restarts"

  filter = join(" AND ", [
    "resource.type=\"gce_instance\"",
    "logName=\"projects/${var.project_id}/logs/pyracast-operations\"",
    "jsonPayload.event=\"pyracast_runtime_restarted\"",
    "NOT jsonPayload.test=true",
  ])

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }

  depends_on = [google_project_service.required]
}

resource "google_monitoring_alert_policy" "runtime_restarts" {
  display_name          = "${var.name} repeated container restarts"
  combiner              = "OR"
  enabled               = true
  notification_channels = [google_monitoring_notification_channel.operator.name]
  user_labels           = local.labels

  # The window is the named period plus the minute the condition must hold (duration).
  conditions {
    display_name = "Three watchdog restarts within one hour"
    condition_threshold {
      filter = join(" AND ", [
        "metric.type=\"logging.googleapis.com/user/${google_logging_metric.runtime_restarts.name}\"",
        "resource.type=\"gce_instance\"",
      ])
      comparison              = "COMPARISON_GT"
      threshold_value         = 2
      duration                = "60s"
      evaluation_missing_data = "EVALUATION_MISSING_DATA_INACTIVE"

      aggregations {
        alignment_period     = "3660s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  # An empty window closes the incident (evaluation_missing_data); this backs that up, never
  # sooner than the longest window could still hold the lines that opened it.
  alert_strategy {
    auto_close = "3660s"
  }

  documentation {
    mime_type = "text/markdown"
    content   = "pyracast_runtime_restarted: the watchdog restarted containers in at least three runs within one hour and they recovered each time, so one keeps crashing. Test alerts never count. What to check first and how to recover: the event's row under Alert events in DEPLOYMENT.md."
  }
}

# One line per watchdog run whose delivery report could not be read. The host tells it, since the
# report follows its faults in the same database that may be down.
resource "google_logging_metric" "delivery_unreadable" {
  name = "${var.name}-delivery-unreadable"

  filter = join(" AND ", [
    "resource.type=\"gce_instance\"",
    "logName=\"projects/${var.project_id}/logs/pyracast-operations\"",
    "jsonPayload.event=\"pyracast_delivery_unreadable\"",
    "NOT jsonPayload.test=true",
  ])

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }

  depends_on = [google_project_service.required]
}

# HTTP 500, a queue message whose worker failed, a web worker the kernel ended, a security
# line that could not be written, or an uncaught Python/thread exception: errors no code
# expected, so no check knows them.
resource "google_logging_metric" "unhandled_errors" {
  name = "${var.name}-unhandled-errors"

  filter = join(" AND ", [
    "resource.type=\"gce_instance\"",
    "logName=\"projects/${var.project_id}/logs/gcplogs-docker-driver\"",
    "jsonPayload.container.name=~\"^/pyracast-(api|worker|background|links|notifications|dispatcher)-[0-9]+$\"",
    "jsonPayload.message=~\"^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2},[0-9]{3} (ERROR|CRITICAL) (django[.]request ([{]\\\"message\\\": \\\")?Internal Server Error|dramatiq[.]|gunicorn[.]error ([{]\\\"message\\\": \\\")?Worker |pyracast[.]accounts[.]audit (security_line_failed |[{]\\\"event\\\": \\\"security_line_failed\\\")|pyracast[.]uncaught )\"",
  ])

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }

  depends_on = [google_project_service.required]
}

resource "google_monitoring_alert_policy" "delivery_unreadable" {
  display_name          = "${var.name} delivery report unreadable"
  combiner              = "OR"
  enabled               = true
  notification_channels = [google_monitoring_notification_channel.operator.name]
  user_labels           = local.labels

  # The window is the named period plus the minute the condition must hold (duration).
  conditions {
    display_name = "Four unreadable reports within twenty-five minutes"
    condition_threshold {
      filter = join(" AND ", [
        "metric.type=\"logging.googleapis.com/user/${google_logging_metric.delivery_unreadable.name}\"",
        "resource.type=\"gce_instance\"",
      ])
      comparison              = "COMPARISON_GT"
      threshold_value         = 3
      duration                = "60s"
      evaluation_missing_data = "EVALUATION_MISSING_DATA_INACTIVE"

      aggregations {
        alignment_period     = "1560s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  alert_strategy {
    auto_close = "3660s"
  }

  documentation {
    mime_type = "text/markdown"
    subject   = "Pyracast: Arıza raporu okunamıyor"
    content   = "Tahminlerin ve e-postaların arıza raporu 20 dakikadır okunamıyor; düzelene kadar yeni arızaları bildiremeyiz. Önce sitenin açılıp açılmadığına bakın; nedeni sunucuda `pyracast check_delivery_health` yazar."
  }
}

resource "google_monitoring_alert_policy" "unhandled_errors" {
  display_name          = "${var.name} unhandled application error"
  combiner              = "OR"
  enabled               = true
  notification_channels = [google_monitoring_notification_channel.operator.name]
  user_labels           = local.labels

  # The window is the named period plus the minute the condition must hold (duration).
  conditions {
    display_name = "An error no code expected within one hour"
    condition_threshold {
      filter = join(" AND ", [
        "metric.type=\"logging.googleapis.com/user/${google_logging_metric.unhandled_errors.name}\"",
        "resource.type=\"gce_instance\"",
      ])
      comparison              = "COMPARISON_GT"
      threshold_value         = 0
      duration                = "60s"
      evaluation_missing_data = "EVALUATION_MISSING_DATA_INACTIVE"

      aggregations {
        alignment_period     = "3660s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  alert_strategy {
    auto_close = "3660s"
  }

  documentation {
    mime_type = "text/markdown"
    subject   = "Pyracast: Beklenmeyen hata"
    content   = "Bir sayfa ya da arka plan işi beklenmeyen bir hatayla durdu; aynı hata yeniden çıkabilir. Nedeni, bu saatlerde kapsayıcıların ERROR ya da CRITICAL satırlarında yazar."
  }
}

# One line per dispatcher phase finish; absence detects a stopped dispatcher or broken gcplogs
# shipping that would leave container-log alerts silent.
resource "google_logging_metric" "container_log_heartbeat" {
  name = "${var.name}-container-log-heartbeat"

  filter = join(" AND ", [
    "resource.type=\"gce_instance\"",
    "logName=\"projects/${var.project_id}/logs/gcplogs-docker-driver\"",
    "jsonPayload.container.name=~\"^/pyracast-dispatcher-[0-9]+$\"",
    "jsonPayload.message=~\"^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2},[0-9]{3} INFO pyracast[.]orchestration[.]dispatcher (dispatch_phase_finished |[{]\\\"event\\\": \\\"dispatch_phase_finished\\\")\"",
  ])

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }

  depends_on = [google_project_service.required]
}

resource "google_monitoring_alert_policy" "container_log_heartbeat" {
  display_name          = "${var.name} container log heartbeat missing"
  combiner              = "OR"
  enabled               = true
  notification_channels = [google_monitoring_notification_channel.operator.name]
  user_labels           = local.labels

  conditions {
    display_name = "No dispatcher container log for thirty minutes"
    condition_absent {
      filter = join(" AND ", [
        "metric.type=\"logging.googleapis.com/user/${google_logging_metric.container_log_heartbeat.name}\"",
        "resource.type=\"gce_instance\"",
      ])
      duration = "1800s"

      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  alert_strategy {
    auto_close = "86400s"
  }

  documentation {
    mime_type = "text/markdown"
    content   = "No dispatcher phase-finished heartbeat reached Cloud Logging for thirty minutes (expected during a restore hold or a long release). Inspect release/hold status, `compose ps`, `compose logs --tail 50 dispatcher`, INFO logging, and Docker daemon logs."
  }
}

resource "google_monitoring_alert_policy" "processor" {
  display_name          = "${var.name} processor busy"
  combiner              = "OR"
  enabled               = true
  notification_channels = [google_monitoring_notification_channel.operator.name]
  user_labels           = local.labels

  conditions {
    display_name = "Above 85 percent for thirty minutes"
    condition_threshold {
      filter = join(" AND ", [
        "metric.type=\"compute.googleapis.com/instance/cpu/utilization\"",
        "resource.type=\"gce_instance\"",
      ])
      comparison      = "COMPARISON_GT"
      threshold_value = 0.85
      duration        = "1800s"

      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_MEAN"
      }

      trigger {
        count = 1
      }
    }
  }

  alert_strategy {
    auto_close = "86400s"
  }

  documentation {
    mime_type = "text/markdown"
    subject   = "Pyracast: Sunucu yarım saattir çok yoğun"
    content   = "Sayfalar ve tahminler yavaşlayabilir. Neden tek bir sorguysa konsolun genel bakış sayfasında yazar; değilse sunucuda `docker stats` hangi kapsayıcının yoğun olduğunu gösterir."
  }
}

locals {
  # gcplogs writes each container line as jsonPayload.message and the container's name, which
  # Docker sets and no line can change, as jsonPayload.container.name: Compose names it
  # /<project>-<service>-<n>, or /<project>-<service>-run-<id> for `compose run`. Only the
  # services that write security lines count. Their records start one line each with
  # "<date> <time,ms> <level> <logger> " (pyracast.log_lines; every further line is indented),
  # so the anchored pattern matches only a record of the pyracast.security logger.
  security_log_filter = join(" AND ", [
    "resource.type=\"gce_instance\"",
    "logName=\"projects/${var.project_id}/logs/gcplogs-docker-driver\"",
    "jsonPayload.container.name=~\"^/pyracast-(api|worker|background|links|notifications|dispatcher|migrate)-([0-9]+|run-[0-9a-f]+)$\"",
    "jsonPayload.message=~\"^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2},[0-9]{3} [A-Z]+ pyracast[.]security \"",
  ])
}

# Security lines are kept 365 days here; the default bucket keeps its own copy for 30 days.
resource "google_logging_project_bucket_config" "security" {
  project        = var.project_id
  location       = var.region
  bucket_id      = "${var.name}-security"
  description    = "pyracast.security lines, kept 365 days."
  retention_days = 365

  depends_on = [google_project_service.required]
}

# A sink into a log bucket of its own project is authorized without a service account or grant.
resource "google_logging_project_sink" "security" {
  name        = "${var.name}-security"
  description = "Routes the pyracast.security lines to their 365-day bucket."
  destination = "logging.googleapis.com/projects/${var.project_id}/locations/${google_logging_project_bucket_config.security.location}/buckets/${google_logging_project_bucket_config.security.bucket_id}"
  filter      = local.security_log_filter
}

# Counts by event the same pyracast.security lines the security sink keeps.
resource "google_logging_metric" "security_events" {
  name = "${var.name}-security-events"

  filter = local.security_log_filter

  label_extractors = {
    event = "REGEXP_EXTRACT(jsonPayload.message, \"\\\"event\\\": \\\"([a-z_]+)\\\"\")"
  }

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"

    labels {
      key        = "event"
      value_type = "STRING"
    }
  }

  depends_on = [google_project_service.required]
}

resource "google_monitoring_alert_policy" "security" {
  for_each = {
    sign_in_lockouts       = { signal = "login_locked", threshold = 20, description = "More than 20 sign-ins were refused by the failure limits within ten minutes. Inspect the pyracast.security lines for the client addresses and subjects involved." }
    second_factor_lockouts = { signal = "second_factor_locked", threshold = 5, description = "More than 5 second-factor checks were refused by the failure limits within ten minutes. Inspect the pyracast.security lines for the accounts involved." }
    authorization_refusals = { signal = "authorization_denied", threshold = 30, description = "Signed-in accounts were refused more than 30 times within ten minutes. Inspect the pyracast.security lines for the accounts, views and workspaces involved." }
    csrf_refusals          = { signal = "csrf_refused", threshold = 10, description = "Signed-in requests failed the CSRF check more than 10 times within ten minutes. Inspect the pyracast.security lines and the client addresses involved." }
    invitation_limits      = { signal = "invitation_limited", threshold = 10, description = "Invitation budgets refused more than 10 invitations within ten minutes. Inspect the pyracast.security lines for the senders and workspaces involved." }
    mail_budgets           = { signal = "mail_budget_reached", threshold = 0, description = "A shared hourly or daily mail budget (sign-up codes or invitations from workspaces without an approved plant) was reached. Inspect the pyracast.security lines for scope, reason and workspace." }
    proof_intake           = { signal = "proof_intake_full", threshold = 0, description = "The shared daily limit for plant comparison requests was reached. Check pyracast.security for submission and refusal counts by client address." }
    proxy_headers          = { signal = "invalid_proxy_headers", threshold = 0, description = "A request reached the API with proxy headers it does not trust. Inspect the gateway configuration and the peer address in the pyracast.security line." }
    admin_factor           = { signal = "admin_mfa_provisioned", threshold = 0, description = "An operator provisioned a platform administrator's second factor. Confirm the change was planned." }
  }
  display_name          = "${var.name} security ${each.key}"
  combiner              = "OR"
  enabled               = true
  notification_channels = [google_monitoring_notification_channel.operator.name]
  user_labels           = local.labels

  # The window is the named period plus the minute the condition must hold (duration).
  conditions {
    display_name = "${each.value.signal} above ${each.value.threshold} in ten minutes"
    condition_threshold {
      filter = join(" AND ", [
        "metric.type=\"logging.googleapis.com/user/${google_logging_metric.security_events.name}\"",
        "metric.label.event=\"${each.value.signal}\"",
        "resource.type=\"gce_instance\"",
      ])
      comparison              = "COMPARISON_GT"
      threshold_value         = each.value.threshold
      duration                = "60s"
      evaluation_missing_data = "EVALUATION_MISSING_DATA_INACTIVE"

      aggregations {
        alignment_period     = "660s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  # An empty window closes the incident (evaluation_missing_data); this backs that up, never
  # sooner than the longest window could still hold the lines that opened it.
  alert_strategy {
    auto_close = "3660s"
  }

  documentation {
    mime_type = "text/markdown"
    content   = each.value.description
  }
}

# Matches the lines themselves: only such a condition takes a notification rate limit.
resource "google_monitoring_alert_policy" "support_entries" {
  display_name          = "${var.name} security support_entries"
  combiner              = "OR"
  enabled               = true
  notification_channels = [google_monitoring_notification_channel.operator.name]
  user_labels           = local.labels

  conditions {
    display_name = "support_entered"
    condition_matched_log {
      filter = join(" AND ", [
        local.security_log_filter,
        "jsonPayload.message:\"\\\"event\\\": \\\"support_entered\\\"\"",
      ])
    }
  }

  alert_strategy {
    notification_rate_limit {
      period = "86400s"
    }
    auto_close = "86400s"
  }

  documentation {
    mime_type = "text/markdown"
    content   = "The platform administrator opened a customer workspace; at most one mail a day. Confirm the visits were planned: the console's Support visits lists each one and its reason."
  }
}

# SetIamPolicy also carries changes of the project's owners and of its audit configuration.
resource "google_logging_metric" "access_changes" {
  name = "${var.name}-access-changes"

  filter = join(" AND ", [
    "logName=\"projects/${var.project_id}/logs/cloudaudit.googleapis.com%2Factivity\"",
    "protoPayload.serviceName=~\"^(cloudresourcemanager|iam)[.]googleapis[.]com$\"",
    "protoPayload.methodName=~\"^(SetIamPolicy|google[.]iam[.]admin[.]v1[.](Create|Update|Delete|Undelete)Role)$\"",
  ])

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }

  depends_on = [google_project_service.required]
}

resource "google_monitoring_alert_policy" "access_changes" {
  display_name          = "${var.name} project access changed"
  combiner              = "OR"
  enabled               = true
  notification_channels = [google_monitoring_notification_channel.operator.name]
  user_labels           = local.labels

  # The window is the named period plus the minute the condition must hold (duration).
  conditions {
    display_name = "An access change within ten minutes"
    condition_threshold {
      filter = join(" AND ", [
        "metric.type=\"logging.googleapis.com/user/${google_logging_metric.access_changes.name}\"",
        "resource.type=\"global\"",
      ])
      comparison              = "COMPARISON_GT"
      threshold_value         = 0
      duration                = "60s"
      evaluation_missing_data = "EVALUATION_MISSING_DATA_INACTIVE"

      aggregations {
        alignment_period     = "660s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  alert_strategy {
    auto_close = "3660s"
  }

  documentation {
    mime_type = "text/markdown"
    content   = "The project's IAM policy (members, owners or audit configuration) or one of its custom roles changed. A change made by a reviewed Terraform apply is expected; look into any other. What to check first and how to recover: the Project access changed row under Other alerts in DEPLOYMENT.md."
  }
}
