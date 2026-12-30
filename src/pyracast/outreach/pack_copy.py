# ruff: noqa: RUF001
"""Polished Turkish copy and display formatting for Evidence and CFO Trial Approval packs."""

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from django.utils import translation
from django.utils.formats import date_format, number_format

from pyracast.outreach.departure import local
from pyracast.outreach.pack_types import (
    AnnualEnergySource,
    ForecastOrigin,
    MeterStatus,
    PackRefusalCode,
)

type EvidenceVerdictCode = Literal["closer", "few_days", "no_clear_difference", "plan_closer"]

TIMEZONE_LABEL = "Türkiye saati (UTC+3)"

EVIDENCE_TITLE = "Santralinizde tahmin hatası"
CUSTOMER_PROOF_TITLE = "KGÜP tahmini ve KGÜP'ünüz"
SOLO_SETTLEMENT_COST_TITLE = "Santraliniz tek başına uzlaştırılsaydı"
CUSTOMER_PROOF_SUMMARY = (
    "KGÜP tahminini ve EPİAŞ'ta yayımlanan planınızı "
    "aynı saatlerin uzlaştırma ölçümleriyle karşılaştırdık."
)
INSUFFICIENT_HISTORY_MESSAGE = "Bu dönemi karşılaştırmak için yeterli veri henüz yok."
PROOF_REFUSED_MESSAGE = "Bu dönem için güvenilir bir karşılaştırma yapamadık."
SETTLEMENT_METER_SOURCE = "EPİAŞ Şeffaflık Platformu, uzlaştırmaya esas veriş miktarı (UEVM)"
FIRST_KGUP_PLAN_SOURCE = "EPİAŞ Şeffaflık Platformu, ilk bildirim"
TRIAL_INTERIM_TITLE = "Deneme ara sonucu"
TRIAL_REVIEW_TITLE = "Uzlaştırma incelemesi"

KGUP_METHOD = "KGÜP tahmini, üretimden bir gün önce saat 15:30'dan önceki son tahmindir."
MODEL_FORECAST_METHOD = (
    "Modelimiz o gün çalışsaydı ne tahmin ederdi? Bir gün önceki hava tahminleriyle hesaplandı."
)
FORECAST_NOTE = (
    f"{KGUP_METHOD} Planınızı hazırlarken tahminimizden yararlandıysanız iki değer birbirinden "
    "bağımsız değildir."
)
ERROR_COST_CAVEAT = (
    "Satış kararınızı tahmin hazır olmadan önce vermiş olabilirsiniz. Bu varsayımsal hesap "
    "gerçek satışınızı, KGÜP'ünüzün son hâlini, dengesizliğin grup içinde "
    "mahsuplaşmasını ve sözleşme koşullarınızı içermez. Aradaki fark, elde edeceğiniz "
    "tasarruf anlamına gelmez."
)
COST_BASIS_TEXT = (
    "İki ayrı hesap yaptık. Birinde KGÜP tahminini, diğerinde KGÜP'ü hem satış "
    "miktarınız hem de son planınız kabul ettik. Dengeden sorumlu grup içindeki "
    "mahsuplaşmayı hesaba katmadık."
)
COST_UNAVAILABLE_NOTE = "Bu dönem için tahmini hata maliyetini hesaplayamadık."
FIXED_SUPPORT_COST_NOTE = "YEKDEM veya YEKA desteği kaybını hesaplamadık."
PROVISIONAL_VS_SETTLED_NOTE = (
    "Gerçek zamanlı üretim geçicidir. Uzlaştırmada şebekeye verdiğiniz enerji (UEVM) esas alınır."
)
SETTLEMENT_ONLY_NOTE = "Karşılaştırmada uzlaştırma ölçümlerini kullandık."
NO_FALLBACK_FILL_NOTE = (
    "Uzlaştırma ölçümü eksik olan saatleri gerçek zamanlı üretimle tamamlamadık."
)
VERIFIED_SETTLEMENT_ONLY_NOTE = (
    "Karşılaştırmada yalnızca uzlaştırmaya esas veriş miktarını (UEVM) kullandık. "
    "UEVM'si eksik saatleri gerçek zamanlı üretimle tamamlamadık, karşılaştırmanın dışında "
    "bıraktık."
)
RECHECKED_NOT_CONFIRMED_NOTE = (
    "Uzlaştırma verisini yeniden okuduk. Nihai bildirimle eşleştiğini henüz doğrulamadık."
)
ALL_LIVE_FORECASTS_NOTE = "Her gün için KGÜP tahmini vardı."
NON_BINDING_PRICE_NOTE = (
    "Yıllık ücreti değiştirerek hesabı yenileyebilirsiniz. "
    "Buradaki tutar bağlayıcı bir teklif değildir."
)
SETTLEMENT_CALENDAR_NOTE = (
    "EPİAŞ ön uzlaştırma bildirimini üretim ayını izleyen ayın en geç 11'inde yapar. "
    "Nihai bildirim, izleyen ayın 15'inde yapılır (DUY 132/A). Ayın 15'i hafta sonuna veya "
    "resmî tatile denk gelirse nihai bildirim ilk iş gününe kalır."
)
NO_DECLARED_STOPS_NOTE = "Bu dönem için bildirilmiş duruş yok."
NO_PAIRED_HOURS_NOTE = "Henüz karşılaştırabildiğimiz bir saat yok."
ANNUAL_ENERGY_UNKNOWN_NOTE = "Yıllık üretimi bilmeden başabaş noktasını hesaplayamıyoruz."
REVIEW_REACHED_UNCONFIRMED_NOTE = (
    "İnceleme günü geldi. Denemeyi kapatmak için ölçümün nihai bildirimle eşleştiğini "
    "doğrulamamız gerekiyor."
)

