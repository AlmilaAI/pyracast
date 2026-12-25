import json
import re
from pathlib import Path

import numpy as np
import pytest

from pyracast.chronos.network import median_ahead
from pyracast.chronos.weights import Weights, WeightsError
from tests.support import chronos_model

ANSWERS = json.loads(
    (Path(__file__).parent / "fixtures" / "chronos_answers.json").read_text(encoding="utf-8")
)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return chronos_model.write(tmp_path / "tiny.st", chronos_model.tensors())


@pytest.mark.parametrize("name", chronos_model.cases())
def test_the_answer_is_that_of_the_authors_own_code(name: str, path: Path) -> None:
    answer = median_ahead(Weights(path), chronos_model.cases()[name])

    assert answer.dtype == np.float32
    assert answer == pytest.approx(np.array(ANSWERS[name]), abs=1e-5)


def test_every_case_has_an_answer_of_its_own() -> None:
    assert set(ANSWERS) == set(chronos_model.cases())
    assert len({tuple(answer) for answer in ANSWERS.values()}) == len(ANSWERS)


@pytest.mark.parametrize(
    ("kept", "message"),
    [
        pytest.param(0, "shorter than its head", id="empty"),
        pytest.param(1000, "shorter than its head", id="within-the-head"),
        pytest.param(-1, "another length than its head says", id="last-byte-missing"),
    ],
)
def test_a_shortened_file_is_refused(kept: int, message: str, path: Path) -> None:
    path.write_bytes(path.read_bytes()[:kept])

    with pytest.raises(WeightsError, match=message):
        Weights(path)


def test_an_absent_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(WeightsError, match="FileNotFoundError"):
        Weights(tmp_path / "none.st")


def test_a_file_of_another_type_shape_or_build_is_refused(path: Path) -> None:
    held = chronos_model.tensors()
    chronos_model.write(path, {**held, "shared.weight": held["shared.weight"].astype("<f8")})
    with pytest.raises(WeightsError, match="KeyError: 'F64'"):
        Weights(path)

    chronos_model.write(path, held)
    path.write_bytes(path.read_bytes().replace(b'"shape": [1, 128]', b'"shape": [1, 127]'))
    with pytest.raises(WeightsError, match=r"text\.sentinel\.weight has another length"):
        Weights(path)

    del held["frame.mlp.hidden_layer.bias"]
    chronos_model.write(path, held)
    with pytest.raises(WeightsError, match=r"no frame\.mlp\.hidden_layer\.bias"):
        median_ahead(Weights(path), chronos_model.series())


@pytest.mark.parametrize("name", ["1.series_rope.signal", "2.mlp.wo.weight"])
def test_a_file_whose_last_layer_is_incomplete_is_refused(name: str, path: Path) -> None:
    held = chronos_model.tensors()
    name = f"encoder.block.{chronos_model.LAYERS - 1}.layer.{name}"
    held[f"{name}?"] = held.pop(name)
    chronos_model.write(path, held)

    with pytest.raises(WeightsError, match=f"no {re.escape(name)}"):
        median_ahead(Weights(path), chronos_model.series())
