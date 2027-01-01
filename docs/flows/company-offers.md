# Offers to companies

Sending numbered commercial offers for a single plant from console Emails, tracking trials,
acceptances, invoices and commercial retention. Offers travel through company outreach
([email-transport.md](email-transport.md)).

## Where

- `src/pyracast/outreach/offer_operations.py`, `offer_terms.py` (`TERMS_VERSION`),
  `offer_mail.py`, `offer_letters.py` — offer lifecycle, versioned terms, mail and PDFs.
- `src/pyracast/outreach/templates/offer/` — versioned page-1 acceptance box and terms files.
- `src/pyracast/outreach/last_mail_operations.py`, `plans.py` (`is_plan_day`), `waiting.py` —
  trial end dates, KGÜP clause guard and operator waiting list.

## How it works

1. **Single source (`OfferDocument`):** mail, PDF and DB record read from one `OfferDocument`
   (liability cap equals price). Page 1 suffices for a signatory forwarded only the PDF. After
   sending, only state, `Offer.last_day`, acceptance, note and matched plant may change; the
   PDF stays immutable.
2. **Trial end dates (`last_mail_operations.py`):** operators set a plant's last mail day by
   hand (working day before two others; no plant gets one automatically). Sending or extending
   an offer pushes it past the offer's last day (the paid period must start after the offer's
   effective last day; more time needs a new offer); acceptance closes it. Only the operator's
   action ends delivery.
3. **Acceptance and invoices:** operators record acceptances (name, role, date and exact
   sentence) and manually send the displayed confirmation text. Late acceptances before the
   service period ends hold only once confirmed in writing (editing acceptance details clears
   confirmation day); acceptances after the service period ends cannot be recorded even with
   written confirmation and require a new offer. Acceptance turns
   [forecast delivery](forecast-email.md#settings) back on. One valid invoice holds an
   acceptance; an early end stops later days while keeping the offer accepted and paid.
4. **Replacements and reminders:** a new offer names the newest overlapping unaccepted offer
   proven to have reached the same company (shared non-own To/Cc, never Bcc, or same
   workspace/legal name). One manual reminder may be prepared after the cooldown in
   `offer_operations.py` only while the offer is open, valid, sent and unanswered, with at
   least one non-refused `To` recipient remaining, in the same thread/PDF from the original
   mailbox.

## Must hold

- **Unique numbers and non-overlap:** offer numbers are never reused. The database refuses a
  second overlapping offer for the same plant while an earlier one is open, under discussion,
  accepted, or uncertain-in-flight (`name_key` matches typed plants to registered ones).
  Nothing sweeps expired offers — Istanbul date decides.
- **Immutable terms versions:** changed terms or acceptance words require new template files and a new
  `TERMS_VERSION` in `src/pyracast/outreach/offer_terms.py`; never edit a sent version. The
  PDF mentions KGÜP only when `is_plan_day` holds on day 1 (never for typed plants).
- **Restore recovery:** after a database restore, planned offers become "not known" (check the
  sent mailbox for offers sent post-backup), numbering advances from the minute of the year
  above prior numbers, named trial end dates clear (listed on Overview), and operators must
  re-enter lost acceptances/extensions and reconcile lost invoices/payments.
- **Retention:** offers and PDFs are commercial letters kept per statutory retention (no code
  deletes a sent offer; removing a plant or workspace keeps its names on the offer).
