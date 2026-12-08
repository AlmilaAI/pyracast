# Past-day forecast estimates

A platform administrator can have `src/pyracast/method_forecasts/` estimate the days before a plant's first
live forecast.

- An estimate uses the morning reference of the day before its target and only data stored when the request
  was made; it never calls a provider.
- Estimates start where the weather archive and training history allow and end before the first live issue
  day (`src/pyracast/method_forecasts/retrospective.py`); a plant has one open request at most.
- Units run in the shared background slot ([background-processing.md](background-processing.md));
  yielding to live work spends no attempt, and a location change during a unit stores nothing and makes it
  due again.
- Customers see estimates only in the Forecast view's Automatic read and in Comparison, never in email.
