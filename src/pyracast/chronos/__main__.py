import io
import os
import resource
import sys
from pathlib import Path

# A sound answer needs under 250 MB. More ends in a MemoryError here, before the kernel looks for a
# process to kill; if it must, it takes this one and not the worker.
_DATA_BYTES = 300 * 1024 * 1024
resource.setrlimit(resource.RLIMIT_DATA, (_DATA_BYTES, _DATA_BYTES))
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
Path("/proc/self/oom_score_adj").write_text("1000")

# Only now: what NumPy takes while it loads counts as well.
import numpy as np  # noqa: E402

from pyracast.chronos.child import NO_WEIGHTS_STATUS  # noqa: E402
from pyracast.chronos.network import median_ahead  # noqa: E402
from pyracast.chronos.weights import Weights, WeightsError  # noqa: E402

series = np.load(io.BytesIO(sys.stdin.buffer.read()))
try:
    answer = median_ahead(Weights(Path(os.environ["PYRACAST_CHRONOS_WEIGHTS"])), series)
except WeightsError as error:
    print(error, file=sys.stderr)
    raise SystemExit(NO_WEIGHTS_STATUS) from None
sys.stdout.buffer.write(answer.astype("<f4").tobytes())
