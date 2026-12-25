from django.http import HttpRequest

from pyracast.accounts.processes import holds_authority
from pyracast.accounts.security import CONSOLE_PROOF, has_mfa_evidence, has_passkey_evidence


def has_console_proof(request: HttpRequest) -> bool:
    return has_mfa_evidence(request, within=CONSOLE_PROOF) and holds_authority(request)


def has_console_passkey_proof(request: HttpRequest) -> bool:
    return has_passkey_evidence(request, within=CONSOLE_PROOF) and holds_authority(request)
