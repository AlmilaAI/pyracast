# Zero-price hours

Asking market-paid Turkish solar plants whether to stand down during tomorrow's zero-price
hours before the daily plan deadline ([MARKET.md](../MARKET.md)).

## Where

- `src/pyracast/change_requests/zero_price_hours.py` — `zero_price_hours()` eligibility and
  derived question calculation.
- `src/pyracast/notifications/zero_price_schedule.py`, `zero_price_question.py` — one-shot
  email scheduling and composition at send time.

## How it works

1. `zero_price_hours()` derives the question on every read (never stored) when all of
   tomorrow's Turkish day-ahead prices exist, the plant has a valid licensed regime row where
   `paid_market_price` is not `False` (fixed-price YEKA/YEKDEM schemes — including those with
   an unknown end date — suppress indefinitely; see [MARKET.md](../MARKET.md) and
   [plant-details.md](plant-details.md)), and under the active outage scenario the plant has a
   computable day total and at least `HOURS_WORTH_ASKING` uncovered zero-price hours forecast
   to produce (`standing.produced`).
2. The Forecast screen shows the question until the plan deadline to users who can plan or
   propose an outage, linking directly to the pre-filled outage form. Saving or proposing a
   price-stop outage in any of those hours answers the question; doing nothing changes no
   forecast.
3. Forecast-email recipients receive at most one email before the afternoon cutoff
   (`zero_price_schedule.py`), composed at send time; an updated forecast email due inside its
   quiet window carries the question instead (rechecked on send). The regular morning email
   never asks.

## Must hold

- **Delivery-off suppression:** `zero_price_hours()` returns `None` whenever forecast delivery
  is off (`not delivery_is_on(plant.region, now)`).
- **Provisional-forecast mail suppression:** email callers (`by_mail=True`) never ask from a
  provisional forecast (`provisional_record_days(...) is not None`), though the web screen
  may show it.
- **No duplicate asks:** outbox rows record who was asked so corrections or retries never
  re-ask them; a question that stops holding ends unsent and may reappear if conditions
  return. After a database restore from an archive that may predate the mail, nobody is asked
  that day.
