from dataclasses import replace

import pytest
from django.urls import reverse
from django.utils.translation import override

from pyracast.background.broker import QueueState
from pyracast.orchestration.delivery_health import (
    CHECKS,
    BrokerState,
    HealthReport,
    PhaseState,
)
from pyracast.orchestration.models import DispatcherPhase
from pyracast.platform_admin.health import (
    MACHINERY,
    PRESENTATION,
    ConsolePlacement,
    HealthCategory,
    internal_checks,
    operations_diagnostics,
    operations_history,
    placement_of,
    presented,
    summarize_health,
)
from tests.support.delivery_health import NOW

COUNTERS: list[tuple[str, HealthCategory, ConsolePlacement, str]] = [
    ("meter_identity_contradictions", "action", "warning", "plants"),
    ("invalid_reminder_recipients", "action", "warning", "plants"),
    ("tomorrow_missing", "action", "warning", "plants"),
    ("forecasts_stopped", "action", "warning", "plants"),
    ("first_forecast_missing", "action", "warning", "plants"),
    ("forecast_version_failed", "action", "warning", "plants"),
    ("past_difference", "action", "warning", "all_plants"),
    ("forecast_version_broken", "action", "warning", "plants"),
    ("regular_mail_not_planned", "action", "warning", "plants"),
    ("full_stops_not_checked", "action", "warning", "plants"),
    ("meter_days_missing", "action", "warning", "plants"),
    ("production_above_power", "review", "warning", "plants"),
    ("morning_weather_late", "review", "history", "plants"),
    ("weather_unreadable", "review", "history", "plants"),
    ("weather_model_silent", "review", "diagnostic", "plants"),
    ("weather_grid_cell_changed", "review", "warning", "grid"),
    ("market_response_changed", "action", "warning", "plants"),
    ("open_market_incidents", "action", "warning", "market"),
    ("paused_market_incidents", "review", "passive", "market"),
    ("overdue_market_acquisitions", "delay", "diagnostic", "market"),
    ("interrupted_market_acquisitions", "action", "detail", "market"),
    ("missing_market_prices", "action", "warning", "market"),
    ("dollar_rate_unread", "action", "warning", "market_rates"),
    ("official_schedule_incidents", "action", "warning", "official_schedules"),
    ("final_plan_incidents", "action", "warning", "official_schedules"),
    ("stopped_official_schedule_incidents", "review", "passive", "official_schedules"),
    ("official_schedule_capacity_refused", "action", "warning", "plants"),
    ("overdue_method_jobs", "action", "warning", "plants"),
    ("interrupted_method_jobs", "action", "detail", "plants"),
    ("failed_method_jobs", "action", "warning", "plants"),
    ("overdue_notifications", "action", "warning", "deliveries"),
    ("failed_notifications", "review", "history", "deliveries"),
    ("missed_notifications", "review", "history", "deliveries"),
    ("mail_authentication_failures", "review", "diagnostic", "deliveries"),
    ("paused_notifications", "review", "history", "deliveries"),
    ("unavailable_forecasts", "review", "history", "deliveries"),
    ("partial_forecasts", "review", "history", "deliveries"),
    ("unchecked_outage_notifications", "action", "warning", "deliveries"),
    ("overdue_outbound_mail", "action", "warning", "mail"),
    ("failed_outbound_mail", "review", "history", "mail"),
    ("uncertain_outbound_mail", "review", "history", "uncertain_mail"),
    ("overdue_metering", "delay", "diagnostic", "metering"),
    ("interrupted_metering", "action", "detail", "metering"),
    ("failed_metering", "review", "warning", "metering"),
    ("overdue_production_imports", "delay", "diagnostic", "production_imports"),
    ("interrupted_production_imports", "action", "detail", "production_imports"),
    ("failed_production_imports", "review", "history", "production_imports"),
    ("weather_centre_silent", "action", "warning", "weather_sources"),
    ("older_weather_unread", "action", "warning", "weather_sources"),
    ("overdue_forecast_updates", "action", "warning", "plants"),
    ("failed_forecast_updates", "action", "warning", "plants"),
]


def healthy_report(**counts: int) -> HealthReport:
    return HealthReport(
        checked_at=NOW,
        phases=tuple(
            PhaseState(phase, NOW, NOW, "", None, None, healthy=True) for phase in DispatcherPhase
        ),
        counts={
            **{item.key: 0 for item in CHECKS},
            "saved_forecast_notifications": 9,
            **counts,
        },
    )


