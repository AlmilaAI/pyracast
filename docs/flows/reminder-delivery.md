# Reminder delivery

The dispatcher's `notifications` phase turns each enabled plant reminder schedule into one durable
`NotificationDelivery` per local slot, pinning the region revision, recipients and language, and publishes ready
rows to the `notifications` queue. The mailer worker waits during the plant's morning forecast window, including
its same-day calculation, up to the preparation deadline. If that calculation fails, the mailer
uses the newest eligible earlier issue for today. It then
freezes one rendered message, rechecks authority after opening the mail connection and sends one
message whose To, Cc and Bcc follow the schedule's mode and each recipient's placement, decided at the
transmit marker; the outcome is shown in the plant's "Forecast email history". The mail lists tomorrow
first and today second, each with its figure or the reason it has none (incomplete or missing). The forecast update time appears for a day that has a forecast (for example, `Forecast data: 25 Nov 2026, 16:00 (UTC+3)`). A shared update time appears once. When the times differ, each day carries its own and a blank line separates the days in the text email. The email includes an Excel file. Only when both days have no data at all does it send the same frame
without figures and without a file; a failed preparation sends a plain-text notice instead.

The Excel file (`workbook.py`) is one compact `Forecast` sheet 42 characters wide: columns
9, 9 and 24, or 9, 9, 12 and 12 with the "Without outage (MWh)"
column; no grid lines, no row and column headers, no filter, no frozen rows; cells centred and wrapped,
row heights measured from the wrapped text; printing fits one page wide. On top, full-width rows give
the plant name, the subtitle, a shared or sole forecast update time (a date-time cell whose format carries the label),
the time zone with its offset and the unit. "Daily totals" follow (Date over the first two columns),
then the notes as full-width rows on a neutral fill. "Hourly values" gives each day its own block
after a blank row, with a dark heading row for the date, its own forecast update time when the days differ, a header row (From, To, the value columns)
and the day's rows at full precision.
Days alternate white and a light tint of the header colour (`DDEBEA`), and a day's daily total row
carries the same fill. On a day with a clock change each time cell shows its UTC offset.

## Entry points

- Dispatcher phase `notifications` (after `method`): `src/pyracast/orchestration/management/commands/dispatch.py` -> `orchestration/dispatcher.py` `phases` -> `src/pyracast/notifications/runtime.py` `dispatch_notifications` -> `scheduler.py` `enqueue_due`, `jobs.py` `pending_notification_ids`. Both reminder steps use the cycle cutoff. The phase then publishes outbound account mail using fresh time (flow `email-transport`).
- Actor `send_forecast_reminder` (`orchestration/kinds.py` `REMINDER`, queue `notifications`, `max_retries=0`): `runtime.py` `deliver_notification` -> `jobs.py` `process_notification`. Consumed only by a worker started with `notifications` in `--queues` (`WORKER_QUEUES` exclude it; `deploy/compose.yaml` service `notifications`).
- Preparation and rendering: `preparation.py` `prepare_delivery` and `compose`, `report_data.py` `report_context`, `rendering.py` `render_forecast` (templates `src/pyracast/notifications/templates/notifications/forecast.txt` and `forecast.html`), `presentation.py` `present_report`, `workbook.py` `build_workbook`, `mail.py` `render_message`, `build_message` and `build_unavailable_message`, `reminder_slot.py` (`update_slot`, `method_waiting` and `edition`), `formats.py` (catalogue date formats, `UTC+3` offsets, two-decimal grouped energy, the file name), `links.py` `forecast_day_url`, `reminder_notice.py` (`reminder_headers`, the footer, `forecast_mail`, and `unavailable_text`, the failure notice composed without templates).
- `pyracast preview_forecast_email --username U --plant-id ID --to ADDRESS [--at ISO] [--language en|tr]` uses the same composition as a scheduled send. `--at` defaults to now and accepts an offset-aware timestamp at or before now. Language defaults to the plant's schedule. The preview reports a pending update using the current time and prepares the message immediately as of the earlier of now and the slot's preparation deadline. It sends to the supplied address alone with a `preview` Message-ID, writes no delivery or recipients and prints the forecast kind, the issue ids by date and the subject.
- Transmission: `pyracast.mail.send.send` over `mail.mailers["default"]` (flow `email-transport`); `Message-ID` from the delivery's `message_token`.
- Addressing: `recipients.py` (`workspaces`, one read of people in each claim and transmit transaction, made only when the list needs it: `reads_people`, for included members, a typed row with ties or the visible mode; `placements`, `headers`, `carries_exactly`, `record_roles`) and `addressing.py` `roles` (the rule, flow `reminder-configuration`).
- Result surface: `web/src/features/plant/reminders.tsx` "Forecast email history" (columns Scheduled, Recipients, Status, Forecast data, Sent, Details; to administrators each address with its role for `sent` and `uncertain` deliveries, the bare addresses otherwise; counts to other members) via `GET /api/tenants/{t}/regions/{r}/reminders/` (`notifications/views.py` `RemindersView.get`, `overview.reminder_overview`); operator counts in `orchestration/delivery_health.py`, shown by the console (`platform_admin/health.py`, `platform_admin/read_models.py`); read-only rows with recipient counts in the console (`platform_admin/records.py` `NotificationDeliveryAdmin`). The Operations table and the plant page use the same envelope count.

