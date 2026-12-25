import numpy as np
import pytest

from pyracast.forecast_method.blend import blend_members
from pyracast.forecast_method.contract import ChainMatrices, Member
from tests.support.open_blend import sub_steps


def test_equal_blend_uses_whole_rows_and_caps_each_member_before_averaging() -> None:
    icon = sub_steps(np.array([100.0, 100, 100, np.nan]))
    ifs = sub_steps(np.array([20.0, 20, 20, np.nan]))
    aifs = sub_steps(np.array([60.0, 60, np.nan, np.nan]))
    clear = sub_steps(np.array([20.0, 20, 20, 20]))
    icon_clear = clear.copy()
    icon_clear[2, 0] = np.nan
    aifs[1, 0] = np.nan
    chains = {
        Member.ICON_GLOBAL: ChainMatrices(icon, icon_clear),
        Member.IFS025: ChainMatrices(ifs, clear),
        Member.AIFS025: ChainMatrices(aifs, clear),
    }
    levels = {
        Member.ICON_GLOBAL: np.array([1.0, 1.2]),
        Member.IFS025: np.array([0.5, 0.5]),
        Member.AIFS025: np.array([1.5, 1.0]),
    }
    result = blend_members(chains, levels, np.array([0, 1, 1, 1]), np.full(4, 70.0))

    np.testing.assert_allclose(
        result.power_mw, sub_steps(np.array([200 / 3, 65.0, np.nan, np.nan]))
    )
    np.testing.assert_allclose(result.clear_mw, sub_steps(np.array([20.0, 17.0, np.nan, np.nan])))
    np.testing.assert_allclose(result.hard_mw, [(70 + 10 + 70) / 3, 40, np.nan, np.nan])
    assert result.spread_mw[0] == pytest.approx(np.std([100.0, 10, 90]))
    assert result.spread_mw[1] == pytest.approx(55)
    assert result.spread_mw[2] == pytest.approx(55)
    assert np.isnan(result.spread_mw[3])
# Run once beside this change.
