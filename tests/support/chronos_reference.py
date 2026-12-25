"""Writes tests/fixtures/chronos_answers.json: the answers of the authors' own code.

    uv run --no-project --python 3.14 --with chronos-forecasting==3.0.0 --with torch==2.16.0 \
      python -m tests.support.chronos_reference
"""

import json
from pathlib import Path

import numpy as np
import torch  # type: ignore[import-not-found]
from chronos.chronos3.config import Chronos3Config  # type: ignore[import-not-found]
from chronos.chronos3.model import Chronos3Model  # type: ignore[import-not-found]

from tests.support import chronos_model

ANSWERS = Path(__file__).resolve().parents[1] / "fixtures" / "chronos_answers.json"
# As in the published model's config.json.
QUANTILES = [0.001, 0.005, *(round(level / 100, 2) for level in range(1, 100)), 0.995, 0.999]
MEDIAN = QUANTILES.index(0.5)
# Used only with a text or for other quantiles.
UNREAD = ("text.projector.", "text.tags.")


def build() -> Chronos3Model:
    model = Chronos3Model(
        Chronos3Config(
            d_model=chronos_model.MODEL,
            d_kv=chronos_model.MODEL // chronos_model.HEADS,
            d_ff=chronos_model.HIDDEN,
            num_layers=chronos_model.LAYERS,
            num_heads=chronos_model.HEADS,
            chronos_config={
                "context_length": 32768,
                "input_patch_size": chronos_model.PATCH_HOURS,
                "input_patch_stride": chronos_model.PATCH_HOURS,
                "output_patch_size": chronos_model.PATCH_HOURS,
                "max_output_patches": 64,
                "quantiles": QUANTILES,
                "time_encoding_scale": 8192,
                "use_arcsinh": True,
                "use_reg_token": True,
            },
            text_config={
                "embed_dim": 1024,
                "embedding_model_id": "Qwen/Qwen3-Embedding-0.6B",
                "max_position_row_tokens": 7,
                "max_series_tokens": 41,
                "num_row_tags": 11,
                "scale_hint_distance": 10.0,
                "text_version": 1,
            },
        )
    ).eval()
    held = chronos_model.tensors()
    state = {}
    for name, numbers in held.items():
        if name.endswith("#scale"):
            continue
        full = numbers.astype(np.float32)
        if (factors := held.get(f"{name}#scale")) is not None:
            full *= factors.astype(np.float32)[:, None]
        if name.startswith(("output_patch_embedding.output", "output_patch_embedding.residual")):
            every = np.zeros((len(QUANTILES), *full.shape), np.float32)
            every[MEDIAN] = full
            full = every.reshape(-1, *full.shape[1:])
        state[name] = torch.from_numpy(full)
    missing, unexpected = model.load_state_dict(state, strict=False)
    if unexpected or not all(name.startswith(UNREAD) for name in missing):
        raise SystemExit(f"another build: {missing}, {unexpected}")
    return model


def main() -> None:
    model = build()
    answers = {}
    for name, series in chronos_model.cases().items():
        numbers = torch.from_numpy(series)
        with torch.inference_mode():
            said = model(
                context=numbers[:, : -chronos_model.AHEAD],
                future_covariates=numbers[:, -chronos_model.AHEAD :],
                group_ids=torch.zeros(len(series), dtype=torch.long),
                num_output_patches=chronos_model.AHEAD // chronos_model.PATCH_HOURS,
            )
        answers[name] = [round(float(x), 7) for x in said.quantile_preds[0, MEDIAN]]
    ANSWERS.write_text(json.dumps(answers, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
