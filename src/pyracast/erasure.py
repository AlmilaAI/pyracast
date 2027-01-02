import re
from collections import Counter
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from functools import reduce
from operator import or_
from typing import Any

from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from allauth.usersessions.models import UserSession
from django.contrib.auth import SESSION_KEY
from django.contrib.auth.models import User
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.db import OperationalError, connection, models, transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.expressions import RawSQL
from django.db.models.functions import Collate, Lower
from django.utils import timezone
from psycopg.errors import DeadlockDetected, LockNotAvailable

from pyracast.accounts.anonymization import anonymized
from pyracast.accounts.anonymization import is_erased as is_erased
from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.authorization import is_platform_admin
from pyracast.accounts.management.operator import OPERATOR_LOCK
from pyracast.accounts.models import (
    MAIL_ADDRESS_KEYS,
    PLANT_NOTICE_MAIL,
    AuthenticationCacheEntry,
    Membership,
    OutboundMail,
    OutboundMailKind,
    Tenant,
    UserActivity,
    UserLanguagePreference,
    WorkspaceInvitation,
    WorkspaceRole,
    WorkspaceTrialRoles,
)
from pyracast.accounts.processes import PROCESSES, PROVIDER_SIGNUP_SESSION_KEY, lock_account
from pyracast.accounts.provider_signup import deferred_profile_names
from pyracast.json_transforms import KT
from pyracast.notifications.models import (
    DeliveryRecipient,
    MailReturn,
    ReminderRecipient,
    ReminderSchedule,
    UnreachableAddress,
)
from pyracast.notifications.recipients import erase_account_recipients, recipient_keys
from pyracast.outreach.models import (
    TRANSMITTED,
    Contact,
    OutreachMail,
    OutreachRecipient,
    ProofRequest,
    WorkspaceCallRecord,
)
from pyracast.outreach.proof_lifecycle import erase_proof
from pyracast.outreach.refusals import address_digest
from pyracast.regions.models import Region

# Mail that names an address the account changed away from or removed, beside its current one.
ADDRESS_HISTORY_MAIL = (OutboundMailKind.EMAIL_CHANGED, OutboundMailKind.EMAIL_DELETED)
# PostgreSQL's built-in full Unicode case mapping. In every database locale it lower-cases and
# case-folds a letter as Python's `str.lower` and `str.casefold` do, for every letter of
# Unicode 16; the authentication cache match below names it in its SQL.
CASE_MAPPING = "pg_unicode_fast"
MAIL_NAMES = ("named_recipient", *(f"named_{key}" for key in MAIL_ADDRESS_KEYS))
# Rows of unexpired sessions read per round trip while looking for pending flows.
SESSION_CHUNK = 500


class ErasureError(Exception):
    pass


class AdministersWorkspaceError(ErasureError):
    def __init__(self, account_id: int, tenant_ids: Sequence[int]) -> None:
        self.tenant_ids = tuple(tenant_ids)
        noun = "workspace" if len(self.tenant_ids) == 1 else "workspaces"
        super().__init__(
            f"Account {account_id} administers {noun} {', '.join(map(str, self.tenant_ids))}. "
            "Assign another administrator or purge each workspace first."
        )


class LastPlatformAdministratorError(ErasureError):
    def __init__(self, account_id: int) -> None:
        super().__init__(
            f"Account {account_id} is the last active platform administrator. Create another "
            "one with bootstrap_admin first."
        )


class ErasedNameTakenError(ErasureError):
    def __init__(self, account_id: int, holder_id: int) -> None:
        super().__init__(
            f"Account {holder_id} holds the username erasure gives account {account_id}. "
            f"Rename account {holder_id} first."
        )


class ErasureInterruptedError(ErasureError):
    def __init__(self, account_id: int) -> None:
        super().__init__(
            f"Erasure of account {account_id} waited for a lock held by concurrent work and "
            "changed nothing. Run it again."
        )


@dataclass(frozen=True)
class Erasure:
    account_id: int
    # Rows deleted or changed, by model label.
    changes: dict[str, int]
    already_erased: bool = False
    platform_administrator: bool = False
    # Addresses of the account that another account held verified when erasure began.
    addresses_left_out: int = 0
    staff: bool = False


