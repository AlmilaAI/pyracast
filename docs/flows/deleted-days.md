# Deleted past days

How a platform administrator deletes a plant's calculated estimates or live forecasts of chosen
past days, and why those days stay empty.

## Where

- `src/pyracast/method_forecasts/forecast_deletion.py` — both acts, what they leave out and what
  they record; `src/pyracast/platform_admin/forecast_deletion.py` — their console pages.
- `src/pyracast/method_forecasts/deleted_days.py` — which days a deletion holds empty.
- `src/pyracast/deletion_record.py` — the record that outlives everything deleted.

## How it works

1. **Model forecasts** (calculated estimates): one confirmation after a count of the days that
   stay empty and of those whose readers are then shown a live forecast, by the readers' own rule
   (`judged_by`). Live and shadow rows stay.
2. **Live forecasts:** the plant's name, who asked and a passkey confirmation that serves this
   one deletion (`final_act`). A day keeps its live forecast while an estimate stands beside it,
   while a filed plan was copied from it or while an email that names it is open. Sent emails
   stay and lose the link.
3. **A deletion is a finished request** that calculated nothing: one unit a day, reason `deleted`
   or `live_deleted`. The newest unit of a day decides: a deletion holds the day, and only a run
   for the days themselves ("Only certain days") puts a newer one on top. Planning, renewals,
   "Calculate missing days" and weather withdrawals pass held days by.

## Must hold

- **Nothing unseen goes:** a press names what its page showed (`seen`). Other days, another
  plant name, a second press or an open calculation delete nothing, asked under the plant's lock,
  so no calculation ends across a deletion. A plant or workspace in the bin loses no days.
- **No figure improves by a deletion:** readers call the days missing, a month that had live
  forecasts never counts as recalculated (`first_deleted_live_day`), and the record keeps the
  days, absolute error and output of the deleted live forecasts (`live_score`), read under the
  plant's lock.
- **No figure for a firm from a record with a deleted day:** one day since the first of the twelve
  closed months is enough (`deleted_from_the_record`), and no older month stands in. The outreach
  comparison then offers no period, a sales pack and a customer proof are refused, and the console
  says why. A day counts as deleted until it is calculated again, a live day for good. A comparison
  stored before a deletion stays unsendable (`lost_a_day`): a draft is refused, a planned mail
  returns to draft. The firm's own Comparison screen names the missing days and goes on.
- **An update of a forecast that is deleted meanwhile** ends its round without a failure and is
  planned again for the days that are left.
