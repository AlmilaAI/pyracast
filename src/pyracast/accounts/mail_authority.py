from collections.abc import Collection

from allauth.account.models import EmailAddress
from django.db.models import Count, Q
from django.db.models.functions import Collate, Lower


def platform_recipient_keys(keys: Collection[str]) -> set[str]:
    primary = Q(user__is_active=True, user__is_staff=True, user__is_superuser=True, primary=True)
    return set(
        EmailAddress.objects.filter(verified=True)
        .annotate(address_key=Lower(Collate("email", "C")))
        .filter(address_key__in=keys)
        .values("address_key")
        .annotate(owners=Count("pk"), administrators=Count("pk", filter=primary))
        .filter(owners=1, administrators=1)
        .values_list("address_key", flat=True)
    )
