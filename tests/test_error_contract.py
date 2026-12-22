import http.client
import json
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.contrib.sessions.exceptions import SessionInterrupted
from django.db import OperationalError
from django.test import Client, override_settings
from django.utils import timezone
from django.utils.translation import gettext
from psycopg.errors import DeadlockDetected, LockNotAvailable, QueryCanceled
from rest_framework.exceptions import APIException, Throttled

from pyracast import maintenance
from pyracast.accounts import session_lock
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.api.session import SessionView
from pyracast.connections.contracts import ProviderError
from pyracast.forecasts.quota import QuotaExceededError, RequestDeferredError
from tests.support.auth_lifecycle import PASSWORD
from tests.support.plant_operations import make_plant
from tests.support.step_up import with_proof

pytestmark = pytest.mark.django_db(databases=["default", "auth_cache"])
OPENAPI = Path(__file__).resolve().parents[1] / "web" / "openapi.json"
ALLAUTH = "/api/auth/browser/v1/"

type Trigger = Callable[[pytest.MonkeyPatch, str], Any]


@dataclass(frozen=True)
class Case:
    status: int
    en: str
    tr: str
    trigger: Trigger
    fields: tuple[str, ...] = ()
    retry_after: int | None = None
    request_id: bool = False
    authenticate: str | None = None


def language(value: str) -> dict[str, str]:
    return {"Accept-Language": value}


