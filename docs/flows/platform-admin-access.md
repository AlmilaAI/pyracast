# Platform administrator access

Rules for the first administrator, console passkeys, lost factors and erasure; the host commands are in
[DEPLOYMENT.md](../DEPLOYMENT.md), the code in `src/pyracast/accounts` and `src/pyracast/erasure.py`.

- Bootstrap creates an administrator or re-enrols one without a second factor; it refuses a customer
  account, one that has a factor and an address two accounts share. It leaves a new address unverified, so
  the first sign-in needs a mailed code: check outbound mail first.
- The factor reset removes every second factor, passkeys included, ends all sessions and mails a notice.
- The bootstrap authenticator code works only until the first passkey: adding it deletes the app and its
  recovery codes. The last passkey cannot be removed, and a removal is confirmed with a passkey that stays.
- Adding or removing a passkey needs its own recent confirmation; a sign-in does not count.
- Passkeys are bound to the public origin's host: a new domain makes every passkey unusable. With all of
  them lost, reset the factors, run bootstrap again and add a passkey.
- Erasure anonymizes the account in place and removes its credentials, sessions, addresses, memberships and
  mail; records keep pointing at it. It cannot be undone, and backups keep the data until they expire. It
  refuses a workspace administrator and the last platform administrator.
- Erasure removes from every forecast email list each address only this person holds verified, a shared
  team address included, and each entry tied only to their memberships; other entries stay.