def _locked(
    rows: models.QuerySet[Any], field: str = "pk", *, no_key: bool = False
) -> dict[int, Any]:
    """Locks the rows in id order; maps the id of each locked row to its `field`."""
    return dict(
        rows.select_for_update(of=("self",), no_key=no_key).order_by("pk").values_list("pk", field)
    )


def _count(changes: Counter[str], deleted: tuple[int, dict[str, int]]) -> None:
    changes.update({label: count for label, count in deleted[1].items() if count})


def _folded(expression: Any) -> Lower:
    return Lower(Collate(expression, CASE_MAPPING))


def _normalized(values: Collection[object]) -> set[str]:
    # The same rule as `_folded`, on the Python side.
    return {value.strip().lower() for value in values if isinstance(value, str) and value.strip()}


def _holders(account_id: int) -> models.QuerySet[EmailAddress]:
    """Verified address rows of the other accounts. Only such a row makes an address an
    account's: a password sign-up, a provider sign-in without a verified provider address and
    `bootstrap_admin` store the row unverified until a code mailed to it is entered, and an
    account without a row for its `User.email` cannot sign in with it."""
    return EmailAddress.objects.filter(verified=True).exclude(user_id=account_id)


def _unheld(account_id: int, folded: str) -> Q:
    # Evaluated by the statement that locks or deletes the row: an address another account
    # verified while erasure waited for a lock counts as held there.
    held = _holders(account_id).annotate(address=_folded("email")).filter(address=OuterRef(folded))
    return Q(~Exists(held))


def _held_elsewhere(account_id: int, addresses: Collection[str]) -> set[str]:
    return set(
        _holders(account_id)
        .annotate(address=_folded("email"))
        .filter(address__in=addresses)
        .values_list("address", flat=True)
    )


def _naming(account_id: int, addresses: Collection[str]) -> Q:
    # The recipient or a context key that holds an address equals one of the addresses, and no
    # other account holds that address verified.
    return reduce(
        or_, (Q(**{f"{name}__in": addresses}) & _unheld(account_id, name) for name in MAIL_NAMES)
    )


def _mail() -> models.QuerySet[OutboundMail]:
    return OutboundMail.objects.alias(
        named_recipient=_folded("recipient"),
        **{f"named_{key}": _folded(KT(f"context__{key}")) for key in MAIL_ADDRESS_KEYS},
    )


@dataclass(frozen=True)
class IdentityAddresses:
    addresses: set[str]
    left_out: int


def _identity_addresses(account: User) -> IdentityAddresses:
    current = [
        account.email,
        *EmailAddress.objects.filter(user=account).values_list("email", flat=True),
    ]
    tied = ReminderRecipient.objects.filter(
        ties__membership_id__in=Membership.objects.filter(user=account).values("pk")
    ).values_list("address", flat=True)
    found: set[str] = set()
    held: set[str] = set()
    new = _normalized([*current, *tied])
    while new:
        held |= _held_elsewhere(account.pk, new)
        new -= held
        found |= new
        named: set[str] = set()
        for recipient, context in (
            _mail()
            .filter(_naming(account.pk, new), kind__in=ADDRESS_HISTORY_MAIL)
            .values_list("recipient", "context")
        ):
            named |= _normalized([recipient, *(context.get(key) for key in MAIL_ADDRESS_KEYS)])
        new = named - found - held
    return IdentityAddresses(addresses=found, left_out=len(held))


def _refuse_administrator(account_id: int) -> None:
    if administered := list(
        Membership.objects.filter(user_id=account_id, role=WorkspaceRole.ADMIN)
        .order_by("tenant_id")
        .values_list("tenant_id", flat=True)
    ):
        raise AdministersWorkspaceError(account_id, administered)


