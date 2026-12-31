# Company addresses in İYS

İYS is the state's register of commercial messages. The operator works its free website by hand;
the console holds how each address stands there and stops a mail that may not leave.

## Where

- `src/pyracast/outreach/register.py` — who needs an entry, how an address stands, what İYS must
  still be told. `refusals.py` — who refused, here or there.
- `RegisterEvent` — what was done or seen, never changed or deleted.
- `src/pyracast/platform_admin/outreach_register.py` — contact card, İYS steps, refusals.

## How it works

1. **Switch:** nothing is asked until the registration day stands on the Sender page.
2. **Before a mail:** a company needs no consent, but its address is entered and checked first
   ([Regulation](https://www.mevzuat.gov.tr/MevzuatMetin/yonetmelik/7.5.20914.htm), articles 6/3
   and 6/6). `register.unchecked` holds a contact's address that is not entered, or that nobody
   looked up for more than three working days, when mails are planned and again right before
   transmission. A database restore makes every earlier look too old.
3. **Who needs no entry:** workspace members, forecast recipients, copies to ourselves, and a
   contact whose card holds the request and its day.
4. **Refusals told to us** are entered in İYS within three working days (article 9/6). The waiting
   list and its morning mail name the last day; `register_refusal_late` alarms after it.
5. **Refusals found in İYS** stop the address at every company, like our own link.

## Must hold

- **The newest event decides.** Work and alarms follow from it and from standing refusals; only
  the recorded entry or a withdrawn refusal ends them.
- **A first entry cannot be a refusal**
  ([İYS interface](https://apidocs.iys.org.tr), error H175), so a refusing address that was never
  entered leaves nothing to tell.
- **Writing again** after a refusal in İYS takes a new entry that says who allowed it and when.
- **Ten years:** no code deletes the events, and each sent mail keeps why we wrote
  (`OutreachRecipient.grounds`) when the contact goes
  ([Law 6563](https://www.mevzuat.gov.tr/MevzuatMetin/1.5.6563.pdf)).
- Forecasts, reports and account mail never ask for İYS.

## Check

`tests/test_outreach_register.py`, `tests/test_outreach_register_console.py`.