EVIDENCE_VERDICT_TEXTS: dict[EvidenceVerdictCode, str] = {
    "closer": "Bu dönemde tahminimiz, KGÜP'e göre gerçekleşen üretime daha yakındı.",
    "few_days": (
        "Bu dönemde tahminimizin hatası daha düşüktü, ancak fark birkaç günden kaynaklanıyor."
    ),
    "no_clear_difference": "Bu dönemde tahminimizle KGÜP arasında belirgin bir fark yok.",
    "plan_closer": "Bu dönemde KGÜP, gerçekleşen üretime tahminimizden daha yakındı.",
}

METER_STATUS_LABELS: dict[MeterStatus, str] = {
    MeterStatus.REALTIME_PROVISIONAL: "Gerçek zamanlı üretim · Geçici",
    MeterStatus.SETTLEMENT_PRELIMINARY: "Ön uzlaştırma verisi",
    MeterStatus.SETTLEMENT_RECHECKED: "Nihai bildirim tarihinden sonra okunan UEVM",
    MeterStatus.FINAL_CONFIRMED: "Nihai bildirimle doğrulandı",
}

METER_STATUS_DESCRIPTIONS: dict[MeterStatus, str] = {
    MeterStatus.REALTIME_PROVISIONAL: "Şimdilik yalnızca geçici üretim verisi var.",
    MeterStatus.SETTLEMENT_PRELIMINARY: (
        "Ön uzlaştırma verisi geldi. Nihai bildirimle henüz karşılaştırmadık."
    ),
    MeterStatus.SETTLEMENT_RECHECKED: (
        "Uzlaştırma verisini yeniden okuduk. Nihai bildirimle eşleştiğini henüz doğrulamadık."
    ),
    MeterStatus.FINAL_CONFIRMED: "Ölçümü nihai uzlaştırma bildirimiyle karşılaştırıp doğruladık.",
}

FORECAST_ORIGIN_LABELS: dict[ForecastOrigin, str] = {
    ForecastOrigin.LIVE_ON_TIME: "KGÜP tahmini",
    ForecastOrigin.INVALID: "Geçersiz tahmin",
    ForecastOrigin.PROVISIONAL: "Ön tahmin",
    ForecastOrigin.LIVE_LATE: "Canlı tahmin · Geç",
    ForecastOrigin.RECALCULATED: "Model tahmini",
    ForecastOrigin.MISSING: "Tahmin yok",
}

ANNUAL_ENERGY_LABELS: dict[AnnualEnergySource, str] = {
    AnnualEnergySource.LAST_12_SETTLED_MONTHS: "Uzlaştırması tamamlanan son 12 ay",
    AnnualEnergySource.ANNUALIZED_MEASURED_PERIOD: "Ölçülen dönemden hesaplanan yıllık üretim",
    AnnualEnergySource.CAPACITY_YIELD: "Kurulu güç ve yıllık verim varsayımı",
    AnnualEnergySource.ANNUAL_ENERGY_UNKNOWN: "Yıllık üretim bilgisi eksik",
}

LEFT_OUT_LABELS: dict[str, str] = {
    "no_production": "Üretim verisi yok",
    "wrong_reading": "Hatalı sıfır okuması",
    "clock": "Üretim kayıtlarında saat kayması",
    "no_plan": "KGÜP yok",
    "invalid_forecast": "Geçersiz tahmin",
    "provisional_forecast": "Ön tahmin",
    "no_forecast": "Tahmin yok",
    "provisional_meter": "Geçici ölçüm",
    "late_forecast": "KGÜP bildirim süresine yetişmeyen tahmin",
    "recalculated_forecast": "Model tahmini",
    "unverified_meter": "Ölçüm doğrulanamadı",
    "ambiguous_ceiling": "Açık için hangi tavanın uygulanacağı belirsiz",
    "price_out_of_range": "Piyasa fiyatı sınır dışında, kontrol gerekiyor",
    "missing_price": "Piyasa fiyatı yok",
    "missing_direction": "Sistem yönü bilinmiyor",
    "rate_missing": "Piyasa oranı bilinmiyor",
    "curtailed": "Üretim kısıtlandı",
    "grid_outage": "Şebeke kesintisi",
    "quarter_hour": "15 dakikalık uzlaştırma dönemi",
}