def _forget_mail(account_id: int, addresses: Collection[str], changes: Counter[str]) -> None:
    invitations = WorkspaceInvitation.objects.alias(folded=_folded("email")).filter(
        Q(folded__in=addresses) & _unheld(account_id, "folded") | Q(accepted_by_id=account_id)
    )
    # Mail before its invitation, each in id order: the order of the mail worker. Each delete
    # applies the guards again: a lock statement that waited for a row still decides on the
    # addresses held when it began.
    plant_notice = Q(kind__in=PLANT_NOTICE_MAIL)
    named = (plant_notice & Q(recipient_user_id=account_id)) | (
        ~plant_notice & (_naming(account_id, addresses) | Q(invitation__in=invitations))
    )
    mail = _locked(_mail().filter(named))
    _count(changes, _mail().filter(named, pk__in=mail).delete())
    # An invitation whose mail was queued after that lock stays: deleting it would delete the
    # mail out of that order.
    unmailed = invitations.exclude(Exists(OutboundMail.objects.filter(invitation=OuterRef("pk"))))
    _count(changes, invitations.filter(pk__in=_locked(unmailed)).delete())
    # The addresses no other account holds verified when this statement runs, as one JSON array.
    holding = RawSQL(
        "jsonb_path_exists(lower(value::text COLLATE pg_unicode_fast)::jsonb, "
        "'lax $.** ? (@ == $addresses)', jsonb_build_object('addresses', "
        "(SELECT coalesce(jsonb_agg(address), '[]') FROM unnest(%s::text[]) AS address "
        "WHERE NOT EXISTS (SELECT FROM account_emailaddress AS held WHERE held.verified "
        "AND held.user_id <> %s AND lower(held.email COLLATE pg_unicode_fast) = address))))",
        [sorted(addresses), account_id],
        output_field=models.BooleanField(),
    )
    _count(changes, AuthenticationCacheEntry.objects.filter(holding).delete())


def _forget_returned_mail(
    account_id: int, memberships: Collection[int], keys: set[str], changes: Counter[str]
) -> None:
    named = Q(key__in=keys - _held_elsewhere(account_id, keys))
    _count(changes, MailReturn.objects.filter(named).delete())
    entries = UnreachableAddress.objects.filter(named | Q(membership_id__in=memberships))
    _count(changes, entries.delete())


def _forget_outreach(account_id: int, addresses: Collection[str], changes: Counter[str]) -> None:
    """A mail that was sent stays: the record its reader may ask for. An unsent mail naming the
    account (alone or shared) is deleted so no personal data stays in its text or recipients."""
    named = Q(folded__in=addresses) & _unheld(account_id, "folded")
    contacts = Contact.objects.alias(folded=_folded("address")).filter(named)
    matching = OutreachRecipient.objects.alias(folded=_folded("address")).filter(
        named | Q(member_id=account_id)
    )
    unsent = (
        OutreachMail.objects.filter(
            pk__in=matching.values("mail_id"),
            transmit_started_at=None,
        )
        # After a restore a mail may count as sent without its marker.
        .exclude(status__in=TRANSMITTED)
    )
    # Lock contacts then mails (the worker's order), then delete mails before contacts so
    # Contact's SET_NULL on OutreachRecipient never locks rows ahead of OutreachMail.
    locked_contacts = _locked(contacts)
    locked_unsent = _locked(unsent)
    _count(changes, unsent.filter(pk__in=locked_unsent).delete())
    _count(changes, contacts.filter(pk__in=locked_contacts).delete())
    _scrub_workspace_notes(account_id, addresses, changes)
    proofs = list(
        ProofRequest.objects.select_for_update()
        .filter(
            requester_email_digest__in={address_digest(a) for a in addresses},
            erased_at=None,
        )
        .order_by("pk")
    )
    if proofs:
        unheld = set(addresses) - _held_elsewhere(account_id, addresses)
        for proof in proofs:
            if proof.requester_email in unheld:
                erase_proof(proof, timezone.now(), reason="account")
                changes["outreach.ProofRequest"] += 1


_ADDRESS_TOKEN = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _extract_addresses(text: str) -> set[str]:
    return {match.group(0).casefold() for match in _ADDRESS_TOKEN.finditer(text)}


