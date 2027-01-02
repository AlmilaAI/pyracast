# Workspaces and members

Opening workspaces, inviting and removing members, and reassigning workspace administrators.
Shared lock and tenancy boundaries live in
[ARCHITECTURE.md](../ARCHITECTURE.md#tenancy-and-authorization).

## Where

- `src/pyracast/accounts/operations.py`, `invitations.py` — administrator reassignment, member
  removal, single-use invitations and mail budgets.
- `src/pyracast/accounts/feed_tokens.py`, `src/pyracast/accounts/models.py` —
  `PortfolioFeedToken` revocation and `Membership` cascade.
- `src/pyracast/regions/workspaces.py` — workspace creation and
  `MAX_UNAPPROVED_ADMINISTERED_WORKSPACES`.
- `src/pyracast/api/workspaces.py`, `src/pyracast/platform_admin/tenants.py` — API and console
  endpoints.

## How it works

1. Any signed-in customer account may belong to and administer multiple workspaces. Sign-up or
   self-opening creates a workspace and makes the caller its administrator in one transaction
   (platform accounts and support visits are refused).
2. Customers invite members only. Only the console invites an administrator (when the workspace
   has none) or reassigns administration to another active member; the console never creates
   accounts.
3. Invitation emails mint a single-use token (storing only its digest) and place it in the URL
   fragment so it never enters server logs. Acceptance requires only a signed-in active account
   holding a verified matching address; signing up with an invitation token creates the account
   only.

## Must hold

- **Self-opening quota:** `MAX_UNAPPROVED_ADMINISTERED_WORKSPACES` in `workspaces.py` (counted
  under the account lock) bounds self-opened administered workspaces that lack an active
  location approved at its current revision. Approved workspaces, viewer memberships and
  console-assigned workspaces do not count.
- **Administrator reassignment:** console reassignment (`reassign_workspace_admin` in
  `accounts/operations.py`) refuses stale `expected_admin_id`, closes open invitations,
  immediately revokes all active `PortfolioFeedToken`s of the outgoing administrator
  (`reason="administrator_changed"`), and mails both people. A platform account can never be a
  workspace member.
- **Invitation budgets, idempotency and privacy:** `accounts/invitations.py` sets
  `INVITATION_LIFETIME`, per-workspace recipient budgets, and shared hourly/daily
  unapproved-workspace budgets (`UNAPPROVED_HOURLY`, `UNAPPROVED_DAILY`; exhaustion logs
  `mail_budget_reached`). Approved workspaces and platform administrators stay outside shared
  unapproved budgets. Reissuing after a failed or uncertain send skips only the resend budget.
  If the account that accepted an invitation is still a member, retrying acceptance returns the
  existing membership; unknown, expired, closed tokens or tokens used by another account return
  one identical refusal. A refused platform account leaves the invitation open. Mail language
  is console choice, else inviter's language, else request's.
- **Member removal:** the workspace administrator can never be removed. Removing a non-member
  is a no-op; removing a member revokes access on the next request, closes invitations to all
  stored addresses of that person, cascades any `PortfolioFeedToken` rows via `Membership`, and
  strips forecast-email entries tied only to that membership or unheld verified addresses.
  Because forecast-email ties, change-request authorship and unread outcomes attach to the
  `Membership` row, re-inviting a removed person starts fresh; admin reassignment keeps the
  row. Removal also ends what an [unreachable address](returned-email.md) of that person waited for.