REFUSAL_MESSAGES: dict[PackRefusalCode, str] = {
    PackRefusalCode.INVALID_PERIOD: (
        "En az 25, en çok 92 tam gün seçin ve bugünü dışarıda bırakın."
    ),
    PackRefusalCode.UNSUPPORTED_PLANT: (
        "Bu santralin üretim veya ölçüm yapısı saatlik karşılaştırmaya uygun değil."
    ),
    PackRefusalCode.CAPACITY_UNKNOWN: (
        "Seçtiğiniz dönemde santralin geçerli gücünü ya da üretim sınırını doğrulayamadık."
    ),
    PackRefusalCode.PROVISIONAL_ONLY: (
        "Yalnızca geçici üretim verisi var, uzlaştırma ölçümü henüz yok."
    ),
    PackRefusalCode.SETTLEMENT_UNVERIFIED: (
        "İnceleme günü veya sonrasında uzlaştırma verisinin yeniden okunduğunu doğrulayamadık."
    ),
    PackRefusalCode.NO_FIRST_KGUP: ("Bu santralin sayacıyla eşleşen KGÜP'ü bulamadık."),
    PackRefusalCode.INSUFFICIENT_PAIRED_DAYS: (
        "Karşılaştırma için en az {required_days} gün gerekiyor, elimizde {days} gün var."
    ),
    PackRefusalCode.INSUFFICIENT_PAIRED_HOURS: (
        "Karşılaştırılabilen {hours} saat var, en az {required_hours} saat gerekiyor."
    ),
    PackRefusalCode.CLOCK_SHIFT: "Üretim kayıtlarında saat kayması saptadık.",
    PackRefusalCode.CLOCK_UNVERIFIED: (
        "Üretim kayıtlarının doğru saate ait olduğunu doğrulayamadık."
    ),
    PackRefusalCode.DECLARED_STOPS: "Bildirilen duruşlar gündüz saatlerinin %2'sini aşıyor.",
    PackRefusalCode.UNDECLARED_STOP: (
        "Üretimde duruş saptadık, ancak o saatler için duruş kaydı bulamadık."
    ),
    PackRefusalCode.ZERO_RUN_UNVERIFIED: (
        "Gündüz art arda birkaç saat üretimin neden sıfır göründüğünü doğrulayamadık."
    ),
    PackRefusalCode.NO_LIVE_FORECAST: ("Seçtiğiniz dönemde KGÜP tahmini bulamadık."),
    PackRefusalCode.HOLIDAY_CALENDAR_UNKNOWN: (
        "Resmî tatil takvimini doğrulayamadığımız için inceleme gününü belirleyemedik."
    ),
    PackRefusalCode.DELETED_DAYS: ("Bu santralin son 12 ayda tahmini silinen günleri var."),
}

CUSTOMER_REFUSAL_OVERRIDES: dict[PackRefusalCode, str] = {
    PackRefusalCode.INVALID_PERIOD: (
        "Karşılaştırma, tamamlanmış 25 ila 92 günlük dönemler için yapılabiliyor."
    ),
    PackRefusalCode.SETTLEMENT_UNVERIFIED: ("Bu dönemin nihai uzlaştırma verisini henüz almadık."),
    PackRefusalCode.HOLIDAY_CALENDAR_UNKNOWN: (
        "Bu dönemin nihai uzlaştırma tarihini henüz belirleyemedik."
    ),
    PackRefusalCode.NO_LIVE_FORECAST: ("Bu dönemde KGÜP tahmini yok."),
}


def format_tr_decimal(value: Decimal, decimals: int) -> str:
    quantum = Decimal(1) if decimals == 0 else Decimal(10) ** (-decimals)
    rounded = value.quantize(quantum, rounding=ROUND_HALF_UP)
    if rounded == 0:
        rounded = Decimal(0).quantize(quantum)
    with translation.override("tr"):
        return number_format(rounded, decimals, use_l10n=True, force_grouping=True)


def format_tr_int(value: int) -> str:
    with translation.override("tr"):
        return number_format(value, 0, use_l10n=True, force_grouping=True)


def format_tr_date(value: date) -> str:
    with translation.override("tr"):
        return date_format(value, "j F Y")


def format_tr_datetime(value: datetime) -> str:
    moment = local(value)
    return f"{format_tr_date(moment.date())} {moment:%H.%M}"


