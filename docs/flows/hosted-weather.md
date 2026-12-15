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

## Which weather is held
- Validate the site and derive its zone at six decimal places. Round that location to hundredths for
  the request point. Both steps round ties away from zero and discard the sign of zero.
- Reuse requires the same request point, access mode and versioned contract. The contract covers the
  product, model and applicable domains, endpoint, initialisation or lead, UTC interval, variables,
  units and time conventions, cell selection, elevation treatment and processing generation. Nearby
  sites and matching returned cells alone confer no access. A multi-domain response carries no claim
  about the domain of individual hours.
- Immutable runs keep their numerical digests. Separate immutable evidence binds the returned cell,
  height, receipt and contract to that digest. The first compatible run by availability then ID in the configured mode
  supplies protected altitude evidence only with valid metadata and a usable daylight hour
  (any usable hour in polar night).
- Request start, receipt and availability are distinct. After commit, a reader observes the evidence,
  then records availability no earlier than receipt. Dispatch recovers missing publications.
  An unpublished or later answer prevents a duplicate purchase but cannot qualify at the cutoff.
  Existing runs retain their recorded requests, original compatibility and historical request times.
- Per-variable bit masks record finite values. For each named run and required local day, choose
  the newest available version covering every daylight hour with all three radiation components
  and temperature. Never join parts of two versions to complete a day. Zero counts and wind is optional.
  Repairs use the request point and returned height. Forecasts use the actual site and altitude,
  keeping any additional gaps. Fixed leads retain their partial hours in private history.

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
- A midnight run published after the morning decision serves later days. Its permanent gap at
  sunrise on the initialization day cannot lower readiness. A fixed window ends before the next UTC day.
- Each call is reserved against the load and UTC-month limits before it is sent and keeps its charge if it
  fails. The month limit in `src/pyracast/hosted_weather/models.py` leaves a fifth of the subscription for
  live work.
- An empty answer is not final: a young run is tried again once a grace period after its expected publication
  has passed (`src/pyracast/method_forecasts/weather_history_delivery.py`), other keys later.
- Repeated first-time no-data answers for one plant raise an operator alarm and slow it to trial calls until
  usable daylight radiation and temperature arrive. An access refusal stops all history until a platform administrator chooses Retry.

- A valid response with missing daylight inputs can be stored without counting as ready. Empty,
  all-null and wind-only responses cannot clear a no-data alarm. Permanent gaps never count as
  ready. The administrator sees partial data when buying ends with gaps. Occupied fixed slots are final, including incompatible
  slots. A stored, settled named run without usable daylight data can be retried only on its
  contract’s recorded recheck schedule. Young runs can recover fillable gaps on uncovered days.
  Invalid returned metadata cannot trigger a purchase by itself. A recorded deferral or recheck
  can still come due, and a later valid version can cover the day.
