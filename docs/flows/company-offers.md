# Offers to companies

A platform administrator sends a company a numbered offer for one plant from Emails in the console, with To, Cc and
Bcc recipients; it travels as any [email to a company](email-transport.md#emails-to-companies). Code: `offer*.py` in
`src/pyracast/outreach`.

- **One source.** Mail, PDF and record take every value from one `OfferDocument`. The liability cap is the price. After
  the press only the state, the last day, the acceptance and the note change; the PDF is stored as it left. They
  speak of the plant's KGÜP only where `is_plan_day` holds on the first day of service (`outreach/plans.py`), never for
  a typed plant.
- **Terms.** Terms and the acceptance box of page 1 have files of their own for each version in
  `src/pyracast/outreach/templates/offer`. Changed words are new files and a new `TERMS_VERSION`; a sent version is
  never edited.
- **Acceptance.** Page 1 is enough for a signatory who was only forwarded the PDF.
  Mail and page say that silence ends the forecast emails only where somebody of the firm gets them
  (`outreach/people.py`).
- **Trial.** The operator names a plant's last mail day by hand (`last_mail_operations.py`); no plant gets one by
  itself. It is a working day before two others. A sent or extended offer moves it past its own last day, even once
  that evening's stop is pressed; a yes closes it. The paid period starts after the offer's last day; more time than
  that needs a new offer. The company is told a week ahead; only the operator's press on that day ends anything.
- **Number.** Never used twice.
- **Last day.** The day on the paper, or a later one we promised (`Offer.last_day`); every rule asks this one.
  "We are talking" may set a later day, up to the end of the period; the page then shows the text for the company. An
  earlier one only corrects our typing.
- **Binding.** An offer binds from the press to the end of its last day in Istanbul. The database refuses a second
  one for the same plant with a shared day while the first is open, under discussion or accepted; a mail that may have
  left counts as open. A plant offered by its typed name counts as the registered one when plant and company carry the
  same names (`name_key`). Nothing sweeps ended offers: the date decides.
- **Answer.** The administrator records it. An acceptance needs name, role, date and the sentence as written.
  One after the last day counts too; only after the end of the period, or where another offer holds the plant, is a
  new offer needed. A recorded answer can be corrected; saving a note leaves it alone.
  An acceptance turns [forecasts](forecast-email.md#settings) that were off on again; where a typed name fits several
  plants, the offer's page asks which.
- **Early end.** An accepted offer may end on an earlier day: it stays accepted and its invoice paid, but it covers no
  later day. A later one brings forecasts back. Money given back is a note.
- **Confirmation.** An accepted offer's page shows the text to send by hand as an answer to the acceptance; no
  code sends it. A late acceptance holds only once it is confirmed in writing. The
  recorded day of the confirmation falls away when state, name, role or date of the acceptance is corrected.
- **Invoice.** Written and paid elsewhere, typed on the page of the accepted offer. One is valid at a time and holds the
  acceptance; a returned one is cancelled. Late counts from the later of due and promised day.
- **What waits for us.** Overview and our own mail list what needs a hand (`outreach/waiting.py`).
- **Replacing.** A new offer names, in PDF and mail, the newest one for the same plant and an overlapping period that
  surely reached the same company and was not accepted: a shared non-own To or Cc address (never Bcc), or the same
  workspace or typed company under the same legal name.
- **Reminder.** One, prepared by hand seven days after sending, in the same thread and with the same PDF, to the same
  recipients and roles minus those who refused (requiring at least one To). It leaves only from the mailbox the offer
  names, while the offer is valid and no answer is recorded.
- **Restore.** A planned offer becomes "not known", since it may have left. Numbers go on from the minute of the year,
  above every number given since the backup. Compare the mailbox's sent folder: an offer pressed after the backup
  exists only there. Type a later day or an acceptance again. A lost invoice or payment is asked of us again. Every named
  last mail day falls away; Overview lists those plants.
- **Kept.** Offers and their PDFs are commercial letters, kept ten years. No code deletes a sent one; a removed plant or
  workspace leaves its names on it.
