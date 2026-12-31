# Refusals and İYS

İYS is the state's register of commercial messages. The operator keeps it by hand on its website;
the console lists every refusal and the last day to enter it there.

## Where

`src/pyracast/outreach/refusals.py`, `MailRefusal`; page `refusals` in
`src/pyracast/platform_admin/outreach.py`; the waiting line in `waiting.py`.

## How it works

1. **A refusal reaches us** by the link in the mail, by reply or by phone (the operator says which).
   It stops company mail to the address from every firm at once.
2. **Its entry in İYS** is due within three working days
   ([Regulation](https://www.mevzuat.gov.tr/MevzuatMetin/yonetmelik/7.5.20914.htm), article 9/6).
   The list and the waiting line with its morning mail name the last day; `register_refusal_late`
   alarms after it. Only the operator's mark or a withdrawal ends this.
3. **A refusal seen in İYS** is added on the same page with its day and stops the address the same
   way. It needs no entry.

## Must hold

- One row per address. A new refusal after a withdrawal needs its own entry; the console's log keeps
  the earlier one. No code deletes refusals: the law keeps the records
  ([Law 6563](https://www.mevzuat.gov.tr/MevzuatMetin/1.5.6563.pdf)).
- Forecasts, reports and account mail ignore refusals.

## Check

`tests/test_outreach_register.py`.