def _scrub_workspace_notes(
    account_id: int, addresses: Collection[str], changes: Counter[str]
) -> None:
    if not addresses:
        return
    # Lock WorkspaceTrialRoles before WorkspaceCallRecord to match Tenant CASCADE delete order.
    role_match = reduce(
        or_,
        (
            Q(kgup_filer_label__icontains=address) | Q(outage_reporter_label__icontains=address)
            for address in addresses
        ),
    )
    locked_roles = list(
        WorkspaceTrialRoles.objects.select_for_update().filter(role_match).order_by("pk")
    )
    note_match = reduce(or_, (Q(call_note__icontains=address) for address in addresses))
    locked_records = list(
        WorkspaceCallRecord.objects.select_for_update().filter(note_match).order_by("pk")
    )
    if not locked_roles and not locked_records:
        return
    # Re-evaluate held addresses AFTER acquiring row locks to prevent concurrent verification races.
    unheld = set(addresses) - _held_elsewhere(account_id, addresses)
    if not unheld:
        return
    now = timezone.now()
    for roles in locked_roles:
        filer_hit = not unheld.isdisjoint(_extract_addresses(roles.kgup_filer_label))
        reporter_hit = not unheld.isdisjoint(_extract_addresses(roles.outage_reporter_label))
        if not filer_hit and not reporter_hit:
            continue
        if filer_hit:
            roles.kgup_filer_label = ""
        if reporter_hit:
            roles.outage_reporter_label = ""
        roles.revision += 1
        roles.updated_at = now
        roles.save(
            update_fields=("kgup_filer_label", "outage_reporter_label", "revision", "updated_at")
        )
        changes["accounts.WorkspaceTrialRoles"] += 1
    for record in locked_records:
        if unheld.isdisjoint(_extract_addresses(record.call_note)):
            continue
        record.call_note = ""
        record.revision += 1
        record.updated_at = now
        record.save(update_fields=("call_note", "revision", "updated_at"))
        changes["outreach.WorkspaceCallRecord"] += 1


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value.strip().lower()
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _name(value: object) -> str:
    return value.strip().casefold() if isinstance(value, str) else ""


def _signs_up_as(data: dict[str, Any], account: User) -> bool:
    names = (_name(account.first_name), _name(account.last_name))
    if not all(names):
        return False
    pending = data.get(PROVIDER_SIGNUP_SESSION_KEY)
    user = pending.get("user") if isinstance(pending, dict) else None
    if (
        isinstance(user, dict)
        and (_name(user.get("first_name")), _name(user.get("last_name"))) == names
    ):
        return True
    deferred = deferred_profile_names(data)
    return deferred is not None and (_name(deferred[0]), _name(deferred[1])) == names


def _holds_flow_of(data: dict[str, Any], account: User, addresses: Collection[str]) -> bool:
    """Signed in as the account or holding a pending process of it, holding one of its
    addresses, or a pending provider sign-up under its first and last name that names no other
    account."""
    accounts = (
        process.account(value)
        for process in PROCESSES
        if isinstance(value := data.get(process.session_key), dict)
    )
    owners = {str(owner) for owner in accounts if owner is not None}
    if (signed_in := data.get(SESSION_KEY)) is not None:
        owners.add(str(signed_in))
    if str(account.pk) in owners or not set(addresses).isdisjoint(_strings(data)):
        return True
    return not owners and _signs_up_as(data, account)


def _forget_sessions(account: User, addresses: Collection[str], changes: Counter[str]) -> None:
    keys = set(UserSession.objects.filter(user=account).values_list("session_key", flat=True))
    # Sessions are matched outside SQL, so the held addresses are read again just before.
    addresses = set(addresses) - _held_elsewhere(account.pk, addresses)
    # A session without a device row has no signed-in account but may hold a pending flow of the
    # person (a reset, a verification, a provider sign-up): every unexpired one is read once.
    store = SessionStore()
    unbound = (
        Session.objects.filter(expire_date__gt=timezone.now())
        .exclude(session_key__in=UserSession.objects.values("session_key"))
        .values_list("session_key", "session_data")
    )
    keys |= {
        key
        for key, data in unbound.iterator(chunk_size=SESSION_CHUNK)
        if _holds_flow_of(store.decode(data), account, addresses)
    }
    _count(changes, Session.objects.filter(session_key__in=keys).delete())


def _forget_identity(account_id: int, changes: Counter[str]) -> None:
    for rows in (
        UserSession,
        EmailAddress,
        SocialAccount,
        Authenticator,
        Membership,
        UserActivity,
        UserLanguagePreference,
        User.groups.through,
        User.user_permissions.through,
    ):
        _count(changes, rows._default_manager.filter(user_id=account_id).delete())


