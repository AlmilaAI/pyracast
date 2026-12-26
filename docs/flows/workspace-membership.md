# Workspaces and members

Joining, opening, leaving and leading a workspace; owned by `src/pyracast/accounts/`,
`src/pyracast/regions/workspaces.py` and the console forms in `src/pyracast/platform_admin/tenants.py`.

## Leading and opening workspaces
- Any signed-in customer account may belong to and administer several workspaces, with no maximum on
  memberships or administered workspaces.
- Sign-up makes its signer administrator of a new workspace. A signed-in customer account may also open
  another one, becoming its administrator in one transaction through the same creation path and with the same
  name rule. Platform accounts and support visits are refused.
- One state-based guard bounds self-opening (`MAX_UNAPPROVED_ADMINISTERED_WORKSPACES` in
  `src/pyracast/regions/workspaces.py`): counted under the account lock, it limits the self-opened workspaces
  an account administers that have no active location approved at its current revision. Workspaces with an
  approved location, viewer memberships, and workspaces whose administration came via console invitation or
  platform reassignment never count.
- Otherwise only the console invites an administrator, and only while the workspace has none; customers
  invite members only.
- Only the console changes the administrator, to another active member, refusing if it changed since the
  form opened. The change closes the workspace's open invitations and mails both people.
- The console never creates accounts: people join only by accepting an invitation. A platform account can
  never be a member, so the console refuses the operator's own addresses.

## Invitations
- An invitation is single-use and expires a fixed time after issue
  (`pyracast.accounts.invitations.INVITATION_LIFETIME`); a new one to the same address supersedes it.
- Budgets in `src/pyracast/accounts/invitations.py` count mail sent, so cancelled, superseded and accepted
  invitations count too; a reissue after a failed or uncertain mail skips only the resend budget. An
  address has a daily budget per workspace, so a second workspace can invite it the same day. Workspaces
  without an active plant approved at its current revision also share a cross-workspace daily recipient
  budget and one common hourly and daily invitation budget (20 an hour, 100 a day); reaching that common
  budget writes a `mail_budget_reached` security event. Invitations from workspaces with an approved plant
  and from platform administrators stay outside both shared budgets.
- The mailer mints the token while composing and stores only its digest. The link carries it in the URL
  fragment, so it never reaches a server log.
- The mail language is the console's choice, else the inviter's saved language, else the request's.
- Acceptance needs no role, only a signed-in active account holding a verified address equal to the invited
  one; signing up with a token creates the account only. A refused platform account leaves it open.
- An unknown, expired or closed token, or one another account used, gets one identical answer.

## Removing a member
- The administrator can never be removed. Removing a non-member succeeds and records nothing; a removed
  member loses access at the next request ([ARCHITECTURE](../ARCHITECTURE.md#tenancy-and-authorization)).
- Removal keeps the account and the workspace data. It closes invitations to every stored address of the
  person, verified or not; forecast email loses only entries tied to that membership alone and verified
  addresses no other account holds.
- Forecast email ties, change-request authorship and unread outcomes belong to the membership row, so a
  person invited again starts fresh; an administrator change keeps the row.
