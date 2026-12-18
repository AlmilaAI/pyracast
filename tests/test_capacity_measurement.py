import pytest


@pytest.mark.django_db(transaction=True)
def test_capacity_harness_measures_service_and_mail_independently() -> None:
    from scripts.measure_capacity import measure

    report = measure(
        profile="all", workspaces=3, plants=2, threads=1, provider_ms=0, smtp_ms=0, cooldown_ms=0
    )
    assert set(report) == {"service", "mail"}
    for lane in report.values():
        assert lane["concurrency"] == 1
        assert lane["ordinary"] > 0
        assert lane["internal"] > 0
        assert lane["latency_ms"]["p95"] <= lane["latency_ms"]["max"]
        assert lane["saturation_per_minute"] >= 0
    assert report["service"]["workspace_fairness"] == report["service"]["point_fairness"] == 1
    assert set(report["mail"]["per_minute"]) == {"security", "notice", "forecast", "internal"}
