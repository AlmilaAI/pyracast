# A fault from its beginning to its end

- The watchdog's [report](delivery-health-check.md) (`check_delivery_health --record`) keeps one `HealthFault`
  for each fault and plant (`src/pyracast/orchestration/standing_faults.py`); a page never writes one. It ends
  when a report that could read the check no longer sees it: a failed report ends nothing, a broker that does
  not answer leaves the queue faults open, a restore hold `regular_mail_not_planned`. An email that went wrong
  is an event: one row for each email, told once.
- `Check.told` says what is mailed: both ends, the beginning only, or nothing. Mailed is what the operator must
  act on now or what may cost a customer an email or a forecast; beyond that only a customer's plant that stays
  affected for more than a day with no other mailed fault telling it. The rest stands in the console. A forecast
  version that failed plant after plant is mailed without an end, since it clears once the version works anywhere.
- A beginning is mailed after 20 minutes, longer than any heal, release or catch-up needs, or at the third
  appearance within a day; an event at once. Further plants of the same fault are gathered for an hour and told
  even when theirs is over by then. An end is mailed once no plant of that fault has had it for 20 minutes.
- A notice keeps its number until the log took its line and the watchdog acknowledged it
  (`fault_notice_sent`), so a refused line comes again and the cloud mails a number once. Only one beginning
  and one end wait at a time, for the cloud drops the third new mail of a minute; an end that waits is
  withdrawn when its fault is back.
- The mail names no plant, since it passes through the cloud log; it links the console, which does.
- A condition must not read a field that a retry moves, such as `available_at` of a tried job alone.
