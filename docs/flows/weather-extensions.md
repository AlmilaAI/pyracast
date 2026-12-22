# Earlier weather

## Authority

- In an ordinary workspace, an approved plant with a supported layout can add earlier local
  days at an existing [weather point](hosted-weather.md). Correcting an internal plant's start
  never authorizes purchases. Use the latest valid recorded start at the plant's current site
  (every move, even within one cell, needs a new record), bounded by production and dated
  capacity. Without a record, count back 365 days from the later of
  creation and approval. Readings, imports, incidents and subscriptions confer no authority.
- Approval, corrected facts and a rotating discovery pass every ten minutes check
  eligibility. Exclude the day of a move and hold ambiguous dates. A former site without a feed waits for ordinary opening.
  A failed discovery rolls back and defers that plant while ordinary collection continues.
- Approval and move previews lock the point while checking for increased exposure. Each
  purchase checks shared limits and archive floors under lock at reservation and before send.
- A point retains the union of admitted half-open intervals through departure, purge and
  contract changes. The union has no consumer identity. Opening, initial completion, forward
  publication and ordinary readiness keep their own boundaries.

## Purchases and recovery

- Expand each interval separately to intersecting UTC days and published named runs with
  up to two days of lookback. Deduplicate overlapping work. Remove ordinary coverage and
  credit compatible observations even below a purchase floor. A fixed slot cannot be replaced.
  Settings shows points waiting only for archive verification as information. Recording the
  floor wakes the affected work. Waiting days remain incomplete.
- Earlier calls use lifetime entry room after ordinary entry. Rechecks use remaining point
  repair room. Both protect ordinary entry, forward publications and fundable repairs across
  points before spending shared monthly room. Work can wait through rollover. A lifetime
  shortfall needs a settings decision. The estimate assumes paced turns, competing points,
  morning windows and month-end guards. Uncertain capacity gives no completion date.
- Request errors, transient failures and trials affect earlier work separately. Access refusal
  and rate limits remain shared. Retry only the displayed stop generation. Failed days stay
  visible until usable evidence or a final gap settles them. An armed timeout remains charged.
- Adding weather leaves issued inputs, forecasts and mail intact. Only later eligible cutoffs
  can use it. Acquisition alone requests no retrospective replacement.

## Verify before enabling fixed purchases

1. On a copy, run the ordinary cutover rehearsal and
   `inventory_earlier_weather --username USER`. The read-only inventory lists internal plants
   with inactive demand, counts potential daylight pairs and deduplicates point costs. Save
   its output and pass it back with `--compare-before FILE` to measure changes after acquisition.
2. Run `evaluate_earlier_weather --username USER --plant-id ID` offline. Compare day-ahead
   issues from 4 April through 13 December 2026 against archived fixed history on simulated
   turns. Require 60 paired days spanning spring, summer and autumn, including 20 with changed
   training. Check full and changed samples for no higher daylight hourly or daily absolute
   error, no lower coverage and no more misses, refusals or fallbacks. Absolute bias may not
   exceed the larger of baseline bias and 0.5 percent of capacity. A hold exits with code 2.
   Keep purchases disabled pending a release decision. Use `--prospective-slot TIMESTAMP`
   to compare additional inputs, paired hours, figures, refusals and both mail translations.
   The report shows raw message equality and repeats the comparison with the workbook creation,
   modification and ZIP timestamps set to the slot in both arms.
3. Named coverage starts on 2 April 2026. Fixed coverage starts unverified. Only after release
   clearance and verification of continuous coverage for each product, record
   `record_weather_archive_floor --username USER --model MODEL --kind fixed_24h --floor-utc YYYY-MM-DD --evidence-kind archive_audit --evidence-reference REFERENCE --expected-revision N`.
   A provider specification can also establish coverage. The revision protects concurrent
   updates. The audit entry preserves the reference.
