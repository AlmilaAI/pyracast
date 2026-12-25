# Offers to companies

A platform administrator sends one person a numbered offer for one plant from Emails in the console; it travels as any
[email to a company](email-transport.md#emails-to-companies). Code: `offer*.py` in `src/pyracast/outreach`.

- **One source.** Mail, PDF and record take every value from one `OfferDocument`. The liability cap is the price. After
  the press only the state, the acceptance and the note change; the PDF is stored as it left. They speak of the
  plant's KGÜP only where `is_plan_day` holds on the first day of service (`outreach/plans.py`), never for a typed plant.
- **Terms.** Terms and the acceptance box of page 1 have files of their own for each version in
  `src/pyracast/outreach/templates/offer`. Changed words are new files and a new `TERMS_VERSION`; a sent version is
  never edited. A draft leaves with the version of the day it is sent.
- **Acceptance.** Page 1 is enough for a signatory who was only forwarded the PDF: mailbox, exact sentence, last day
  and a link that opens the acceptance ready to send. The sentence is printed because some readers open no such link.
  Mail and page say that silence ends the forecast emails only where `regions_mailing_their_firm` (`outreach/people.py`)
  finds a recipient who is not one of us.
- **Number.** Year and counter, taken with the draft and never used twice. An offer whose mail did not leave is a draft
  again under a new number.
- **Binding.** An offer binds from the press to the end of its last day in Istanbul. The database refuses a second
  one for the same plant with a shared day while the first is open, under discussion or accepted; a mail that may have
  left counts as open. A plant offered by its typed name counts as the registered one when plant and company carry the
  same names in any letter case or spelling of the Turkish i (`name_key`); under other names only the list of binding
  offers shows it. Nothing sweeps ended offers: the date decides.
- **Answer.** The administrator records it. An acceptance needs name, role, date and the sentence as written, and a
  date within the offer's validity; a later one needs a new offer. A page opened before another answer, or before the
  person refused our mails by the link, saves none. A recorded answer can be corrected; saving a note leaves it alone.
  An acceptance turns a plant's [forecasts](forecast-email.md#settings) on again when they were off.
- **Reminder.** One, prepared by hand seven days after sending, in the same thread and with the same PDF. It leaves only
  from the mailbox the offer names, while the offer is valid and no answer is recorded.
- **Restore.** A planned offer becomes "not known", since it may have left. Numbers go on from the minute of the year,
  above every number given since the backup. Compare the mailbox's sent folder: an offer pressed after the backup
  exists only there.
- **Kept.** Offers and their PDFs are commercial letters, kept ten years. No code deletes a sent one; a removed plant or
  workspace leaves its names on it.
