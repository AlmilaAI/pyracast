# Support visit

A platform administrator opens one workspace from the console for a fixed time and acts as its administrator:
`src/pyracast/accounts/support.py`, `src/pyracast/api/permissions.py`.

- Opening needs a reason and a fresh confirmation; an account holds one open visit, and it ends on Leave, at
  its deadline, on sign-out or when the account loses platform rights or its second factor. A database
  restore that holds work ends every open visit and session
  ([backups](host-supervision-and-alerting.md#backups)).
- Access is decided by method: reads pass, other methods only while editing is on, and routes a member uses
  for themself never. A new workspace route therefore needs only its ordinary policy.
- In Settings, a support visit sees the workspace administrator's EIC code panel: reads pass, writes pass only
  while editing is on and are refused with `SUPPORT_READ_ONLY` otherwise. Ordinary code changes on an approved
  plant happen in an editing visit, never confirming a mistyped-looking code.
- Retrying confirmation checks current visit access and editing permission under lock before returning
  a previous result. A replay records no second change.
- During a visit, every console session of that operator loses access to the code holder and to console
  connection and reconnection actions. Workspace confirmation stays local and requires editing.
- Editing needs an enrolled passkey and a passkey confirmation inside the confirmation window.
- A change is recorded with it, in one transaction, by method, resource and site only. Customers see
  Pyracast support as the actor and no email names who acted. Visit records are never deleted; a visit keeps
  nothing on the device.
