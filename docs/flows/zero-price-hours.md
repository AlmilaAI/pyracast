# Zero-price hours

A licensed plant may prefer to stand still when tomorrow's price is zero. The person who files its
plan by 15:30 decides; Pyracast shows the facts once and records the answer as a planned outage.

## When there is a question

- Every price of tomorrow is there, at least `HOURS_WORTH_ASKING` hours are at price zero, and the
  forecast has the plant producing in each of them (`standing.produced`, the meter's own rule).
- The plant is licensed for tomorrow and in the Turkish market. Hours an existing outage already
  covers do not count, and an outage for the price planned or proposed in any of them is the answer.
- The question is derived on every read and never stored. Doing nothing changes no forecast.

## Who sees it

- The Forecast page shows the hours until the plan is due, to people who can plan or propose an
  outage. Its link names the day and opens the outage form with the hours filled in; the saved
  outage is the only record.
- The forecast email's recipients get one email, never a reminder and never after 15:00.
  Its outbox rows record who was asked, so a correction or retry does not ask them again; the
  content is composed at sending. A question that no longer holds ends unsent and may return.
- An updated forecast email due within its quiet period asks its own recipients instead, and the
  question in it is checked again when it leaves. The regular email never asks, however late it
  goes out.
- After a restore from an archive that may predate the email, nobody is asked that day.