@pytest.mark.parametrize(("key", "category", "placement", "target"), COUNTERS)
def test_each_health_reason_has_its_count_guidance_and_filtered_destination(
    key: str, category: HealthCategory, placement: ConsolePlacement, target: str
) -> None:
    report = healthy_report(**{key: 3})
    assert placement_of(key) == placement
    with override("en"):
        summary = summarize_health(report)
        diagnostics = operations_diagnostics(report)
        history = operations_history(report)
        if placement == "warning":
            assert len(summary.checks) == 1
            check = summary.checks[0]
            assert summary.tone == ("attention" if category == "action" else category)
        else:
            assert summary.checks == ()
            assert summary.tone == "healthy"
            if placement == "diagnostic":
                assert len(diagnostics) == 1
                check = diagnostics[0]
            elif placement == "history":
                assert len(history) == 1
                check = history[0]
            else:
                assert diagnostics == ()
                assert history == ()
                check = presented(key, 3)
    assert (check.key, check.count, check.category) == (key, 3, category)
    assert check.label
    assert check.help
    assert check.action_label
    if target == "plants":
        assert check.action_url == f"{reverse('admin:workspace_plants')}?issue={key}"
    elif target == "all_plants":
        assert check.action_url == reverse("admin:workspace_plants")
    elif target == "market":
        assert check.action_url == reverse("admin:workspace_market_collection")
    elif target == "market_rates":
        assert check.action_url == reverse("admin:workspace_market_rules")
    elif target == "grid":
        assert check.action_url == reverse("admin:workspace_weather_grid")
    elif target == "weather_sources":
        assert check.action_url == f"{reverse('admin:workspace_settings')}#weather-sources"
    elif target == "mail":
        assert check.action_url == reverse("admin:notifications_outboundmail_changelist")
    elif target == "uncertain_mail":
        assert check.action_url == (
            f"{reverse('admin:notifications_outboundmail_changelist')}?status__exact=uncertain"
        )
    else:
        assert check.action_url == (
            f"{reverse('admin:workspace_operations')}?issue={key}#{target}-title"
        )


@pytest.mark.parametrize(
    ("language", "label", "help_text", "action"),
    [
        (
            "en",
            "EPİAŞ data could not be read",
            "EPİAŞ answered with values that could not be used, so these days are missing. "
            "Check the plant's capacity.",
            "Review production collection",
        ),
        (
            "tr",
            "EPİAŞ verisi okunamad\u0131",
            "EPİAŞ kullan\u0131lamayan değerlerle yan\u0131t verdi; "
            "bu günler eksik. Santralin gücünü "
            "kontrol edin.",
            "EPİAŞ kay\u0131tlar\u0131n\u0131 aç",
        ),
    ],
)
def test_a_changed_market_response_is_named_with_its_action_in_both_languages(
    language: str, label: str, help_text: str, action: str
) -> None:
    with override(language):
        [shown] = summarize_health(healthy_report(market_response_changed=1)).checks
    assert (shown.key, shown.count, shown.category) == ("market_response_changed", 1, "action")
    assert (shown.label, shown.help, shown.action_label) == (label, help_text, action)
    assert shown.action_url == f"{reverse('admin:workspace_plants')}?issue=market_response_changed"


def test_healthy_summary_has_no_attention_reasons_and_keeps_the_check_time() -> None:
    with override("en"):
        summary = summarize_health(healthy_report())
    assert summary.title == "Healthy"
    assert summary.tone == "healthy"
    assert summary.checks == ()
    assert summary.checked_at == NOW


def test_dispatcher_reason_names_affected_phases_and_links_to_their_status() -> None:
    report = healthy_report()
    report = replace(
        report,
        phases=tuple(
            replace(state, healthy=state.phase not in {"notifications", "metering"})
            for state in report.phases
        ),
    )
    with override("en"):
        summary = summarize_health(report)
    assert summary.tone == "attention"
    assert len(summary.checks) == 1
    check = summary.checks[0]
    assert (check.key, check.count, check.category) == ("dispatch", 2, "action")
    assert check.help == "Scheduled work has stopped running. (Notifications, Metering)"
    assert check.action_url == f"{reverse('admin:workspace_operations')}#dispatch-title"


@pytest.mark.parametrize(
    ("raised", "shown", "tone", "title"),
    [
        (
            ("failed_metering", "partial_forecasts"),
            ("failed_metering",),
            "review",
            "Outcomes need review",
        ),
        (
            ("failed_metering", "steps_waiting_for_platform_admin"),
            ("failed_metering", "steps_waiting_for_platform_admin"),
            "waiting",
            "Work is waiting for you",
        ),
        (
            ("failed_metering", "overdue_notifications", "partial_forecasts"),
            ("failed_metering", "overdue_notifications"),
            "attention",
            "Action needed",
        ),
    ],
)
def test_summary_prioritizes_current_action_without_hiding_other_reasons(
    raised: tuple[str, ...], shown: tuple[str, ...], tone: str, title: str
) -> None:
    report = healthy_report(**dict.fromkeys(raised, 1))
    with override("en"):
        summary = summarize_health(report)
    assert summary.tone == tone
    assert summary.title == title
    assert {check.key for check in summary.checks} == set(shown)
    assert all(check.count == 1 for check in summary.checks)
    assert report.healthy is False