def format_tr_period(first_day: date, last_day: date) -> str:
    return f"{format_tr_date(first_day)} – {format_tr_date(last_day)}"


def format_refusal_message(code: PackRefusalCode, **params: int) -> str:
    template = REFUSAL_MESSAGES[code]
    return template.format(**params) if params else template


def format_customer_refusal_message(code: PackRefusalCode, **params: int) -> str:
    template = CUSTOMER_REFUSAL_OVERRIDES.get(code, REFUSAL_MESSAGES[code])
    return template.format(**params) if params else template


def partial_cost_note(priced_hours: int) -> str:
    return f"Toplam, yalnızca hesaplayabildiğimiz {format_tr_int(priced_hours)} saati kapsıyor."


def vat_note(vat_included: bool) -> str:
    return "KDV dahil" if vat_included else "KDV hariç"


def non_final_rate_note(year: int | None) -> str:
    if year is not None:
        return (
            f"{year} için kullandığımız bazı piyasa oranları henüz kesinleşmedi. "
            "Oranlar değişirse tahmini hata maliyeti de değişebilir."
        )
    return (
        "Hesapta kullandığımız bazı piyasa oranları henüz kesinleşmedi. "
        "Oranlar değişirse tahmini hata maliyeti de değişebilir."
    )


def breakeven_sentence(
    annual_price_tl: Decimal,
    vat_included: bool,
    annual_mwh: Decimal,
    breakeven_tl_mwh: Decimal,
) -> str:
    return (
        f"Yıllık ücret {format_tr_decimal(annual_price_tl, 2)} TL ({vat_note(vat_included)}). "
        f"Yılda {format_tr_decimal(annual_mwh, 0)} MWh üretirseniz bu ücreti karşılamak için "
        f"MWh başına {format_tr_decimal(breakeven_tl_mwh, 2)} TL tasarruf etmeniz gerekir."
    )


def seasonality_warning(measured_days: int) -> str:
    return (
        f"Üretiminiz mevsime göre değiştiği için {measured_days} günlük ortalama "
        "tüm yılı yansıtmayabilir."
    )


def settlement_review_sentence(review_date: date) -> str:
    return (
        "Deneme sonucunu nihai bildirimden bir takvim günü sonra, genellikle ayın 16'sında "
        f"inceleriz. Bu dönem için inceleme günü {format_tr_date(review_date)}. "
        "Geçici ölçümler değişebileceği için denemeyi bu verilerle kapatmıyoruz."
    )


def trial_delivery_sentence(
    expected_days: int, on_time_days: int, late_days: int, missed_days: int
) -> str:
    if on_time_days == expected_days and late_days == 0 and missed_days == 0:
        return f"{expected_days} günün tamamında KGÜP tahmini vardı."
    return (
        f"{expected_days} gün için tahmin bekliyordunuz. "
        f"Tahminler {on_time_days} gün zamanında hazırdı, {late_days} gün geç kaldı. "
        f"{missed_days} gün kullanılabilir tahmin yoktu."
    )


def recalculated_note(recalculated_days: int, *, include_count: bool = True) -> str:
    if not include_count:
        return f"Model tahminlerini hata hesabına katmadık. {MODEL_FORECAST_METHOD}"
    return (
        f"{recalculated_days} gün için model tahmini var. "
        f"Bu tahminleri hata hesabına katmadık. {MODEL_FORECAST_METHOD}"
    )


def late_forecasts_note(late_days: int) -> str:
    return (
        f"{late_days} gün tahminimiz KGÜP bildirim süresine yetişmedi. "
        "Bu günleri hata hesabına katmadık."
    )


def missed_days_note(missed_days: int) -> str:
    return (
        f"{missed_days} gün için kullanılabilir KGÜP tahmini yok. "
        "Bu günleri hata hesabına katmadık."
    )


def forecast_origin_notes(
    *,
    live_late_days: int,
    recalculated_days: int,
    missing_days: int,
    include_recalculated_count: bool = True,
) -> list[str]:
    notes: list[str] = []
    if recalculated_days > 0:
        notes.append(recalculated_note(recalculated_days, include_count=include_recalculated_count))
    if live_late_days > 0:
        notes.append(late_forecasts_note(live_late_days))
    if missing_days > 0:
        notes.append(missed_days_note(missing_days))
    if not notes:
        notes.append(ALL_LIVE_FORECASTS_NOTE)
    return notes


def verified_meter_notes(status: MeterStatus) -> list[str]:
    notes = [VERIFIED_SETTLEMENT_ONLY_NOTE]
    if status == MeterStatus.SETTLEMENT_RECHECKED:
        notes.append(RECHECKED_NOT_CONFIRMED_NOTE)
    return notes
