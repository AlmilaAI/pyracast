# Refusals and İYS

İYS is the state's register of commercial messages. The operator keeps it by hand on its website;
the console lists every refusal and the last day to enter it there.

## Where

`src/pyracast/outreach/refusals.py`, `MailRefusal`; reader's page `/app/stop-emails/`
(`web/src/features/email-refusal/email-refusal.tsx`); console page `refusals` in
`src/pyracast/platform_admin/outreach.py`; the waiting line in `waiting.py`.

## How it works

1. **Every commercial mail ends with a button** to the reader's page. Its link never expires, names
   nobody and opens only this page. The page shows the visible recipients masked; one press refuses
   the chosen one. A reader may type another address: it is refused as typed and marked so. A mail
   without a working link does not leave.
2. **By reply, by phone or seen in İYS** the operator adds it: with the mail's answer, or on the
   list for one address or all known addresses of a firm.
3. **A refusal stops the address** at once, at every firm, planned mails and reminders included.
4. **Its entry in İYS** is due within three working days
   ([Regulation](https://www.mevzuat.gov.tr/MevzuatMetin/yonetmelik/7.5.20914.htm), article 9/6);
   the holidays are those of `src/pyracast/settlement_calendar.py`, half days count as working days,
   and the console asks for a missing year from the January before it. While an entry is due, an
   earlier no takes the place of the one on the list, with its own day and way. The list and the
   waiting line with its morning mail name the last day; `register_refusal_late` alarms after it.
   Only the operator's mark or a withdrawal ends this. One seen in İYS needs no entry.

## Must hold

- Opening the page records nothing: mail scanners open links.
- The page never says whether a typed address stood on the mail or was refused before, nor who of
  several recipients refused. It never shows a recipient's
  whole address.
- A form of the console acts only on the refusal it showed: `revision` grows with each new refusal
  and each earlier day.
- One row per address, with its own copy of address and firm: it outlives the contact, the firm and
  the workspace. A new refusal after a withdrawal needs its own entry; the console's log keeps day
  and way of the earlier one. No code deletes refusals: the law keeps the records
  ([Law 6563](https://www.mevzuat.gov.tr/MevzuatMetin/1.5.6563.pdf)).
- Forecasts, reports and account mail ignore refusals.

## Check

`tests/test_outreach_register.py`, `tests/test_outreach_recipients.py` and
`web/tests/email-refusal.spec.ts`.