def test_prepared_notification_reason_does_not_claim_the_message_was_sent() -> None:
    with override("en"):
        check = operations_history(healthy_report(partial_forecasts=1))[0]
    assert check.label == "Forecast emails with missing hours"


@pytest.mark.parametrize(
    ("language", "counts", "categories", "tone", "title"),
    [
        (
            "en",
            {"weather_grid_cell_changed": 1, "steps_waiting_for_platform_admin": 2},
            ["waiting", "review"],
            "waiting",
            "Work is waiting for you",
        ),
        (
            "tr",
            {"weather_grid_cell_changed": 1, "steps_waiting_for_platform_admin": 2},
            ["waiting", "review"],
            "waiting",
            "Sizi bekleyen i\u015f var",
        ),
        (
            "en",
            {
                "weather_grid_cell_changed": 1,
                "steps_waiting_for_platform_admin": 1,
                "failed_method_jobs": 1,
            },
            ["action", "waiting", "review"],
            "attention",
            "Action needed",
        ),
        (
            "tr",
            {"steps_waiting_for_platform_admin": 1, "failed_method_jobs": 1},
            ["action", "waiting"],
            "attention",
            "\u0130\u015flem gerekiyor",
        ),
    ],
)
def test_waiting_work_ranks_between_an_action_and_a_review(
    language: str, counts: dict[str, int], categories: list[str], tone: str, title: str
) -> None:
    with override(language):
        summary = summarize_health(healthy_report(**counts))

    assert [check.category for check in summary.checks] == categories
    assert (summary.tone, summary.title) == (tone, title)


def test_summary_orders_action_then_waiting_then_review_in_presentation_order() -> None:
    summary = summarize_health(
        healthy_report(
            tomorrow_missing=1,
            morning_weather_late=1,
            weather_unreadable=1,
            weather_grid_cell_changed=1,
            overdue_market_acquisitions=1,
            overdue_notifications=1,
            plants_not_forecast_yet=1,
        )
    )

    assert [check.key for check in summary.checks] == [
        "tomorrow_missing",
        "overdue_notifications",
        "plants_not_forecast_yet",
        "weather_grid_cell_changed",
    ]


@pytest.mark.parametrize(
    ("language", "label", "help_text"),
    [
        (
            "en",
            "Background work is not picked up",
            "Forecasts or emails are waiting and nothing works on them.",
        ),
        (
            "tr",
            "Arka plan işleri ele al\u0131nm\u0131yor",
            "Tahminler veya e-postalar bekliyor, üzerlerinde çal\u0131şan yok.",
        ),
    ],
)
def test_queues_holding_messages_without_a_consumer_raise_one_row(
    language: str, label: str, help_text: str
) -> None:
    report = replace(
        healthy_report(),
        broker=BrokerState(
            True,
            (
                QueueState("default", 4, 1, 0),
                QueueState("method", 2, 0, 0),
                QueueState("collection", 0, 0, 3),
                QueueState("outages", 1, 0, 0),
            ),
        ),
    )
    with override(language):
        summary = summarize_health(report)
        history = operations_history(report)

    assert report.healthy is False
    (check,) = summary.checks
    (dead,) = history
    assert (dead.key, dead.count, dead.category) == ("dead_letters", 3, "review")
    assert (check.key, check.count, check.category) == ("unconsumed_queues", 2, "action")
    assert (check.label, check.help) == (label, help_text)
    assert check.action_url == f"{reverse('admin:workspace_operations')}#queues-title"
    assert summary.tone == "attention"


def test_a_customers_refused_epias_answer_is_not_told_as_our_own_plants_fault() -> None:
    report = replace(
        healthy_report(market_response_changed=1),
        silent_counts={"open_market_incidents": 1},
    )
    with override("en"):
        [shown] = summarize_health(report).checks
    assert (shown.key, shown.category) == ("open_market_incidents", "action")
    assert "nobody outside Pyracast" not in shown.help
    assert shown.action_url.endswith("?issue=market_response_changed")


def test_every_presentation_and_machinery_item_has_an_explicit_console_placement() -> None:
    for key in (*PRESENTATION, *MACHINERY):
        assert placement_of(key) in {"warning", "diagnostic", "history", "passive", "detail"}
    report = replace(
        healthy_report(),
        internal_counts={
            "overdue_method_jobs": 2,
            "saved_forecast_notifications": 4,
        },
    )
    assert [(item.key, item.count) for item in internal_checks(report)] == [
        ("overdue_method_jobs", 2)
    ]
    assert operations_diagnostics(report) == ()
    assert operations_history(report) == ()
