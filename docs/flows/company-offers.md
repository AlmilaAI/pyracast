# Offers to companies

A platform administrator sends one person a numbered offer for one plant from Emails in the console; it travels as any
[email to a company](email-transport.md#emails-to-companies). Code: `offer*.py` in `src/pyracast/outreach`.

- **One source.** Mail, PDF and record take every value from one `OfferDocument`. The liability cap is the price. After
  the press only the state, the acceptance and the note change; the PDF is stored as it left.
- **Terms.** Each version is a file of its own in `src/pyracast/outreach/templates/offer`. Changed terms are a new file
  and a new `TERMS_VERSION`; a sent version is never edited.
- **Number.** Year and counter, taken with the draft and never used twice. An offer whose mail did not leave is a draft
  again under a new number.
- **Binding.** An offer binds from the press to the end of its last day in Istanbul. The database refuses a second
  one for the same plant with a shared day while the first is open, under discussion or accepted; a mail that may have
  left counts as open. A plant offered by its typed name counts as the registered one when plant and company carry the
  same names; under other names only the list of binding offers shows it. Nothing sweeps ended offers: the date decides.
- **Answer.** The administrator records it. An acceptance needs name, role, date and the sentence as written, and a
  date within the offer's validity; a later one needs a new offer. A page opened before another answer saves nothing.
- **Reminder.** One, prepared by hand seven days after sending, in the same thread. It leaves only while the offer is
  valid and no answer is recorded.
- **Restore.** A planned offer becomes "not known", since it may have left. Numbers go on from the minute of the year,
  above every number given since the backup. Compare the mailbox's sent folder: an offer pressed after the backup
  exists only there.
- **Kept.** Offers and their PDFs are commercial letters, kept ten years. No code deletes a sent one; a removed plant or
  workspace leaves its names on it.
