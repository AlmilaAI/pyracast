# Hosted weather

Open-Meteo is the only weather source: `src/pyracast/openmeteo/` calls it and `src/pyracast/hosted_weather/`
stores runs. Units and missing values are in [IRRADIANCE.md](../IRRADIANCE.md).

## Access and requests
- Outside debug mode a valid `PYRACAST_OPENMETEO_API_KEY` is required; a system check refuses to start
  without it. Only debug without a key uses the free hosts, and paid readers never use runs stored that way.
- Requests follow [ARCHITECTURE.md](../ARCHITECTURE.md#external-providers). The key travels only in the query
  string and is scrubbed from client logs; an answer that echoes it is refused.
- Open-Meteo bills one call per 10 variables and two weeks of hours
  ([pricing](https://open-meteo.com/en/pricing)); the client refuses a heavier request, so callers split it.
- Stored runs are immutable; a refetch adds a version. Runs belong to a grid point, not a plant: plants in one
  cell (`src/pyracast/hosted_weather/points.py`) share them, and a move out of the cell needs new history. A
  cell's earliest-fetched held run supplies a plant's automatic altitude and is protected (`PROTECT`) while
  referenced by `PlantMethodFacts`.

## History loads
- Approving a plant admitted by `pyracast.plants.layout.layout_refusal` in a supported time zone opens a
  history load, which runs in the shared background slot
  ([background-processing.md](background-processing.md)); no weather history is bought for a refused layout.
- A load covers only days of the past year on or after the plant's production start, first capacity day and
  history date, and only days with production evidence: weather nothing can be trained on is not bought. A
  meter day counts once the meter period holds its complete readings, whatever became of the job, or while
  an open job of the current activation is collecting it.
- Open-Meteo's archive refuses named runs before a fixed start, so earlier days use fixed 24-hour leads. The
  start is in `src/pyracast/hosted_weather/plan.py` and also bounds the first past-day estimate.
- Each call is reserved against the load and UTC-month limits before it is sent and keeps its charge if it
  fails. The month limit in `src/pyracast/hosted_weather/models.py` leaves a fifth of the subscription for
  live work.
- An empty answer is not final: a young run is tried again once a grace period after its expected publication
  has passed (`src/pyracast/method_forecasts/weather_history_delivery.py`), other keys later.
- Repeated first-time no-data answers for one plant raise an operator alarm and slow it to trial calls until
  data arrives. An access refusal stops all history until a platform administrator chooses Retry.
