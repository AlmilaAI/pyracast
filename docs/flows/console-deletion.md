# Deletion in the console

How operators delete plants and workspaces, bring them back or delete them for good, and what stays
of a final deletion. The bin and the purge of a plant: [recycle bin](plant-trash-and-restore.md).

## Where

- `src/pyracast/platform_admin/deletion.py` — the console pages.
- `src/pyracast/workspace_deletion.py` — a workspace with all its plants, in one act.
- `src/pyracast/trash.py` — one plant, `purge_now`, and what an offer keeps.
- `src/pyracast/deletion_record.py` — what stays of a final deletion.

## How it works

1. **Workspace:** `delete_workspace` bins every plant with the workspace's own
   `Tenant.deleted_at`; a plant binned before keeps its date and is not brought back with the
   others. Members lose the workspace at once and keep their memberships for the restore. Open
   invitations, feed tokens and support visits end for good.
2. **Purge:** `purge_bin` finds due plants and workspaces in one query. A due workspace marks its
   plants for the next cycles and leaves once the last of them is gone. Offers, invoices and sent
   mail stay.
3. **Delete permanently now:** `purge_now` and `purge_workspace_now` only set the purge mark; the
   same cycle does the work. The page asks for the name with its number, who asked, and a passkey
   confirmation, which `final_act` uses up: the next final act asks again.

## Must hold

- **Record of a final deletion:** written with the purge mark, before anything is gone, so an
  interrupted purge leaves exactly one per plant. It is a console `LogEntry` plus a `data_deleted`
  security line, nothing trims it, and it is listed under Settings. It keeps the plant's and the
  firm's name, who asked, counts and score sums; no member, coordinate or EIC. Who asked is
  operator-only: it travels in the console's history, never in `AuditEvent`.
- **Accepted offers:** a running accepted offer refuses every deletion by us, never the firm's own.
  One accepted while the bin holds what we deleted moves the purge to the end of the offer; the
  console names the offer. An offer typed without a plant is matched by its names, in the bin too.
- **Open offers:** a purge first waits for an answer that is being recorded, then looks for a
  running offer. Its mark closes the offers of the plant; a later yes is refused.
- **Plants deleted with a workspace leave only with it:** the purge of plants passes over them
  until the workspace's own purge has marked them, so no workspace is restored without them.
- **A deleted workspace changes only by its restore or its final deletion:** a change of the
  workspace itself starts with `lock_live_workspace`, one of its plants with
  `authorize_under_lock`; both look under the workspace's lock and refuse operators too. A support
  visit is over while its workspace is deleted and stays over after the restore. The clean-up of
  abandoned sign-ups keeps the account of a deleted workspace. A new way into a workspace must read
  `active_workspace`; a new link to `Tenant` needs a rule in `workspace_deletion.py`.
- **Lock order:** operator, support visits, workspace, locations, plants.
