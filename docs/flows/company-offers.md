# Offers to companies

A platform administrator sends one person a numbered offer for one plant from Emails in the console; it travels as any
[email to a company](email-transport.md#emails-to-companies). Code: `offer*.py` in `src/pyracast/outreach`.

- **One source.** Mail, PDF and record take every value from one `OfferDocument`. The liability cap is the price. After
  the press only the state, the last day, the acceptance and the note change; the PDF is stored as it left. They
  speak of the plant's KGÜP only where `is_plan_day` holds on the first day of service (`outreach/plans.py`), never for
  a typed plant.
- **Terms.** Terms and the acceptance box of page 1 have files of their own for each version in
  `src/pyracast/outreach/templates/offer`. Changed words are new files and a new `TERMS_VERSION`; a sent version is
  never edited. A draft leaves with the version of the day it is sent.
- **Acceptance.** Page 1 is enough for a signatory who was only forwarded the PDF: mailbox, exact sentence, last day
  and a link that opens the acceptance ready to send.
  Mail and page say that silence ends the forecast emails only where `regions_mailing_their_firm` (`outreach/people.py`)
  finds a recipient who is not one of us.
- **Number.** Year and counter, taken with the draft and never used twice. An offer whose mail did not leave is a draft
  again under a new number.
- **Last day.** The day on the paper, or a later one we promised (`Offer.last_day`); every rule asks this one.
  "We are talking" may set a later day, up to the end of the period; the page then shows the text for the company. It
  stays when an answer is corrected. An earlier one is for our own typing error, before the company was told; it never
  goes below the day on the paper.
- **Binding.** An offer binds from the press to the end of its last day in Istanbul. The database refuses a second
  one for the same plant with a shared day while the first is open, under discussion or accepted; a mail that may have
  left counts as open. A plant offered by its typed name counts as the registered one when plant and company carry the
  same names in any letter case or spelling of the Turkish i (`name_key`); under other names only the list of binding
  offers shows it. Nothing sweeps ended offers: the date decides.
- **Answer.** The administrator records it. An acceptance needs name, role, date and the sentence as written.
  One after the last day counts too; only after the end of the period, or where another offer holds the plant, is a
  new offer needed. A page opened before another answer, or before the
  person refused our mails by the link, saves none. A recorded answer can be corrected; saving a note leaves it alone.
  An acceptance turns the plant's [forecasts](forecast-email.md#settings) on again when they were off; where a typed
  name fits several plants it turns on none, and the offer's page asks which.
- **Confirmation.** The page of an accepted offer shows the text to send by hand as an answer to the acceptance, so the
  thread holds both sides; no code sends it. A late acceptance holds only once it is confirmed in writing. The
  recorded day of the confirmation falls away when state, name, role or date of the acceptance is corrected.
- **Invoice.** Written and paid elsewhere, typed on the page of the accepted offer. One is valid at a time and holds the
  acceptance; a returned one is cancelled. Late counts from the later of due and promised day.
- **What waits for us.** Overview and our own mail list what needs a hand (`outreach/waiting.py`); a line vanishes when
  the missing fact is typed.
- **Replacing.** A new offer names, in PDF and mail, the newest one for the same plant and an overlapping period that
  surely reached the same company and was not accepted: the same address, or the same workspace or typed company under
  the same legal name.
- **Reminder.** One, prepared by hand seven days after sending, in the same thread and with the same PDF. It leaves only
  from the mailbox the offer names, while the offer is valid and no answer is recorded.
- **Restore.** A planned offer becomes "not known", since it may have left. Numbers go on from the minute of the year,
  above every number given since the backup. Compare the mailbox's sent folder: an offer pressed after the backup
  exists only there. A later day or an acceptance typed since the backup is lost and the offer may read "expired";
  type the acceptance again, a late one counts. A lost invoice or payment is asked of us again.
- **Kept.** Offers and their PDFs are commercial letters, kept ten years. No code deletes a sent one; a removed plant or
  workspace leaves its names on it.