## Sequence

```mermaid
sequenceDiagram
    participant D as Dispatcher
    participant S as enqueue_due
    participant DB as PostgreSQL
    participant Q as RabbitMQ
    participant W as Mailer worker
    participant P as prepare_delivery
    participant M as SMTP or Gmail
    D->>S: notifications phase at the cycle cutoff
    loop each enabled schedule, slots of yesterday and today up to the cutoff
        Note over S: nothing recorded while the schedule region is not eligible, no slot is due, or the slot precedes approval
        S->>DB: read existing slots, no lock
        alt slot row exists
            Note over S: reuse existing id
        else missing slot
            S->>DB: lock Tenant, limit row FOR SHARE, Region, recheck schedule, region approval and approval time
            alt recheck fails
                Note over S: nothing recorded
            else no recipients, over limit or invalid address
                S->>DB: insert delivery skipped with the reason, no recipients
            else
                S->>DB: insert delivery pending, or skipped missed_schedule if older than 2 h
            end
        end
    end
    D->>DB: pending_notification_ids, max 100, even if scheduling raised
    D->>Q: send_forecast_reminder per id
    Q->>W: deliver_notification
    W->>DB: lock Tenant, limit row FOR SHARE, Region, delivery without prepared_message
    alt not pending or retry, not yet available, or live lease
        Note over W: return, expired lease is recovered
    else settings, authority, recipients or deadline lost
        W->>DB: status skipped
    else method update still expected before the 15 min deadline (readiness check in a savepoint)
        W->>DB: available_at plus 30 s, commit, no attempt
    else ready, or the readiness check failed
        W->>DB: status sending, new lease token, attempts plus 1, last_error cleared, commit
        W->>DB: new transaction: lock Region, delivery; stop unless this lease is live
        W->>P: load prepared_message; reuse it, or freeze a new one
        alt readiness check failed and nothing frozen
            P->>DB: freeze the plain notice
        else
            P->>DB: select each day's forecast and freeze both issue links with prepared_message
        end
        W->>M: open connection outside any transaction
        W->>DB: lock, then the transmit checks in the order of the Transmit rule below
        alt row no longer sending under this lease token
            Note over W: no send, row unchanged
        else lease passed at the first reading
            Note over W: no send, recovered
        else authority refused, else past 2 h, at the first reading
            Note over W: no send, skipped with the refusal or delivery_deadline_exceeded
        else composed message does not carry the placement
            Note over W: no send, skipped invalid_recipient without a second reading
        else lease passed, else past 2 h, at the second reading
            Note over W: no send, recovered or skipped delivery_deadline_exceeded
        else permitted
            W->>DB: set transmit_started_at, write each row's role
            W->>M: one message, To and Cc as placed, the rest in Bcc
            M-->>W: accepted, known rejection or unknown
            W->>DB: sent, retry, failed or uncertain, guarded by lease token
        end
    end
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `notifications_reminderschedule`, `notifications_reminderrecipient`, `notifications_reminderrecipienttie`, `notifications_remindermemberrole` | R | The region's schedule: `enabled`, sorted `times`, `include_workspace_members`, `hide_recipients`, `language`, `effective_from`, the typed addresses with their member ties, `role`, `role_members` and `address_only_bcc`, and the members' choices |
| `notifications_notificationdelivery` | R/W | One row per schedule slot; status, lease, attempts, language, `region_revision`, the mutually exclusive `snapshot` and `method_issue` links, the `today_issue` link to the same-day forecast shown, `preparation_deadline`, `prepared_message` (the rendered mail and its frozen report data), the typed metadata `forecast_kind`, `forecast_complete` (tomorrow's energy complete; false when its issue or total is missing, null only for the fallback notice) and `prepared_at`, written with the frozen message or the unavailable notice, `transmit_started_at`, `sent_at`, `last_error`, `message_token` |
| `notifications_deliveryrecipient` | R/W | The delivery's candidate addresses (`revoked` flag, `key`). Claim and transmit delete excluded rows. Each marker records every remaining row's `role` (`to`, `cc` or `bcc`) for its attempt. A new row is `bcc`, and a retry keeps the previous attempt's roles until its own marker. Erasure can redact recorded addresses as described below. |
| `notifications_notificationsettings` | R (locked) | Singleton global recipient limit, read `FOR SHARE` in every scheduling slot and every claim and transmit transaction; `operations.py` `recipient_limit` inserts row `pk=1` if it is missing |
| `accounts_tenant`, `regions_region` | R (locked) | Serialization with membership and admin changes; approval moment, approved revision, time zone and trash state |
| `accounts_membership`, `auth_user`, `account_emailaddress` | R | One statement per transaction (`recipients.workspaces`): every membership of the workspace with its account's activity, administrator flag, primary and verified addresses; the list, the members of each address and placement derive from it. Read only when the list needs people (`recipients.reads_people`: inclusion, ties, or a schedule not sent hidden) |
| `plants_plant`, `plants_methodissue`, `method_forecasts_methodslotjob`, `incidents_incidentrevision` | R | Plant, eligible issues at the current location for the two days, latest update job status and outages known at the send slot |
| `forecasts_dispatcherstatus` | W | Phase `notifications` attempt, success and error type (`orchestration/dispatcher.py` `record_dispatch_phase`) |

## Authorization

- Preview requires an active platform administrator whose `--to` address is their own verified primary address, otherwise it exits 2. A trashed or unknown plant exits 1.
- Scheduling (`scheduler.py` `_create_slot`, under Tenant, limit and Region locks): `eligibility.py` `revision_can_notify` (active region approved at the scheduled revision), enabled schedule, slot at or after both `effective_from` and the current approval time, and clock among its saved times. A due slot whose effective recipients are empty, above the global limit or fail `validate_recipient` gets a `skipped` row with the reason and no recipients.
- Claim (`jobs.py` `process_notification` -> `_authorize`, same locks plus the delivery row) requires current approval at the delivery's location revision with an approval time at or before the slot. The schedule must then be enabled and its local time still in `times`. When the list requires a read of people, `jobs.list_refusal` uses `Workspace.holds_non_plain` to detect a non-blank primary or verified address that is not plain, held by any active or inactive person. It refuses the list in that case and otherwise applies `scheduler.recipient_refusal`. Finally `recipients.py` `narrow_recipients` keeps unrevoked recipients whose stored key is in the current list and requires at least one.
- Transmit (`jobs.py` `_mark_transmit` inside `send`'s `before_send`): leaves a row no longer `sending` under the attempt's lease token unchanged, repeats `_authorize` with its own read of people when the list needs it, then reads the clock (`_stopped`): a passed lease is recovered as in the failure rows below, else an authorization refusal is recorded, else a passed 2 h deadline. It then places the narrowed list (`recipients.placements`) and sets `to`, `cc` and `bcc` (`recipients.headers`: each key once, in its frozen spelling, at its first placement). Before `transmit_started_at` is written it checks the composed message (`recipients.carries_exactly`): every address is plain, `message.recipients()` is To, Cc and Bcc in order, and the To, Cc and Bcc parsed back from the bytes each transport writes (`recipients.serialized_headers`: SMTP under both body types, Gmail with its added `Bcc` header) are exactly the placed lists in order, a header with no address absent; a message that fails is skipped with `invalid_recipient` at once. Only a message that passes reads the clock again: a passed lease is recovered, else a passed deadline is skipped, and nothing is marked. Then it writes the marker (`transmit_started_at`, the second reading) and every row's `role` (`record_roles`). The marker is the place and cutoff of evaluation: a choice, a join or an address confirmation committed after its read of people changes only a later attempt.
- Database: unique `notificationdelivery_schedule_scheduled_for_uniq` (one delivery per schedule and `scheduled_for`) and `deliveryrecipient_delivery_key_uniq`; checks on status, language, `last_error` (`notificationdelivery_last_error_chk`, every `MailFailure` code is allowed), `notificationdelivery_prepared_message_chk` (a `sending` row with `transmit_started_at` holds its prepared message; added `NOT VALID` in `notifications` 0020 and validated in 0021), the prepared message's `format`, `notificationdelivery_forecast_kind_chk`, `notificationdelivery_prepared_at_chk` (no metadata, or a kind with `prepared_at`), `notificationdelivery_one_forecast_source_chk` (a delivery records at most one forecast source, either a snapshot or a method issue), and `notificationdelivery_lease_chk` (`sending` holds the lease, `uncertain` keeps or drops it whole). The history is readable by any active workspace member of a non-trashed region (`operations.py` `get_reminder_schedule`): the region's 20 newest rows; administrators read the recipient addresses and, for `sent` and `uncertain` deliveries only, each address's role (`recipients.delivery_roles`: a message that reached nobody showed no address), other members `recipient_count`.

Open candidate withdrawal locks only deliveries with candidates that match the affected schedules and address keys and lose authorization. It rechecks the open status when locking the delivery rows and then locks their affected recipient rows. Transport can finish unrelated deliveries while the workspace and region locks are held.

## Failure paths

| Condition | Result |
| --- | --- |
| A schedule raises (for example a database error) | Logged `notification_schedule_failed item=schedule:<id>` with error type and origin, never the message; that schedule is skipped for 15 minutes (process-local); other schedules continue; pending ids are still published; `ItemsFailedError` after publishing, phase stored as `items_failed:<n>` |
| Publishing raises (`pending_notification_ids` or `actor.send`) | Logged `notification_publish_failed` and, when a scheduling failure exists, that failure is the one stored; otherwise the phase is stored with the publishing error type; rows stay ready and are republished next cycle |
| Queue holds 1000 or more messages | Nothing is published this cycle (`publication_skipped`); ids stay in the database |
| Slot older than 2 h when first scheduled, with no recipient refusal | Row created `skipped`, `missed_schedule` |
| Slot: its effective list (`scheduler.slot_recipients`, `recipient_refusal`) holds an address that fails `validate_recipient`, is empty or is above the global limit | Row created `skipped` with `invalid_recipient`, `no_recipients` or `recipient_limit_exceeded` (in that order, and in place of `missed_schedule`), no recipient rows, no snapshot; logged with the schedule id and reason, never the address; the slot is not retried when the cause clears, the next slot is created normally; counted in `paused_notifications` (informational). Only the effective list is checked here: an address that is not plain held only in the read of people, outside the list, does not refuse the slot |
| Unknown or purged delivery id, or its region row is gone | Worker returns without any change |
| Schedule disabled, or the slot's local time removed from `times`, before claim or transmit (at transmit while the lease is valid) | `skipped`, `cancelled_by_settings_change` |
| Delivery, before claim or transmit (`jobs._authorize`): the read of people holds an address that is not plain; the schedule's present effective list holds an address that fails `validate_recipient`, is empty or is above the limit; or none of the delivery's frozen rows is left (`narrow_recipients`); at transmit only while the lease is valid at the first clock reading | `skipped`, `invalid_recipient`, `no_recipients` or `recipient_limit_exceeded` for the list, `no_recipients` for the rows; counted in `paused_notifications`. A list that does not read people is not affected by its people's addresses |
| Overview: the reminder's answer (`overview.assess`) applies `jobs.list_refusal` to the present schedule, never to a delivery's frozen rows | `state` `invalid_recipient`, `no_recipients` or `over_recipient_limit`, else `sending`, unless an earlier state applies (`paused_by_user` or `waiting_for_approval`, `overview.reminder_state`). `operations.invalid_recipient_region_ids` checks enabled schedules of active regions approved at the current revision |
| At the marker, the composed message does not carry exactly the placement (an address that is not plain, also a frozen row's text, or To, Cc or Bcc that read back otherwise) | `skipped`, `invalid_recipient` at once, also when the lease passed during the check; the lease is released, no marker, no row role written, nothing transmitted |
| A slot already terminal for another reason (`recipient_limit_exceeded`, `no_recipients`) while the answer and the health report name invalid recipients for the same list | Keeps its reason; no mail is sent either way |
| Before claim or transmit (at transmit while the lease is valid), the schedule's region lacks approval at the delivery's pinned revision or that approval began after the slot (`jobs._authorize`) | `skipped`, `schedule_or_authority_changed` |
| Claimed after 2 h without an authorization refusal; at the transmit marker past 2 h while the lease is valid, at the first clock reading without an authorization refusal or at the second | `skipped`, `missed_schedule` (claim) or `delivery_deadline_exceeded` (transmit) |
| Morning job is in its window and pending, running or able to retry before the preparation deadline, or absent at the morning reference | Status unchanged and `available_at` moved to `min(now + 30 s, deadline)` without spending an attempt |
| The readiness check itself raises (any error, a database error included) | Its savepoint rolls back and `notification_readiness_check_failed` is logged with the delivery id; the claim takes the lease (one attempt) and, unless a message is already frozen, the plain failure notice below is frozen and sent, never the forecast email |
| Preparation or rendering raises a non-database error | A plain-text failure notice frozen (format `plain`) and sent: the no-forecast subject, the no-figures sentence and the plant link, no HTML part and no file; `forecast_kind` `unavailable`, `forecast_complete` null, `prepared_at` kept from an earlier freeze (its `scheduled_for` when that freeze has none), else now |
| Lock timeout or deadlock during claim | Transaction rolls back; the delivery ends normally with `job_claim_contended` (`worker-runtime`); the row is left as it was for a later cycle |
| Other database error during claim | Transaction rolls back; the actor fails without a Dramatiq retry; row stays ready for the next cycle |
| Database error, lock timeout or deadlock during preparation, a worker killed while preparing, or a worker paused past its lease before preparing | Preparation rolls back or does not start; the claim's attempt stays counted, the lease expires and the next claim recovers the row as below. A row that kills its worker every time ends `failed` after 8 attempts while other mail is sent between the kills |
| Lease expired before transmission marker | `retry`, `interrupted_connection` (or `failed` after 8 attempts or past 2 h) |
| Lease expired after the transmit marker | `uncertain`, `interrupted_send`; never retried |
| `NotSentError` or an unclassified error before the marker | `retry` with backoff and the `MailFailure` code (`mail_not_sent` when unclassified); `failed` when the budget is exhausted |
| `PermanentlyNotSentError` | `failed` at once with its code (for example `mail_rejected`) |
| `DeliveryUncertainError` or an unclassified error after the marker | `uncertain`, `mail_outcome_uncertain`; never retried |
| Site (region) moved to trash | `pending`, `retry` and a `sending` row before its transmit marker -> `cancelled`; a `sending` row after the marker -> `uncertain`, keeping its lease so a late outcome still lands; all `definition_trashed`, shown in the console as "Plant in recycle bin" (`trash.py` `trash_region`) |

## An address change around a scheduled slot

Slot creation freezes that slot's candidate keys. Suppose the old address and an outside address were queued before the member confirmed. If the old key loses eligibility before the transmit marker, the pending message can still reach the outside address. The member can miss that slot. The new address can receive it only if the slot already contains that key and it remains eligible. The next newly created slot resolves the new list. Each configured send time has its own cutoff at slot creation and its own check at handoff. The scheduler gives preparation until 15 minutes after that slot. If slot creation is more than two hours late, it records a missed schedule.

When a marker wins the race, the attempt keeps the envelope and headers it was authorized to send. If the former key loses eligibility, revocation excludes it from a later known-not-sent retry. Re-adding the old address applies to fresh slots. An uncertain send keeps its recorded result and requires the existing recovery decision. An independent active member who still authorizes the old key can continue to receive it once.

## Rules and invariants

- Lock order in scheduling, claim and transmit: Tenant -> NotificationSettings -> Region -> NotificationDelivery. A settings save follows it. Trash, member removal, confirmed replacement and account erasure take workspace and region locks before affecting deliveries and skip the settings row. The settings row is read `FOR SHARE` in the claim: deliveries of other workspaces do not wait for each other, only the platform form's change of the limit waits for them. Preparation and rendering run in their own transaction holding only Region -> NotificationDelivery, the Region lock a plant rename or plant creation takes first, so one email names one plant. The scheduler reads existing slots without any lock and locks only to create a missing one, reusing a slot another pass created meanwhile.
- Attempts: the claim counts and commits the attempt before anything is composed; claim and marker load the row without `prepared_message`, so only preparation reads it, after the count. A wait for the morning update is the only claim that spends none. Nothing resets or refunds `attempts`, and every path that reopens a row checks the budget first, so no open row has spent it.
- Idempotency: one row per (schedule, slot); duplicate queue messages find a non-ready status or a live lease and return. The final outcome update requires the original lease token, so a late answer can still resolve an `interrupted_send` row of the same attempt. Once `transmit_started_at` is set, a lost outcome is never retried automatically.
- Times: `MAX_LATENESS` 2 h from the slot, `PREPARATION_GRACE` 15 min, `LEASE_DURATION` 5 min, covering preparation and the transmit marker and never renewed; preparation starts only while the lease is live. Claim, preparation and transmit add the elapsed lock wait to `now` before lease and deadline checks.
- Retry: at most 8 attempts, each counted when it is claimed, delay `min(30 * 2^n, 1800)` s after `n` attempts plus 0-30 s jitter (`retry_policy.MAIL`), only if the retry time is before the 2 h deadline. Dramatiq never retries; PostgreSQL state plus the next dispatcher cycle does.
- The scheduler filters the slot list by the current region approval time before rechecking it under the region lock. An earlier slot gets no delivery row.
- A save of reminder settings that changes a setting, the mode or a choice (flow `reminder-configuration`) and a restore from trash (`trash.py` `restore_region`) reset `effective_from` to now: earlier slots are never created. A save that changes only the ties keeps it. Rows already queued are not cancelled by the new boundary; they are re-checked against the settings, authority and permitted recipients above. An unchanged settings save writes nothing.
- Recipients are frozen at scheduling as `DeliveryRecipient` rows. Claim and transmit narrow that list using the current settings and memberships. Each key appears once, in its first entry's spelling (`recipients.effective`). History counts every retained row after the marker and only unrevoked rows before it.
- When an open candidate loses authorization, [member removal](member-removal.md) marks it `revoked` both before and after the transmit marker. [Confirmed replacement](account-email-change.md) and [account erasure](account-erasure.md) delete unauthorized unmarked candidates and revoke marked ones for any later known-not-sent retry. A historical tie triggers a recheck only in its own schedule. Removal and replacement preserve ended history. Erasure preserves ended history supported only by a tie or a shared key. For an address verified exclusively by the erased account, erasure deletes matching delivery recipients in locked regions at any delivery status. This includes regions in other workspaces found through a matching typed address or delivery recipient. Erasure can redact a recorded envelope after handoff to transport.
- Addressing: a hidden schedule (`ReminderSchedule.hide_recipients`, the default) puts every recipient in Bcc; a visible one follows the rule of `notifications/addressing.py` (flow `reminder-configuration`) at the marker, over the narrowed list and the marker's read of people. When the only To is narrowed away, the default members move to To. The rows hold the roles of the last attempt that reached its marker (`record_roles`); a retry keeps them until its own marker writes them.
- What is guaranteed is addresses as text, by address identity (`recipient_key`: the text with only ASCII letters lower-cased): an address the transmit marker places in Bcc never appears in To or Cc, and nothing appears there that the marker's placement did not put there; the check on the composed message is what this rests on. Every recipient of a message, Bcc recipients and recipients outside the workspace included, sees its To and Cc headers. The product does not know which addresses a mail provider delivers to one mailbox (dots or tags at some providers, domain aliases) and claims nothing about it: texts with different identities are two recipients with their own placements, and spellings that differ only in ASCII case are one. Visibility follows people: in visible mode the marker places the identities frozen when the slot was scheduled and still permitted (`narrow_recipients`), by the rule applied to the workspace as it is at the marker, without a new save; an identity that becomes eligible later (a member who joins, a newly verified primary address) can enter a later slot when the workspace's members are included. An included member address with no applicable choice is To when one of its members administers the workspace, otherwise Cc when an earlier step placed an address in To, and To otherwise (`addressing.roles`); a typed To or Cc that rests counts again once its address's members are its `role_members` again. A member's Bcc hides their current verified primary address. A mailbox-only Bcc hides only its mailbox, whoever holds it. An ordinary typed Bcc also hides each tied active member's current verified primary while that address is on the list and the tie remains. A visible save's confirmation binds the mode and the exact To and Cc lists, in order and spelling, that the server places at the save's check; the review shows each identity once and can order them, or spell a member's address, otherwise. The lists follow the people afterwards, and the saved view always shows the present placement.
- One `issued_days` query selects the latest live, paid, issued method forecast for each local day whose configuration's stored latitude, longitude and time zone match the schedule's region. An earlier issue at the same location remains eligible. The issue time is bounded by the earlier of preparation and the deadline, and the update time by the send slot. Later sends can use catch-up issues with the same morning reference. Each day's report uses its issue's hourly figures and evaluates outages known at the send slot.
- `update_slot` takes the morning at or before the scheduled send from the schedule's region, provided the current approval had started by that morning.
- Tomorrow's issue is `current` when its reference matches the latest eligible 05:40 UTC morning for the send and is no more than one day and fifteen minutes old. An earlier issue, an issue older than that limit, or an issue on a send without an update time is `saved_complete` and carries "Newer forecast data was not available." in text, HTML and Excel. A missing tomorrow is `unavailable`. Either missing day has its own note when the other day has data. When both are missing or the region has no plant, the email has no figures or workbook.
- The delivery freezes both report days with the rendered message and stores tomorrow's issue link and, when the email includes a forecast workbook, the same-day link. New slots have an empty snapshot link, and preparation clears any pre-existing link when it freezes a message. Retries reuse the frozen message. If preparation or rendering fails, the worker sends a plain unavailable notice and clears the same-day link. For an already prepared delivery it retains tomorrow's issue link. History returns the issue's update time and its age only for `current` and `saved_complete` deliveries. Legacy snapshot deliveries retain their outcome with null time, age and stale fields, and history reads no snapshot.
- Subject: `{plant}: forecast for Thu 26 Nov` (with incomplete and no-forecast variants). When the slot's local day has more than one send (slots already created and not ended unsent, with those the schedule can still create at or after both its effective time and the current approval), the subject ends with ` (14:00 edition)` and the file name `pyracast-{slug}-{date}[-HHMM].xlsx` with `-1400`.
- Retention (flow `dispatcher-cycle`): `prepared_message` of a delivery in a final state (not pending, retry, sending or uncertain) is cleared 90 days after `scheduled_for` (`notifications.retention.trim_rendered_mail`); the row, its typed metadata, both issue links and its recipients stay, so the history and the health checks read the columns, never `prepared_message`. Every mail ends with the footer that says whose forecast email it is (plant, workspace) and that the workspace's administrators manage who receives it (`reminder_footer`), links the plant as an underlined text link (`src/pyracast/accounts/templates/mail/text_link.html`), carries no hidden text, and has the headers `Message-ID`, `Auto-Submitted: auto-generated`, `X-Auto-Response-Suppress: OOF, AutoReply` and `Content-Language` with the delivery's language; no list header, no `Precedence`, no `Reply-To`. Emails make no provider requests.
- DST: nonexistent local times are skipped, repeated times use the first occurrence (`local_time.py` `local_slot`).

## Tests

- Scheduling and runtime: `tests/test_notifications.py`, `test_notifications_runtime.py`, `test_claim_contention.py` (a delivery behind a held workspace lock ends without claiming), `test_notification_schedule_isolation.py` (a failing schedule is logged and the others published), `test_reminder_limit_lock.py`, `test_notification_recipient_validation.py`, `test_shared_reminder_schedule.py`, `test_dispatch_resilience.py`, `test_reminder_preparation_attempts.py` (a preparation that kills its worker ends `failed` after 8 attempts while other mail flows, a database error or a kill during preparation spends one attempt, a wait spends none, a failed readiness check sends the plain notice, a rename waits for composition, a duplicate or a paused worker sends nothing twice, history shows a new attempt without the previous error).
- Preparation and content: `test_notification_preparation.py` (deadlines, retries and edition labels), `test_notification_completeness.py`, `test_notification_report_data.py`, `test_notification_presentation.py` (texts, subject, data-time rule, link, frame), `test_notification_workbook.py` (one sheet, the width, the day blocks and their fills), `test_mail_frame.py` (every frame mail without hidden text or invisible filler and with at most two application links), `test_notification_language.py`, `test_notification_render_failure.py`, `test_reminder_mail_footer.py` (failure notice and editions), `test_reminder_message_id.py`, `test_delivery_metadata.py` (typed metadata, no history or health query reads the rendered mail), `test_delivery_metadata_migration.py`, `test_retention_sweeps.py` (rendered mail trimmed).
- `test_method_email*.py` covers byte-for-byte independence from other inputs, missing days, hourly issue parity, send-slot and deadline bounds, outages, stored issue references and retries. `test_forecast_email_preview.py` covers administrator authorization, exact addressing, rendered content and zero writes.
- Transmission and concurrency: `test_notification_transmission.py`, `test_notifications_races.py`, `test_notification_mail.py`, `test_smtp_mail.py`, `test_gmail_mail.py`, `test_vocabularies.py` (every `MailFailure` is a storable `last_error`).
- Addressing: `test_reminder_addressing_send.py` (To and Cc headers and the envelope follow the rule on the SMTP wire and in the Gmail request, no hidden address in the SMTP content, a mail with Cc and no To, narrowing at the marker, a schedule hidden between claim and marker, roles after a retry, choices across address changes, joins and administrator changes without a save, a confirmation committed after the marker's read leaves that attempt as read), `test_reminder_addressing_wire.py` (the mail headers over SMTP and Gmail, each plain address as typed in every header and serialization, case and look-alike spellings, the composed-message check, people holding an address that is not plain), `test_address_boundaries.py`, `test_reminder_outcome.py`.
- Recipients: `test_notification_groups.py`, `test_notification_group_boundaries.py`, `test_notification_revocations.py`, `test_notification_recipient_history.py`, `test_reminder_recipient_rows.py`; trash and restore: `test_trash_operations.py`, `test_trash_boundaries.py`, `test_trash_restore_rules.py` (`definition_trashed`); health counters and console: `test_delivery_health.py`, `test_admin_health_queries.py`, `test_notification_admin.py`.
- Playwright: `web/tests/reminder-recipients.spec.ts` and `reminder-state.spec.ts` render delivery history from a mocked API only.
