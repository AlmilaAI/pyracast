# A fault from its beginning to its end

- The watchdog's [report](delivery-health-check.md) (`check_delivery_health --record`) keeps one `HealthFault`
  for each fault and plant (`src/pyracast/orchestration/standing_faults.py`); a page never writes one. It ends
  when a report that could read the check no longer sees it; a report that failed, a broker that does not
  answer or a restore hold ends nothing. An email that went wrong is an event: one row for each email, told once.
- `Check.told` says what is mailed: both ends, the beginning only, or nothing. Only what the operator must act
  on now, or what may cost a customer an email or a forecast, is mailed; the rest stands in the console.
- A beginning is mailed after 20 minutes, longer than any heal, release or catch-up needs, or at the third
  appearance within a day; further plants of the same fault are gathered for an hour. An end is mailed once no
  plant of that fault has had it for 20 minutes.
- A notice keeps its number until the log took its line and the watchdog acknowledged it
  (`fault_notice_sent`), so a refused line comes again and the cloud mails a number once.
- A condition must not read a field that a retry moves, such as `available_at` of a tried job alone.