def _anonymize(account: User) -> None:
    for field, value in anonymized(account.pk).items():
        setattr(account, field, value)
    account.set_unusable_password()
    account.save()


def _erase(account_id: int) -> Erasure:
    # The operator lock serializes this with the commands that grant the platform role.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [OPERATOR_LOCK])
    lock_account(account_id)
    account = User.objects.get(pk=account_id)
    if is_erased(account):
        return Erasure(account_id, {}, already_erased=True)
    username = anonymized(account_id)["username"]
    if holder := User.objects.filter(username=username).exclude(pk=account_id).first():
        raise ErasedNameTakenError(account_id, holder.pk)
    administrator = is_platform_admin(account)
    if (
        administrator
        and not User.objects.filter(is_active=True, is_staff=True, is_superuser=True)
        .exclude(pk=account_id)
        .exists()
    ):
        raise LastPlatformAdministratorError(account_id)
    addresses = _identity_addresses(account)
    keys = recipient_keys(
        EmailAddress.objects.filter(user=account, verified=True).values_list("email", flat=True)
    )
    memberships = dict(Membership.objects.filter(user_id=account_id).values_list("pk", "tenant_id"))
    entries = ReminderRecipient.objects.filter(
        Q(key__in=keys) | Q(ties__membership_id__in=memberships)
    ).values("schedule__region_id")
    delivered = DeliveryRecipient.objects.filter(key__in=keys).values(
        "delivery__schedule__region_id"
    )
    stopped_keys = keys | recipient_keys(addresses.addresses)
    stopped = ReminderSchedule.objects.filter(stopped_recipients__overlap=sorted(stopped_keys))
    regions = Region.objects.filter(
        Q(tenant_id__in=memberships.values())
        | Q(pk__in=entries)
        | Q(pk__in=delivered)
        | Q(pk__in=stopped.values("region_id"))
    ).values("pk")
    # Workspaces before their regions, the order of administrator changes, member removals
    # and reminder writers: an administrator assignment that commits first is seen below. A
    # region is locked only with its workspace. Erasure never deletes or rekeys either, so
    # both are locked without the key: a foreign-key check on one must not wait for it.
    workspaces = _locked(
        Tenant.objects.filter(
            Q(pk__in=Membership.objects.filter(user_id=account_id).values("tenant_id"))
            | Q(pk__in=Region.objects.filter(pk__in=regions).values("tenant_id"))
            | Q(pk__in=UnreachableAddress.objects.filter(key__in=stopped_keys).values("tenant_id"))
        ),
        no_key=True,
    )
    _refuse_administrator(account_id)
    locked_regions = _locked(
        Region.objects.filter(pk__in=regions, tenant_id__in=list(workspaces)), no_key=True
    )
    changes: Counter[str] = Counter()
    changes.update(
        erase_account_recipients(account_id, memberships, list(locked_regions), keys, stopped_keys)
    )
    _forget_returned_mail(account_id, memberships, stopped_keys, changes)
    _forget_mail(account_id, addresses.addresses, changes)
    _forget_outreach(account_id, addresses.addresses, changes)
    _forget_sessions(account, addresses.addresses, changes)
    _forget_identity(account_id, changes)
    staff = account.is_staff or account.is_superuser
    _anonymize(account)
    changes["auth.User"] += 1
    record_security_event(SecurityEvent.ACCOUNT_ERASED, target_id=account_id)
    return Erasure(
        account_id,
        dict(sorted(changes.items())),
        platform_administrator=administrator,
        staff=staff,
        addresses_left_out=addresses.left_out,
    )


def erase_account(account_id: int, *, execute: bool) -> Erasure:
    """Anonymize the account in place. A dry run rolls back the same work to report its counts."""
    if is_erased(User.objects.get(pk=account_id)):
        return Erasure(account_id, {}, already_erased=True)
    # Refused before any lock, so a refused erasure waits for no account or workspace.
    _refuse_administrator(account_id)
    try:
        with transaction.atomic():
            erasure = _erase(account_id)
            if not execute:
                transaction.set_rollback(True)
    except OperationalError as error:
        if isinstance(error.__cause__, DeadlockDetected | LockNotAvailable):
            raise ErasureInterruptedError(account_id) from None
        raise
    return erasure
