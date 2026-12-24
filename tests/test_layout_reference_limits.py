from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from pyracast.epias import EpiasCall, EpiasError
from pyracast.metering import plausibility
from pyracast.plants.capacity import Row
from tests.support.plant_operations import make_provider_plant

pytestmark = pytest.mark.django_db(transaction=True)


def test_plausibility_ceiling_falls_back_on_zero_export(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_provider_plant(monkeypatch)
    cfg = plant.current_configuration
    assert cfg is not None
    monkeypatch.setattr(
        plausibility, "capacity_rows", lambda _cap: (Row(1, date(2025, 10, 23), 0.0, 10.0),)
    )
    call = EpiasCall.REALTIME_GENERATION
    start = datetime(2026, 11, 8, 9, 0, tzinfo=UTC)

    # Small positive export blip (0.01 MWh) on a zero-export 10 MWp plant is accepted.
    plausibility.refuse_implausible_energy(cfg, [(start, Decimal("0.01"))], call)
    # 150 MWh (> 10 * 10 MWp) is still refused as an implausible unit shift.
    with pytest.raises(EpiasError) as refused:
        plausibility.refuse_implausible_energy(cfg, [(start, Decimal("150"))], call)
    assert str(refused.value) == "epias_energy_implausible"
