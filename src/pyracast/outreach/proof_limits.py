from ipaddress import IPv6Address, IPv6Network, ip_address

from django.core.cache import caches
from django.db import DatabaseError

from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.cache import AuthenticationCache
from pyracast.errors import DomainError, ErrorCode

_READ_WINDOW = 300
_FAILURE_LIMIT = 20


def _network(client_ip: str | None) -> str | IPv6Network:
    if not client_ip:
        return "unknown"
    address = ip_address(client_ip)
    if isinstance(address, IPv6Address):
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return IPv6Network((address, 64), strict=False)
    return str(address)


def _cache() -> AuthenticationCache:
    cache = caches["default"]
    if not isinstance(cache, AuthenticationCache):
        raise DomainError(ErrorCode.BUSY, status=503)
    return cache


def _charge(
    scope: str,
    limit: int,
    seconds: int,
    client_ip: str | None,
    subject: str | int | IPv6Network | None = None,
) -> None:
    key = f"proof:{scope}" if subject is None else f"proof:{scope}:{subject}"
    try:
        count, wait = _cache().increment_window(key, window_seconds=seconds)
    except DatabaseError as error:
        raise DomainError(ErrorCode.BUSY, status=503) from error
    if scope == "req:global" and count == limit:
        record_security_event(SecurityEvent.PROOF_INTAKE_FULL)
    if count > limit:
        record_security_event(
            SecurityEvent.PROOF_REQUEST_LIMITED, client_ip=client_ip, reason=scope
        )
        raise DomainError(ErrorCode.THROTTLED, status=429, retry_after=wait)


def charge_submission(client_ip: str | None) -> None:
    network = _network(client_ip)
    _charge("req:ip", 20, 3600, client_ip, network)
    _charge("req:ipd", 50, 86400, client_ip, network)
    if isinstance(network, IPv6Network):
        _charge("req:ipv6-48", 200, 86400, client_ip, network.supernet(new_prefix=48))
    _charge("req:global", 2_000, 86400, client_ip)


def check_failure_limit(client_ip: str | None) -> None:
    try:
        window = _cache().get_window(f"proof:fail:{_network(client_ip)}")
    except DatabaseError as error:
        raise DomainError(ErrorCode.BUSY, status=503) from error
    if window is not None and window[0] >= _FAILURE_LIMIT:
        raise DomainError(ErrorCode.THROTTLED, status=429, retry_after=window[1])


def charge_failure(client_ip: str | None) -> None:
    _charge("fail", _FAILURE_LIMIT, _READ_WINDOW, client_ip, _network(client_ip))


def charge_read(client_ip: str | None, request_id: int) -> None:
    _charge("read:ip", 60, _READ_WINDOW, client_ip, _network(client_ip))
    _charge("read:tok", 30, _READ_WINDOW, client_ip, request_id)