def raising(factory: Callable[[], BaseException]) -> Trigger:
    def trigger(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
        def fail(*args: object, **kwargs: object) -> None:
            raise factory()

        monkeypatch.setattr(SessionView, "get", fail)
        return Client(raise_request_exception=False).get("/api/session/", headers=language(accept))

    return trigger


def domain(kind: str, code: str, **options: Any) -> Trigger:
    def factory() -> BaseException:
        from pyracast import errors

        error_type: type[BaseException] = getattr(errors, kind)
        return error_type(errors.ErrorCode(code), **options)

    return raising(factory)


def limit_refusal(
    code: str,
    text: str,
    limit: int,
    field: str | None = None,
    *,
    kind: str = "DomainError",
    **params: object,
) -> Trigger:
    def factory() -> BaseException:
        from pyracast import errors

        error_type: type[errors.DomainError] = getattr(errors, kind)
        message = gettext(text) % {"limit": limit, **params}
        return error_type(errors.ErrorCode(code), message, field=field)

    return raising(factory)


def database(cause: type[Exception]) -> Trigger:
    def factory() -> BaseException:
        error = OperationalError("private database detail")
        error.__cause__ = cause("private cause detail")
        return error

    return raising(factory)


def ended_support_visit(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    client, tenant = signed_in(None)
    return client.get(
        f"/api/tenants/{tenant.pk}/sites/",
        headers={**language(accept), "X-Support-Visit": "1"},
    )


def signed_in(role: str | None) -> tuple[Client, Tenant]:
    tenant = Tenant.objects.create(name="Workspace")
    user = User.objects.create_user(username="person", email="person@example.com")
    if role is not None:
        Membership.objects.create(tenant=tenant, user=user, role=role)
    client = Client()
    client.force_login(user)
    return client, tenant


def members_page(role: str | None) -> Trigger:
    def trigger(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
        client, tenant = signed_in(role)
        return client.get(f"/api/tenants/{tenant.pk}/members/", headers=language(accept))

    return trigger


def invalid_language(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    return Client().post(
        "/api/session/language/",
        {"language": "xx"},
        content_type="application/json",
        headers=language(accept),
    )


def too_many_fields(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    with override_settings(DATA_UPLOAD_MAX_NUMBER_FIELDS=3):
        return Client(raise_request_exception=False).post(
            "/api/auth/browser/v1/auth/provider/redirect",
            {f"field{index}": "x" for index in range(4)},
            headers=language(accept),
        )


def interrupted_session(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    @contextmanager
    def interrupted(session_key: str) -> Iterator[None]:
        yield
        raise SessionInterrupted("The session serialization lock was lost.")

    monkeypatch.setattr(session_lock, "serialize_session", interrupted)
    client = Client()
    client.cookies["sessionid"] = "a" * 32
    return client.get("/api/session/", headers=language(accept))


def busy(session_key: str) -> Iterator[None]:
    raise session_lock.SessionBusyError


def busy_session(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    monkeypatch.setattr(session_lock, "serialize_session", busy)
    client = Client()
    client.cookies["sessionid"] = "a" * 32
    return client.get("/api/session/", headers=language(accept))


@dataclass(frozen=True)
class NoticeResponse:
    status_code: int
    headers: Message
    content: bytes

    def __getitem__(self, name: str) -> str:
        value = self.headers[name]
        if value is None:
            raise KeyError(name)
        return value

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self.headers


def maintenance_notice(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    return gateway_answer("/api", accept)


def oversized_body_refusal(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    return gateway_answer("/api/413", accept)


def gateway_answer(path: str, accept: str) -> Any:
    server = maintenance.server("127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    try:
        connection.request("GET", path, headers={"Accept": "*/*", **language(accept)})
        answer = connection.getresponse()
        return NoticeResponse(answer.status, answer.headers, answer.read())
    finally:
        connection.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def anonymous_tenants(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    return Client().get("/api/tenants/", headers=language(accept))


def missing_csrf_token(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    return Client(enforce_csrf_checks=True).post(
        "/api/session/language/",
        {"language": "tr"},
        content_type="application/json",
        headers=language(accept),
    )


def privileged_enrollment(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    staff = User.objects.create_user(username="operator", is_staff=True)
    client = Client()
    client.force_login(staff)
    return client.get("/api/auth/browser/v1/account/authenticators/totp", headers=language(accept))


def forged_proxy_headers(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    with override_settings(PYRACAST_TRUST_PROXY=True, PYRACAST_TRUSTED_PROXY_CIDRS=["10.0.0.0/24"]):
        return Client(REMOTE_ADDR="10.0.0.7").get(
            "/api/session/",
            HTTP_X_FORWARDED_PROTO="https",
            HTTP_X_REAL_IP="not-an-address",
            headers=language(accept),
        )


def another_session(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    return Client().get(
        "/api/tenants/", headers={"X-Session-Tag": "tag-of-another-session", **language(accept)}
    )


def unknown_path(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    return Client().get("/api/does-not-exist/", headers=language(accept))


def unsupported_method(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    return Client().put("/api/session/", headers=language(accept))


def unsupported_format(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    return Client().get("/api/session/", headers={"Accept": "application/xml", **language(accept)})


def form_encoded(monkeypatch: pytest.MonkeyPatch, accept: str) -> Any:
    return Client().post("/api/session/language/", {"language": "tr"}, headers=language(accept))


def status_only(status: int) -> Callable[[], BaseException]:
    def factory() -> BaseException:
        error = APIException()
        error.status_code = status
        return error

    return factory


def deferred_provider() -> BaseException:
    return RequestDeferredError(timezone.now() + timedelta(seconds=30, milliseconds=500))


CASES: dict[str, Case] = {
    "invalid_request": Case(
        400,
        "Check the highlighted values and try again.",
        "İşaretli değerleri kontrol edip tekrar deneyin.",
        invalid_language,
        fields=("language",),
    ),
    "bad_request": Case(
        400,
        "Something went wrong. Try again.",
        "Bir sorun oluştu. Tekrar deneyin.",
        too_many_fields,
    ),
    "session_ended": Case(
        400,
        "Sign in again.",
        "Yeniden giriş yap\u0131n.",
        interrupted_session,
    ),
    "session_changed": Case(
        409,
        "Sign in again.",
        "Yeniden giriş yap\u0131n.",
        another_session,
    ),
    "not_authenticated": Case(
        401,
        "Sign in to continue.",
        "Devam etmek için giriş yap\u0131n.",
        anonymous_tenants,
        authenticate="Session",
    ),
    "csrf_failed": Case(
        403,
        "This form is out of date. Copy what you typed, reload the page and try again.",
        "Bu form güncel değil. Yazd\u0131klar\u0131n\u0131z\u0131 kopyalay\u0131n, sayfay\u0131 "
        "yenileyin ve tekrar deneyin.",
        missing_csrf_token,
    ),
    "permission_denied": Case(
        403,
        "You do not have permission for this action.",
        "Bu işlem için yetkiniz yok.",
        privileged_enrollment,
    ),
    "invalid_proxy_headers": Case(
        403,
        "Something went wrong. Try again.",
        "Bir sorun oluştu. Tekrar deneyin.",
        forged_proxy_headers,
    ),
    "membership_required": Case(
        403,
        "You are not a member of this workspace.",
        "Bu çal\u0131şma alan\u0131n\u0131n üyesi değilsiniz.",
        members_page(None),
    ),
    "support_ended": Case(
        403,
        "Support visit ended.",
        "Destek ziyareti sona erdi.",
        ended_support_visit,
    ),
    "support_read_only": Case(
        403,
        "Editing is off. Turn it on, then try again.",
        "Düzenleme kapal\u0131. Aç\u0131p yeniden deneyin.",
        domain("ForbiddenError", "support_read_only"),
    ),
    "passkey_required": Case(
        403,
        "Add a passkey in the console to make changes.",
        "Değişiklik yapmak için konsolda bir geçiş anahtar\u0131 ekleyin.",
        domain("ForbiddenError", "passkey_required"),
    ),
    "workspace_admin_required": Case(
        403,
        "Only the workspace administrator can do this.",
        "Bunu yaln\u0131zca çal\u0131şma alan\u0131 yöneticisi yapabilir.",
        members_page(WorkspaceRole.VIEWER),
    ),
    "admin_edits_directly": Case(
        403,
        "As the workspace administrator, make this change directly.",
        "Çal\u0131şma alan\u0131 yöneticisi olarak bu değişikliği doğrudan yap\u0131n.",
        domain("ForbiddenError", "admin_edits_directly"),
    ),
    "platform_admin_required": Case(
        403,
        "Only Pyracast can do this.",
        "Bunu yaln\u0131zca Pyracast yapabilir.",
        domain("ForbiddenError", "platform_admin_required"),
    ),
    "invitation_email_unverified": Case(
        403,
        "Verify the invited email address before accepting.",
        "Daveti kabul etmeden önce davet edilen e-posta adresini doğrulay\u0131n.",
        domain("ForbiddenError", "invitation_email_unverified"),
    ),
    "not_found": Case(
        404, "The requested item was not found.", "İstenen öğe bulunamad\u0131.", unknown_path
    ),
    "method_not_allowed": Case(
        405,
        "Something went wrong. Try again.",
        "Bir sorun oluştu. Tekrar deneyin.",
        unsupported_method,
    ),
    "not_acceptable": Case(
        406,
        "Something went wrong. Try again.",
        "Bir sorun oluştu. Tekrar deneyin.",
        unsupported_format,
    ),
    "unsupported_media_type": Case(
        415, "Something went wrong. Try again.", "Bir sorun oluştu. Tekrar deneyin.", form_encoded
    ),
    "conflict": Case(
        409,
        "Something changed in the meantime. Check the current values and try again.",
        "Bu arada bir değişiklik oldu. Güncel değerleri kontrol edip tekrar deneyin.",
        raising(status_only(409)),
    ),
    "throttled": Case(
        429,
        "Too many attempts in a short time. Wait a moment and try again.",
        "K\u0131sa sürede çok fazla deneme yap\u0131ld\u0131. Biraz bekleyip tekrar deneyin.",
        raising(lambda: Throttled(wait=7)),
        retry_after=7,
    ),
    "session_busy": Case(
        429,
        "This could not be done right now. Try again in a moment.",
        "Şu anda yap\u0131lamad\u0131. Biraz sonra tekrar deneyin.",
        busy_session,
        retry_after=1,
    ),
    "invitation_rate_limited": Case(
        429,
        "Too many invitations were sent. Try again later.",
        "Çok fazla davet gönderildi. Daha sonra tekrar deneyin.",
        domain("DomainError", "invitation_rate_limited", status=429, retry_after=60),
        retry_after=60,
    ),
    "provider_throttled": Case(
        429,
        "Forecast update delayed. Pyracast will try again.",
        "Tahmin güncellemesi gecikti. Pyracast yeniden deneyecek.",
        raising(deferred_provider),
        retry_after=31,
    ),
    "quota_exhausted": Case(
        429,
        "Forecast update delayed. Pyracast will try again.",
        "Tahmin güncellemesi gecikti. Pyracast yeniden deneyecek.",
        raising(QuotaExceededError),
    ),
    "server_error": Case(
        500,
        "Something went wrong. Try again.",
        "Bir sorun oluştu. Tekrar deneyin.",
        raising(lambda: RuntimeError("private failure detail")),
        request_id=True,
    ),
    "provider_unavailable": Case(
        503,
        "Forecast update delayed. Pyracast will try again.",
        "Tahmin güncellemesi gecikti. Pyracast yeniden deneyecek.",
        raising(lambda: ProviderError("timeout")),
    ),
    "busy": Case(
        503,
        "This could not be saved right now. Try again in a moment.",
        "Şu anda kaydedilemedi. Biraz sonra tekrar deneyin.",
        database(LockNotAvailable),
        retry_after=1,
    ),
    "database_conflict": Case(
        503,
        "This could not be saved right now. Try again in a moment.",
        "Şu anda kaydedilemedi. Biraz sonra tekrar deneyin.",
        database(DeadlockDetected),
        retry_after=1,
    ),
    "request_timeout": Case(
        503,
        "This took too long. Try again later.",
        "\u0130şlem çok uzun sürdü. Daha sonra tekrar deneyin.",
        database(QueryCanceled),
        request_id=True,
    ),
    "provider_authentication_failed": Case(
        503,
        "No new forecast data is arriving for this plant.",
        "Bu santral için yeni tahmin verisi gelmiyor.",
        raising(lambda: RequestDeferredError(None)),
    ),
    "maintenance": Case(
        503,
        "Pyracast is being updated. Try again in a minute; your data is safe.",
        "Pyracast güncelleniyor. Bir dakika sonra yeniden deneyin; verileriniz güvende.",
        maintenance_notice,
        retry_after=60,
    ),
    "request_too_large": Case(
        413,
        "Something went wrong. Try again.",
        "Bir sorun oluştu. Tekrar deneyin.",
        oversized_body_refusal,
    ),
    "forecast_sources_changed": Case(
        503,
        "The forecast data changed while loading. Try again.",
        "Tahmin verisi yüklenirken değişti. Tekrar deneyin.",
        domain("BusyError", "forecast_sources_changed"),
        retry_after=1,
    ),
    "configuration_unavailable": Case(
        400,
        "This plant has no current technical details.",
        "Bu santralin geçerli teknik bilgileri yok.",
        domain("DomainError", "configuration_unavailable"),
    ),
    "location_already_has_plant": Case(
        400,
        "This location already has an active plant. Open the existing plant.",
        "Bu konumda zaten etkin bir santral var. Mevcut santrali aç\u0131n.",
        domain("DomainError", "location_already_has_plant"),
    ),
    "plant_submission_required": Case(
        400,
        "Complete the plant's technical details before sending it for approval.",
        "Santrali onaya göndermeden önce teknik bilgilerini tamamlay\u0131n.",
        domain("DomainError", "plant_submission_required"),
    ),
    "estimated_actuals_unavailable": Case(
        400,
        "Production cannot be entered for this time range yet.",
        "Bu zaman aral\u0131ğ\u0131 için üretim henüz girilemiyor.",
        domain("DomainError", "estimated_actuals_unavailable"),
    ),
    "location_unchanged": Case(
        400,
        "Enter a location different from the current location.",
        "Mevcut konumdan farkl\u0131 bir konum girin.",
        domain("DomainError", "location_unchanged"),
    ),
    "location_already_exists": Case(
        400,
        "This workspace already has a plant at this location. Open the existing plant.",
        "Bu konumdaki santral çal\u0131şma alan\u0131n\u0131zda zaten var. Mevcut santrali "
        "aç\u0131n.",
        domain("DomainError", "location_already_exists"),
    ),
    "calculation_out_of_range": Case(
        400,
        "The forecast for this day could not be calculated.",
        "Bu günün tahmini hesaplanamad\u0131.",
        domain("DomainError", "calculation_out_of_range"),
    ),
    "trash_retention_expired": Case(
        400,
        "The restore period has ended.",
        "Geri yükleme süresi doldu.",
        domain("DomainError", "trash_retention_expired"),
    ),
    "date_out_of_range": Case(
        400,
        "The selected data is not available for this date. Choose another date.",
        "Seçilen veri bu tarih için yok. Başka bir tarih seçin.",
        domain("DomainError", "date_out_of_range"),
    ),
    "invalid_epias_plant": Case(
        400,
        "Enter a positive EPİAŞ plant ID and the plant's EIC.",
        "Pozitif bir EPİAŞ santral kimliği ve santralin EIC kodunu girin.",
        domain("DomainError", "invalid_epias_plant"),
    ),
    "epias_plant_identity_mismatch": Case(
        400,
        "The EPİAŞ plant ID and EIC did not match. Check both identifiers.",
        "EPİAŞ santral kimliği ile EIC eşleşmedi. Her iki kimliği denetleyin.",
        domain("DomainError", "epias_plant_identity_mismatch"),
    ),
    "market_evidence_stale": Case(
        400,
        "Market directory evidence is being refreshed. Try again shortly.",
        "Piyasa dizini kan\u0131t\u0131 yenileniyor. K\u0131sa süre sonra tekrar deneyin.",
        domain("DomainError", "market_evidence_stale"),
    ),
    "incident_closed": Case(
        400,
        "This outage is no longer ongoing.",
        "Bu kesinti art\u0131k devam etmiyor.",
        domain("DomainError", "incident_closed"),
    ),
    "incident_overlap": Case(
        400,
        "Another outage already covers part of this time. Change the start or the end.",
        "Bu zaman\u0131n bir k\u0131sm\u0131nda başka bir kesinti kay\u0131tl\u0131. "
        "Başlang\u0131c\u0131 veya bitişi değiştirin.",
        domain("DomainError", "incident_overlap", field="starts_at"),
        fields=("starts_at",),
    ),
    "incident_starts_in_future": Case(
        400,
        "Choose now or an earlier time.",
        "Şimdiki saati veya daha önceki bir saati seçin.",
        domain("DomainError", "incident_starts_in_future", field="starts_at"),
        fields=("starts_at",),
    ),
    "incident_ends_before_start": Case(
        400,
        "The outage end must be after its start.",
        "Kesinti bitişi başlang\u0131c\u0131ndan sonra olmal\u0131d\u0131r.",
        domain("DomainError", "incident_ends_before_start", field="ends_at"),
        fields=("ends_at",),
    ),
    "incident_ends_in_future": Case(
        400,
        "Choose now or an earlier time.",
        "Şimdiki saati veya daha önceki bir saati seçin.",
        domain("DomainError", "incident_ends_in_future", field="ends_at"),
        fields=("ends_at",),
    ),
    "incident_capacity_exceeded": Case(
        400,
        "Enter less than the plant's panel capacity.",
        "Santralin panel gücünden az bir değer girin.",
        domain("DomainError", "incident_capacity_exceeded", field="available_dc_mw"),
        fields=("available_dc_mw",),
    ),
    "invitation_unavailable": Case(
        400,
        "This invitation is no longer valid. Ask the workspace administrator for a new one.",
        "Bu davet art\u0131k geçerli değil. Çal\u0131şma alan\u0131 yöneticisinden yeni bir davet "
        "isteyin.",
        domain("DomainError", "invitation_unavailable"),
    ),
    "invitation_member_exists": Case(
        400,
        "This account already belongs to the workspace.",
        "Bu hesap zaten çal\u0131şma alan\u0131n\u0131n üyesi.",
        domain("DomainError", "invitation_member_exists"),
    ),
    "platform_account_cannot_join": Case(
        400,
        "Platform administrator accounts cannot join a workspace.",
        "Platform yöneticisi hesaplar\u0131 bir çal\u0131şma alan\u0131na kat\u0131lamaz.",
        domain("DomainError", "platform_account_cannot_join"),
    ),
    "workspace_admin_not_removable": Case(
        400,
        "The workspace administrator cannot be removed.",
        "Çal\u0131şma alan\u0131 yöneticisi ç\u0131kar\u0131lamaz.",
        domain("DomainError", "workspace_admin_not_removable"),
    ),
    "member_unavailable": Case(
        400,
        "Choose an active member of this workspace.",
        "Bu çal\u0131şma alan\u0131n\u0131n etkin bir üyesini seçin.",
        domain("DomainError", "member_unavailable"),
    ),
    "region_revision_changed": Case(
        409,
        "The plant's location changed in the meantime. Check the current location and try again.",
        "Santralin konumu bu arada değişti. Güncel konumu kontrol edip tekrar deneyin.",
        domain("ConflictError", "region_revision_changed"),
    ),
    "location_change_already_pending": Case(
        409,
        "A location change request is already in review by Pyracast.",
        "Pyracast'in incelediği bir konum değişikliği talebi zaten var.",
        domain("ConflictError", "location_change_already_pending"),
    ),
    "location_change_already_reviewed": Case(
        409,
        "This location change request was already approved, rejected or withdrawn. Reload the "
        "page to see it.",
        "Bu konum değişikliği talebi zaten onayland\u0131, reddedildi veya geri çekildi. Görmek "
        "için sayfay\u0131 yenileyin.",
        domain("ConflictError", "location_change_already_reviewed"),
    ),
    "incident_revision_changed": Case(
        409,
        "The outage changed in the meantime. Check its current values and save again.",
        "Kesinti kayd\u0131 bu arada değişti. Güncel değerleri kontrol edip yeniden kaydedin.",
        domain("ConflictError", "incident_revision_changed"),
    ),
    "outage_candidate_changed": Case(
        409,
        "The potential outage changed. Review its current evidence and try again.",
        "Olas\u0131 kesinti değişti. Güncel kan\u0131tlar\u0131 inceleyip tekrar deneyin.",
        domain("ConflictError", "outage_candidate_changed"),
    ),
    "outage_candidate_unrelated": Case(
        400,
        "Choose an outage period that overlaps the potential outage's observed evidence.",
        "Olas\u0131 kesintinin gözlem kan\u0131tlar\u0131yla örtüşen bir kesinti dönemi seçin.",
        domain("DomainError", "outage_candidate_unrelated"),
    ),
    "idempotency_key_reused": Case(
        409,
        "Something went wrong. Try again.",
        "Bir sorun oluştu. Tekrar deneyin.",
        domain("ConflictError", "idempotency_key_reused"),
    ),
    "pending_request_limit": Case(
        409,
        "Too many of your change requests are waiting for approval. Withdraw one or wait for a "
        "decision before sending another.",
        "Onay bekleyen değişiklik talebiniz çok fazla. Yenisini göndermeden önce birini geri "
        "çekin veya karar verilmesini bekleyin.",
        domain("ConflictError", "pending_request_limit"),
    ),
    "production_implausible": Case(
        400,
        "Some values exceed what the plant can produce. Check the unit, then confirm to save.",
        "Baz\u0131 değerler santralin üretebileceğini aş\u0131yor. "
        "Birimi kontrol edin, ard\u0131ndan kaydetmek için onaylay\u0131n.",
        domain("DomainError", "production_implausible", field="changes"),
        fields=("changes",),
    ),
    "production_import_in_progress": Case(
        409,
        "Another import is already open on this plant. Finish or cancel it before "
        "uploading a new file.",
        "Bu santralde zaten aç\u0131k bir içe aktarma var. Yeni bir dosya yüklemeden "
        "önce onu tamamlay\u0131n veya iptal edin.",
        domain("ConflictError", "production_import_in_progress"),
    ),
    "production_import_stale_review": Case(
        409,
        "The review changed. Check the updated summary before confirming.",
        "İnceleme değişti. Onaylamadan önce güncel özeti kontrol edin.",
        domain("ConflictError", "production_import_stale_review"),
    ),
    "unsupported_import_format": Case(
        400,
        "Choose a CSV or Excel (.xlsx) file.",
        "Bir CSV veya Excel (.xlsx) dosyas\u0131 seçin.",
        domain("DomainError", "unsupported_import_format"),
    ),
    "import_file_too_large": Case(
        400,
        "This file is larger than 7 MB. Split it into smaller files and try again.",
        "Bu dosya 7 MB'tan büyük. Daha küçük dosyalara bölüp tekrar deneyin.",
        domain("DomainError", "import_file_too_large"),
    ),
    "production_plan_conflict": Case(
        409,
        "A different plan or cost is already saved for this decision time.",
        "Bu karar zaman\u0131 için farkl\u0131 bir plan veya maliyet zaten kay\u0131tl\u0131.",
        domain("ConflictError", "production_plan_conflict", field="plans.0.hours.0.energy_mwh"),
        fields=("plans.0.hours.0.energy_mwh",),
    ),
    "production_revision_changed": Case(
        409,
        "These production values changed in the meantime. Check the current values and save again.",
        "Bu üretim değerleri bu arada değişti. Güncel değerleri kontrol edip yeniden kaydedin.",
        domain("ConflictError", "production_revision_changed"),
    ),
    "request_already_closed": Case(
        409,
        "This change request was already approved, rejected or withdrawn.",
        "Bu değişiklik talebi zaten onayland\u0131, reddedildi veya geri çekildi.",
        domain("ConflictError", "request_already_closed"),
    ),
    "request_conflict": Case(
        409,
        "This change request no longer matches the plant and cannot be approved.",
        "Bu değişiklik talebi art\u0131k santralle uyuşmuyor ve onaylanamaz.",
        domain("ConflictError", "request_conflict"),
    ),
    "review_context_changed": Case(
        409,
        "This change request or the plant changed after you opened it. Reload the page and check "
        "it again.",
        "Bu değişiklik talebi veya santral siz açt\u0131ktan sonra değişti. Sayfay\u0131 "
        "yenileyip yeniden kontrol edin.",
        domain("ConflictError", "review_context_changed"),
    ),
    "workspace_admin_changed": Case(
        409,
        "The workspace administrator changed. Reload the page and try again.",
        "Çal\u0131şma alan\u0131 yöneticisi değişti. Sayfay\u0131 yenileyip tekrar deneyin.",
        domain("ConflictError", "workspace_admin_changed"),
    ),
    "reminder_time_required": Case(
        400,
        "Add at least one send time to turn on the forecast email.",
        "Tahmin e-postas\u0131n\u0131 açmak için en az bir gönderim saati ekleyin.",
        domain("DomainError", "reminder_time_required", field="times"),
        fields=("times",),
    ),
    "duplicate_reminder_times": Case(
        400,
        "Use each send time once.",
        "Her gönderim saatini bir kez kullan\u0131n.",
        domain("DomainError", "duplicate_reminder_times", field="times"),
        fields=("times",),
    ),
    "too_many_reminder_times": Case(
        400,
        "This plant allows at most 3 delivery times a day.",
        "Bu santral günde en fazla 3 gönderim saatine izin verir.",
        limit_refusal(
            "too_many_reminder_times",
            "This plant allows at most %(limit)s delivery times a day.",
            3,
            "times",
        ),
        fields=("times",),
    ),
    "recipient_required": Case(
        400,
        "Add a recipient or turn on All members.",
        "Bir al\u0131c\u0131 ekleyin veya Tüm üyeler seçeneğini aç\u0131n.",
        domain("DomainError", "recipient_required", field="recipients"),
        fields=("recipients",),
    ),
    "duplicate_recipients": Case(
        400,
        "Use each address once.",
        "Her adresi bir kez kullan\u0131n.",
        domain("DomainError", "duplicate_recipients", field="recipients"),
        fields=("recipients",),
    ),
    "recipient_limit_exceeded": Case(
        400,
        "This plant allows at most 4 distinct recipient addresses in total.",
        "Bu santral toplam en fazla 4 farkl\u0131 al\u0131c\u0131 adresine izin verir.",
        limit_refusal(
            "recipient_limit_exceeded",
            "This plant allows at most %(limit)s distinct recipient addresses in total.",
            4,
            "recipients",
        ),
        fields=("recipients",),
    ),
    "reminder_schedule_changed": Case(
        409,
        "The forecast email settings changed in the meantime. Check them and save again.",
        "Tahmin e-postas\u0131 ayarlar\u0131 bu arada değişti. Kontrol edip yeniden kaydedin.",
        domain("ConflictError", "reminder_schedule_changed"),
    ),
    "reminder_disclosure_changed": Case(
        409,
        "The recipients changed in the meantime. Check them and save again.",
        "Al\u0131c\u0131lar bu arada değişti. Kontrol edip yeniden kaydedin.",
        domain("ConflictError", "reminder_disclosure_changed"),
    ),
    "plant_not_approved": Case(
        400,
        "The forecast email can be turned on once Pyracast approves the plant.",
        "Tahmin e-postas\u0131, Pyracast santrali onaylad\u0131ktan sonra aç\u0131labilir.",
        domain("DomainError", "plant_not_approved", field="enabled"),
        fields=("enabled",),
    ),
    "configuration_changed": Case(
        400,
        "The plant's technical details changed. Reload the page and try again.",
        "Santralin teknik bilgileri değişti. Sayfay\u0131 yenileyip tekrar deneyin.",
        domain("DomainError", "configuration_changed"),
    ),
    "production_source_changed": Case(
        400,
        "The source of the actual production changed after this calibration was calculated. "
        "Calculate a new calibration.",
        "Bu kalibrasyon hesapland\u0131ktan sonra gerçekleşen üretimin kaynağ\u0131 değişti. Yeni "
        "kalibrasyon hesaplay\u0131n.",
        domain("DomainError", "production_source_changed"),
    ),
    "outage_history_changed": Case(
        400,
        "Outages in its period changed after this calibration was calculated. Calculate a new "
        "calibration.",
        "Bu kalibrasyon hesapland\u0131ktan sonra dönemindeki kesinti kay\u0131tlar\u0131 "
        "değişti. Yeni kalibrasyon hesaplay\u0131n.",
        domain("DomainError", "outage_history_changed"),
    ),
    "incumbent_changed": Case(
        400,
        "The calibration in use changed after this one was calculated. Calculate a new "
        "calibration.",
        "Bu kalibrasyon hesapland\u0131ktan sonra kullan\u0131mdaki kalibrasyon değişti. Yeni "
        "kalibrasyon hesaplay\u0131n.",
        domain("DomainError", "incumbent_changed"),
    ),
    "calibration_not_activatable": Case(
        400,
        "Only a calculated calibration that was checked on test days can be used.",
        "Yaln\u0131zca hesaplanm\u0131ş ve test günlerinde denenmiş bir kalibrasyon "
        "kullan\u0131labilir.",
        domain("DomainError", "calibration_not_activatable"),
    ),
    "review_reason_required": Case(
        400,
        "Enter the reason the customer will read.",
        "Müşterinin okuyaca\u011f\u0131 gerekçeyi yaz\u0131n.",
        domain("DomainError", "review_reason_required"),
    ),
    "plant_parameters_changed": Case(
        409,
        "The technical details changed after you opened them. Check the values and save again.",
        "Teknik bilgiler siz a\u00e7t\u0131ktan sonra de\u011fi\u015fti. "
        "De\u011ferleri kontrol edip yeniden kaydedin.",
        domain("ConflictError", "plant_parameters_changed"),
    ),
    "plant_code_changed": Case(
        409,
        "The EIC code details changed. Check them before continuing.",
        "EIC kodu bilgileri değişti. Devam etmeden önce kontrol edin.",
        domain("ConflictError", "plant_code_changed"),
    ),
    "capacity_entry_changed": Case(
        409,
        "This change was edited while you were editing. Check it and save again.",
        "Bu değişiklik siz düzenlerken değişti. Kontrol edip yeniden kaydedin.",
        domain("ConflictError", "capacity_entry_changed"),
    ),
    "regime_entry_changed": Case(
        409,
        "Licence and sales details changed while you were editing. Check them and try again.",
        "Lisans ve sat\u0131ş bilgileri siz düzenlerken değişti. Kontrol edip yeniden deneyin.",
        domain("ConflictError", "regime_entry_changed"),
    ),
    "participant_changed": Case(
        409,
        "The company market registration changed while you were editing. Check it and save again.",
        "Şirket piyasa kayd\u0131 siz düzenlerken değişti. Kontrol edip yeniden kaydedin.",
        domain("ConflictError", "participant_changed"),
    ),
    "balance_group_overlap": Case(
        400,
        "Another balance group period already covers part of these dates. "
        "Change the start or end date.",
        "Başka bir dengeden sorumlu grup dönemi bu tarihlerin bir k\u0131sm\u0131n\u0131 "
        "zaten kaps\u0131yor. Başlang\u0131ç veya bitiş tarihini değiştirin.",
        domain("DomainError", "balance_group_overlap"),
    ),
    "plant_edit_blocked": Case(
        400,
        "The plant's technical details cannot be changed now.",
        "Santralin teknik bilgileri şu anda değiştirilemez.",
        domain("DomainError", "plant_edit_blocked"),
    ),
    "production_partial_hour_coverage": Case(
        400,
        "Change all four quarters of this hour together.",
        "Bu saatin dört çeyreğini birlikte değiştirin.",
        domain("DomainError", "production_partial_hour_coverage", field="changes"),
        fields=("changes",),
    ),
    "unapproved_workspace_limit": Case(
        409,
        "You can open at most 3 workspaces without an approved plant. "
        "Finish setting up one of them and wait for approval, "
        "or write to Pyracast: info@pyracast.app",
        "Onayl\u0131 santrali olmayan en fazla 3 çal\u0131şma alan\u0131 açabilirsiniz. "
        "Bunlardan birinin kurulumunu tamamlay\u0131p onay bekleyin veya "
        "Pyracast'e yaz\u0131n: info@pyracast.app",
        limit_refusal(
            "unapproved_workspace_limit",
            "You can open at most %(limit)s workspaces without an approved plant. "
            "Finish setting up one of them and wait for approval, "
            "or write to Pyracast: %(contact)s",
            3,
            kind="ConflictError",
            contact="info@pyracast.app",
        ),
    ),
    "outage_update_confirmation_required": Case(
        409,
        "This change updates forecasts across more than 31 days. Confirm to save.",
        "Bu değişiklik 31 günden fazla günün tahminini güncelliyor. Kaydetmek için onaylay\u0131n.",
        domain("ConflictError", "outage_update_confirmation_required"),
    ),
}


def test_the_cases_cover_the_closed_error_vocabulary() -> None:
    from pyracast.errors import ErrorCode

    assert {code.value for code in ErrorCode} == set(CASES)


def test_every_code_has_turkish_text_distinct_from_english() -> None:
    assert [code for code, case in CASES.items() if case.tr == case.en or not case.tr] == []


@pytest.mark.parametrize("accept", ["en", "tr"])
@pytest.mark.parametrize("code", sorted(CASES))
def test_every_error_reaches_the_client_as_one_localized_body(
    code: str, accept: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = CASES[code]
    response = case.trigger(monkeypatch, accept)
    assert response.status_code == case.status
    assert response["Content-Type"] == "application/json"
    assert "no-store" in response["Cache-Control"]
    body = json.loads(response.content)
    expected: dict[str, object] = {"code": code, "message": case.en if accept == "en" else case.tr}
    if case.fields:
        assert set(body["fields"]) == set(case.fields)
        assert all(isinstance(text, str) and text for text in body["fields"].values())
        expected["fields"] = body["fields"]
    if case.retry_after is not None:
        expected["retry_after"] = case.retry_after
        assert response["Retry-After"] == str(case.retry_after)
    else:
        assert "Retry-After" not in response
    if case.request_id:
        assert re.fullmatch(r"[0-9a-f]{32}", body["request_id"])
        expected["request_id"] = body["request_id"]
    if case.authenticate is not None:
        assert response["WWW-Authenticate"] == case.authenticate
    assert body == expected


def test_domain_error_fields_carry_the_localized_message(monkeypatch: pytest.MonkeyPatch) -> None:
    response = domain("DomainError", "incident_overlap", field="starts_at")(monkeypatch, "tr")
    assert json.loads(response.content)["fields"] == {
        "starts_at": "Bu zaman\u0131n bir k\u0131sm\u0131nda başka bir kesinti kay\u0131tl\u0131. "
        "Başlang\u0131c\u0131 veya bitişi değiştirin."
    }


def test_serializer_field_and_form_errors_keep_their_places() -> None:
    client, tenant = signed_in(WorkspaceRole.ADMIN)
    path = f"/api/tenants/{tenant.pk}/invitations/"
    invalid = client.post(path, {"email": "not-an-address"}, content_type="application/json")
    assert invalid.status_code == 400
    assert invalid.json() == {
        "code": "invalid_request",
        "message": "Check the highlighted values and try again.",
        "fields": {"email": "Enter a valid email address."},
    }
    unknown = client.post(
        path, {"email": "new@example.com", "unexpected": True}, content_type="application/json"
    )
    assert unknown.status_code == 400
    assert unknown.json() == {
        "code": "invalid_request",
        "message": "Something went wrong. Try again.",
    }


def test_nested_serializer_errors_name_the_item_path() -> None:
    from rest_framework import serializers

    from pyracast.api.errors import api_error

    class Item(serializers.Serializer[dict[str, object]]):
        value = serializers.IntegerField()

    class Payload(serializers.Serializer[dict[str, object]]):
        items = Item(many=True)

    payload = Payload(data={"items": [{"value": 1}, {"value": "x"}]})
    valid = payload.is_valid()
    assert not valid
    error = api_error(serializers.ValidationError(payload.errors), None, "-")
    assert error.code == "invalid_request"
    assert error.fields == {"items.1.value": "A valid integer is required."}


def test_drf_field_errors_keep_whole_sentences_in_every_form() -> None:
    from rest_framework import serializers

    from pyracast.api.errors import api_error

    error = api_error(
        serializers.ValidationError(
            {
                "email": "Enter a valid email address.",
                "name": ["Too long.", "Not unique."],
                "site": {"timezone": "Unknown zone."},
            }
        ),
        None,
        "-",
    )
    assert error.fields == {
        "email": "Enter a valid email address.",
        "name": "Too long. Not unique.",
        "site.timezone": "Unknown zone.",
    }
    sentence = api_error(serializers.ValidationError("Choose a plant."), None, "-")
    assert (sentence.message, sentence.fields) == ("Choose a plant.", None)


@pytest.mark.parametrize("lazy", [False, True])
def test_django_validation_errors_keep_their_field_keys_and_translated_text(lazy: bool) -> None:
    from django.core.exceptions import ValidationError
    from django.utils import translation
    from django.utils.translation import gettext_lazy

    from pyracast.api.errors import api_error

    text = "Choose the panel mounting."
    required = gettext_lazy(text) if lazy else text
    with translation.override("tr"):
        error = api_error(ValidationError({"mounting_type": [required]}), None, "-")
        assert error.body() == {
            "code": "invalid_request",
            "message": "İşaretli değerleri kontrol edip tekrar deneyin.",
            "fields": {"mounting_type": "Panel montaj\u0131n\u0131 seçin."},
        }
        sentence = api_error(ValidationError(required), None, "-")
        assert sentence.body() == {
            "code": "invalid_request",
            "message": "Panel montaj\u0131n\u0131 seçin.",
        }


def test_drf_session_csrf_refusal_is_coded() -> None:
    tenant = Tenant.objects.create(name="Workspace")
    user = User.objects.create_user(username="person", email="person@example.com")
    Membership.objects.create(tenant=tenant, user=user, role=WorkspaceRole.ADMIN)
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)
    response = client.post(
        f"/api/tenants/{tenant.pk}/invitations/",
        {"email": "new@example.com"},
        content_type="application/json",
        headers={"Accept-Language": "tr"},
    )
    assert response.status_code == 403
    assert response.json() == {
        "code": "csrf_failed",
        "message": CASES["csrf_failed"].tr,
    }


def test_csrf_refusal_outside_the_api_keeps_the_html_page() -> None:
    response = Client(enforce_csrf_checks=True).post("/admin/login/", {"username": "x"})
    assert response.status_code == 403
    assert response["Content-Type"].startswith("text/html")


# Browsers send CSP violation reports without a CSRF token.
REPORT_ROUTES = ("/api/csp-reports/",)
NAVIGATION_ROUTES = (
    f"{ALLAUTH}auth/provider/redirect",
    "/api/accounts/google/login/callback/",
    "/api/accounts/microsoft/login/callback/",
)


@pytest.mark.parametrize("path", NAVIGATION_ROUTES)
def test_csrf_refusal_on_a_provider_navigation_returns_to_the_sign_in_callback(path: str) -> None:
    client = Client(enforce_csrf_checks=True)
    data = {"provider": "google", "process": "login"}
    navigation = client.post(path, data, HTTP_SEC_FETCH_MODE="navigate")
    assert navigation.status_code == 302
    assert navigation["Location"] == "https://testserver/app/?social_callback=1&error=expired_form"
    fetched = client.post(path, data, HTTP_SEC_FETCH_MODE="cors", headers=language("tr"))
    assert fetched.status_code == 403
    assert fetched.json() == {"code": "csrf_failed", "message": CASES["csrf_failed"].tr}


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
@pytest.mark.parametrize("mode", ["navigate", "cors"])
def test_csrf_refusal_on_every_other_api_route_is_the_coded_body(mode: str) -> None:
    client = Client(enforce_csrf_checks=True)
    client.force_login(User.objects.create_user(username="person"))
    refusals = {}
    for path in sorted(set(api_routes()) - set(NAVIGATION_ROUTES) - set(REPORT_ROUTES)):
        response = client.post(
            path,
            {},
            content_type="application/json",
            headers={"Accept-Language": "tr", "Sec-Fetch-Mode": mode},
        )
        json_body = response["Content-Type"] == "application/json"
        refusals[path] = (response.status_code, response.json() if json_body else None)
    assert len(refusals) > 30
    expected = (403, {"code": "csrf_failed", "message": CASES["csrf_failed"].tr})
    assert {path: refusal for path, refusal in refusals.items() if refusal != expected} == {}


def test_busy_console_reads_reload_once_then_explain_and_writes_never_reload() -> None:
    client = Client()
    client.cookies["sessionid"] = "a" * 32
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(session_lock, "serialize_session", busy)
        first = client.get("/admin/", HTTP_SEC_FETCH_MODE="navigate")
        second = client.get("/admin/?session_retry=1", HTTP_SEC_FETCH_MODE="navigate")
        filtered = client.get("/admin/?q=solar", HTTP_SEC_FETCH_MODE="navigate")
        reload = client.post("/admin/", HTTP_SEC_FETCH_MODE="navigate")
    assert first.status_code == 503
    assert first["Content-Type"].startswith("text/html")
    assert "no-store" in first["Cache-Control"]
    assert first["Refresh"] == "1; url=/admin/?session_retry=1"
    assert second.status_code == 503
    assert "Refresh" not in second
    assert second["Content-Type"].startswith("text/html")
    assert filtered["Refresh"] == "1; url=/admin/?q=solar&session_retry=1"
    assert reload.status_code == 503
    assert reload["Content-Type"].startswith("text/html")
    assert "Refresh" not in reload


def test_busy_session_api_navigation_keeps_the_json_body() -> None:
    client = Client()
    client.cookies["sessionid"] = "a" * 32
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(session_lock, "serialize_session", busy)
        response = client.get("/api/session/", HTTP_SEC_FETCH_MODE="navigate")
    assert response.status_code == 429
    assert response["Content-Type"] == "application/json"
    assert response["Retry-After"] == "1"
    assert response.json()["code"] == "session_busy"


def api_routes(patterns: list[Any] | None = None, prefix: str = "") -> Iterator[str]:
    from django.urls import URLResolver, get_resolver

    for entry in get_resolver().url_patterns if patterns is None else patterns:
        route = prefix + re.sub(r"<(?:\w+:)?\w+>", "1", str(entry.pattern))
        if isinstance(entry, URLResolver):
            yield from api_routes(entry.url_patterns, route)
        elif route.startswith("api/"):
            yield f"/{route}"


MALFORMED_BODIES = (b"{", b"[]", b"null", b'"text"', b"\xff")


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
@pytest.mark.parametrize("accept", ["en", "tr"])
@pytest.mark.parametrize("content", MALFORMED_BODIES)
@pytest.mark.parametrize("path", [f"{ALLAUTH}auth/login", "/api/session/language/"])
def test_malformed_or_non_object_json_is_a_localized_refusal(
    path: str, content: bytes, accept: str
) -> None:
    response = Client().generic(
        "POST", path, content, content_type="application/json", headers=language(accept)
    )
    assert response.status_code == 400
    assert response["Content-Type"] == "application/json"
    body = response.json()
    assert body["code"] in {"bad_request", "invalid_request"}
    english = Client().generic(
        "POST", path, content, content_type="application/json", headers=language("en")
    )
    if accept == "tr":
        assert body["message"] != english.json()["message"]
    if path.startswith(ALLAUTH):
        assert body == {"code": "bad_request", "message": getattr(CASES["bad_request"], accept)}


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
@pytest.mark.parametrize(
    ("method", "path", "content", "status"),
    [
        ("GET", f"{ALLAUTH}auth/email/verify", b"", 405),
        ("POST", f"{ALLAUTH}account/email", b"{", 400),
    ],
)
def test_replaced_framework_refusals_keep_the_response_metadata(
    method: str, path: str, content: bytes, status: int
) -> None:
    from pyracast.accounts.language import save_user_language
    from pyracast.languages import LANGUAGE_COOKIE

    user = User.objects.create_user(username="person", email="person@example.com")
    save_user_language(user, "tr")
    client = Client()
    client.force_login(user)
    response = client.generic(method, path, content, content_type="application/json")
    assert response.status_code == status
    assert response["Content-Type"] == "application/json"
    assert response.json()["message"] == CASES[response.json()["code"]].tr
    assert response["Content-Language"] == "tr"
    assert {"Accept-Language", "Cookie"} <= {value.strip() for value in response["Vary"].split(",")}
    assert response.cookies[LANGUAGE_COOKIE].value == "tr"


def carries_the_contract(body: Any) -> bool:
    if not isinstance(body, dict) or body.get("code") not in CASES:
        return False
    message = body.get("message")
    return isinstance(message, str) and bool(message) and message != CASES[body["code"]].en


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
@pytest.mark.parametrize("signed_in", [False, True])
def test_every_api_route_answers_every_error_with_the_contract_body(signed_in: bool) -> None:
    client = Client(raise_request_exception=False)
    if signed_in:
        client.force_login(User.objects.create_user(username="person"))
    failures = {}
    requests = 0
    for path in sorted(api_routes()):
        for method, content in (
            ("GET", b""),
            ("POST", b"{}"),
            ("PROPFIND", b""),
            *(("POST", body) for body in MALFORMED_BODIES),
        ):
            response = client.generic(
                method,
                path,
                content,
                content_type="application/json",
                headers={"Accept-Language": "tr"},
            )
            requests += 1
            if response.status_code < 400:
                continue
            json_body = response["Content-Type"] == "application/json"
            body = response.json() if json_body else None
            if not carries_the_contract(body):
                failures[f"{method} {path} {content!r}"] = (response.status_code, body)
    assert requests > 300
    assert failures == {}


def allauth_login(client: Client, accept: str, payload: dict[str, str]) -> Any:
    return client.post(
        f"{ALLAUTH}auth/login", payload, content_type="application/json", headers=language(accept)
    )


def invalid_login_input(accept: str) -> Any:
    return allauth_login(Client(), accept, {})


def wrong_password(accept: str) -> Any:
    User.objects.create_user(username="person", email="person@example.com", password=PASSWORD)
    return allauth_login(
        Client(), accept, {"email": "person@example.com", "password": f"{PASSWORD}-wrong"}
    )


def signed_out_session(accept: str) -> Any:
    return Client().get(f"{ALLAUTH}auth/session", headers=language(accept))


def provider_signup_without_a_pending_login(accept: str) -> Any:
    return Client().post(
        f"{ALLAUTH}auth/provider/signup",
        {},
        content_type="application/json",
        headers=language(accept),
    )


def repeated_login(accept: str) -> Any:
    from django.conf import settings

    client = Client()
    payload = {"email": "nobody@example.com", "password": "secret-1"}
    with override_settings(ACCOUNT_RATE_LIMITS={**settings.ACCOUNT_RATE_LIMITS, "login": "1/m/ip"}):
        allauth_login(client, accept, payload)
        return allauth_login(client, accept, payload)


def missing_authenticator(accept: str) -> Any:
    user = User.objects.create_user(
        username="person", email="person@example.com", password=PASSWORD
    )
    client = Client()
    client.force_login(user)
    with_proof(client, user, "password", age=0, reauthenticated=True)
    return client.get(f"{ALLAUTH}account/authenticators/totp", headers=language(accept))


ALLAUTH_FAILURES: dict[str, tuple[Callable[[str], Any], int, str]] = {
    "invalid_login_input": (invalid_login_input, 400, "invalid_request"),
    "wrong_password": (wrong_password, 400, "invalid_request"),
    "signed_out_session": (signed_out_session, 401, "not_authenticated"),
    "provider_signup_without_a_pending_login": (
        provider_signup_without_a_pending_login,
        409,
        "conflict",
    ),
    "repeated_login": (repeated_login, 429, "throttled"),
    "missing_authenticator": (missing_authenticator, 404, "not_found"),
}


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
@pytest.mark.parametrize("failure", sorted(ALLAUTH_FAILURES))
def test_allauth_failures_carry_the_contract_beside_their_own_keys(failure: str) -> None:
    trigger, status, code = ALLAUTH_FAILURES[failure]
    bodies = {}
    for accept in ("en", "tr"):
        User.objects.all().delete()
        response = trigger(accept)
        assert response.status_code == status
        assert response["Content-Type"] == "application/json"
        body = response.json()
        assert set(body) - {"code", "message", "fields", "retry_after", "request_id"} <= {
            "status",
            "errors",
            "data",
            "meta",
        }
        assert body["status"] == status
        assert body["code"] == code
        errors = body.get("errors", [])
        assert all(set(error) <= {"message", "code", "param"} for error in errors)
        expected_message = errors[0]["message"] if errors else getattr(CASES[code], accept)
        assert body["message"] == expected_message
        fields: dict[str, str] = {}
        for error in errors:
            if "param" in error:
                fields[error["param"]] = " ".join(
                    filter(None, [fields.get(error["param"]), error["message"]])
                )
        assert body.get("fields") == (fields or None)
        if "Retry-After" in response:
            assert body["retry_after"] == int(response["Retry-After"])
        else:
            assert "retry_after" not in body
        bodies[accept] = body
    assert bodies["tr"]["message"] != bodies["en"]["message"]
    assert set(bodies["tr"].get("fields", {}).values()).isdisjoint(
        bodies["en"].get("fields", {}).values()
    )


def test_allauth_flow_data_survives_beside_the_contract() -> None:
    body = signed_out_session("tr").json()
    assert body["meta"] == {"is_authenticated": False}
    assert {"id": "login"} in body["data"]["flows"]
    assert (body["code"], body["message"]) == ("not_authenticated", CASES["not_authenticated"].tr)


@pytest.mark.parametrize(
    "path",
    [
        "/api/auth/browser/v1/auth/email/verify",
        "/api/auth/browser/v1/auth/password/reset",
        "/api/accounts/google/login/callback/",
    ],
)
def test_method_guards_answer_the_localized_contract_body(path: str) -> None:
    method = "POST" if "callback" in path else "GET"
    response = Client().generic(method, path, headers={"Accept-Language": "tr"})
    assert response.status_code == 405
    assert response["Content-Type"] == "application/json"
    assert response["Allow"] == ("GET" if method == "POST" else "POST")
    assert response.json() == {
        "code": "method_not_allowed",
        "message": CASES["method_not_allowed"].tr,
    }


def test_drf_permission_classes_answer_coded_refusals() -> None:
    client, tenant = signed_in(WorkspaceRole.VIEWER)
    viewer = client.post(
        f"/api/tenants/{tenant.pk}/invitations/",
        {"email": "new@example.com"},
        content_type="application/json",
    )
    assert viewer.status_code == 403
    assert viewer.json()["code"] == "workspace_admin_required"
    outsider = Client()
    outsider.force_login(User.objects.create_user(username="outsider"))
    refused = outsider.post(
        f"/api/tenants/{tenant.pk}/regions/1/plants/1/change-requests/production/",
        {},
        content_type="application/json",
    )
    assert refused.status_code == 403
    assert refused.json()["code"] == "membership_required"


def test_malformed_json_is_a_bad_request() -> None:
    response = Client().post("/api/session/language/", "{", content_type="application/json")
    assert response.status_code == 400
    assert response.json() == {
        "code": "bad_request",
        "message": "Something went wrong. Try again.",
    }


def test_framework_errors_without_a_mapping_are_logged_server_errors(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    from pyracast.api.errors import api_error

    error = api_error(APIException(), None, "-")
    assert (error.status, error.code) == (500, "server_error")
    assert [record.levelname for record in pyracast_logs.records] == ["ERROR"]
    unhinted = api_error(Throttled(), None, "-")
    assert (unhinted.status, unhinted.retry_after) == (429, None)


def test_django_form_errors_become_the_message() -> None:
    from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
    from django.utils.translation import gettext_lazy

    from pyracast.api.errors import api_error

    error = api_error(
        ValidationError(
            {
                NON_FIELD_ERRORS: [gettext_lazy("Something went wrong. Try again.")],
                "title": [gettext_lazy("Enter a title of at most 200 characters.")],
            }
        ),
        None,
        "-",
    )
    assert error.body() == {
        "code": "invalid_request",
        "message": "Something went wrong. Try again.",
        "fields": {"title": "Enter a title of at most 200 characters."},
    }


def test_error_vocabulary_and_body_are_exported_to_openapi() -> None:
    from pyracast.errors import ErrorCode

    schema = json.loads(OPENAPI.read_text(encoding="utf-8"))
    components = schema["components"]["schemas"]
    console_only = {
        ErrorCode.INVALID_EPIAS_PLANT,
        ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH,
        ErrorCode.MARKET_EVIDENCE_STALE,
    }
    assert components["ErrorCode"]["enum"] == [
        code.value for code in ErrorCode if code not in console_only
    ]
    error = components["Error"]
    assert error["required"] == ["code", "message"]
    assert error["properties"]["code"] == {"$ref": "#/components/schemas/ErrorCode"}
    assert set(error["properties"]) == {"code", "message", "fields", "retry_after", "request_id"}


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
@pytest.mark.parametrize("accept", ["en", "tr"])
def test_stale_plant_code_operation_returns_localized_conflict_with_current_state(
    accept: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant = make_plant(monkeypatch)
    client = Client()
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/code/"
    current = client.get(path, headers=language(accept)).json()
    response = client.post(
        path,
        {
            "operation": "propose",
            "code": "40W0000000000014",
            "expected_version": "stale-version",
        },
        content_type="application/json",
        headers=language(accept),
    )
    assert response.status_code == 409
    assert response["Content-Type"] == "application/json"
    assert "no-store" in response["Cache-Control"]
    case = CASES["plant_code_changed"]
    assert response.json() == {
        "code": "plant_code_changed",
        "message": case.en if accept == "en" else case.tr,
        "current": current,
    }
