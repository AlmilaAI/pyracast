# ruff: noqa: RUF001 -- contains Turkish workbook labels.
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from io import BytesIO
from typing import Any

import xlsxwriter

from pyracast.languages import Language
from pyracast.xlsx.styles import (
    DATE_FORMAT,
    DOC_NOTE_BG,
    DOC_TINT_BG,
    FONT_NAME,
    FONT_SIZE,
    MOMENT_FORMAT,
    SECTION_FG,
    TEXT_COLOR,
    TEXT_FORMAT,
    TIME_FORMAT,
    StyleRegistry,
    number_format,
)
from pyracast.xlsx.widths import (
    XLSXWRITER_MAX_WIDTH,
    WidthTracker,
    header_height,
)

TRIAL_DAYS = 30
HOUR_CAPACITY = 720
DAYS_FIRST_ROW = 2
DAYS_LAST_ROW = DAYS_FIRST_ROW + TRIAL_DAYS - 1
HOURS_FIRST_ROW = 2
HOURS_LAST_ROW = HOURS_FIRST_ROW + HOUR_CAPACITY - 1
MISSING_DISPLAY = "—"

_PAPER_A4 = 9
_FIXED_CREATED = datetime(2026, 12, 30, 0, 0)
_INPUT_BG = "#EEF6F5"
_INPUT_BORDER = "#94A3B8"
_TABLE_BORDER = "#CBD5E1"
_MIN_DATE = date(2020, 1, 1)
_MAX_DATE = date(2099, 12, 31)
_MIN_CLOCK = time(0, 1)
_MAX_CLOCK = time(23, 59)
_MAX_ENERGY_MWH = 1_000_000.0


@dataclass(frozen=True, slots=True)
class _Copy:
    title: str
    summary_sheet: str
    days_sheet: str
    hours_sheet: str
    banner_title: str
    banner_subtitle: str
    # Status tokens (used both visibly and in formula comparisons)
    yes: str
    pending: str
    on_time: str
    late: str
    missing: str
    invalid: str
    blind: str
    not_blind: str
    unverified: str
    scored: str
    day_invalid: str
    day_missing: str
    day_late: str
    day_blinding: str
    day_no_pairs: str
    ready: str
    incomplete: str
    excluded: str
    bad_date_hour: str
    outside_trial: str
    duplicate: str
    outside_daylight: str
    unsupported_status: str
    invalid_val: str
    day_dropped: str
    # Dropdown choices
    meter_points: tuple[str, ...]
    excluded_statuses: tuple[str, str, str]
    eligible_statuses: tuple[str, str]
    # Validation prompts
    date_prompt_title: str
    date_prompt: str
    clock_prompt_title: str
    clock_prompt: str
    moment_prompt_title: str
    moment_prompt: str
    missing_prompt_title: str
    missing_prompt: str
    hour_prompt_title: str
    hour_prompt: str
    energy_prompt_title: str
    energy_prompt: str
    status_prompt_title: str
    status_prompt: str
    # Summary labels
    sec_setup: str
    col_guide: str
    setup_start: str
    setup_start_note: str
    setup_cutoff: str
    setup_cutoff_note: str
    setup_point: str
    setup_point_note: str
    setup_source: str
    setup_source_note: str
    setup_outage: str
    setup_outage_note: str
    setup_sun: str
    setup_sun_note: str
    setup_unit: str
    setup_unit_val: str
    setup_unit_note: str
    setup_paste: str
    setup_paste_val: str
    setup_paste_note: str
    sec_accuracy: str
    col_buyer: str
    col_pyracast: str
    col_note: str
    acc_scored_days: str
    acc_scored_days_note: str
    acc_paired_hours: str
    acc_paired_hours_note: str
    acc_paired_meter: str
    acc_paired_meter_note: str
    acc_abs_err: str
    acc_abs_err_note: str
    acc_mae: str
    acc_mae_note: str
    acc_pct: str
    acc_pct_note: str
    sec_delivery: str
    del_on_time: str
    del_on_time_note: str
    del_late: str
    del_late_note: str
    del_missing: str
    del_missing_note: str
    del_invalid: str
    del_invalid_note: str
    del_pending: str
    del_pending_note: str
    unusable_missing: str
    unusable_missing_note: str
    unusable_late: str
    unusable_late_note: str
    unusable_blinding: str
    unusable_blinding_note: str
    unusable_invalid: str
    unusable_invalid_note: str
    unusable_no_pairs: str
    unusable_no_pairs_note: str
    trial_pending: str
    trial_pending_note: str
    sec_coverage: str
    col_count: str
    cov_expected_all: str
    cov_expected_all_note: str
    cov_expected_scored: str
    cov_expected_scored_note: str
    cov_paired: str
    cov_paired_note: str
    cov_excluded: str
    cov_excluded_note: str
    cov_missing_buyer: str
    cov_missing_buyer_note: str
    cov_missing_pyracast: str
    cov_missing_pyracast_note: str
    cov_missing_meter: str
    cov_missing_meter_note: str
    cov_duplicates: str
    cov_duplicates_note: str
    cov_other_invalid: str
    cov_other_invalid_note: str
    sec_worst_buyer: str
    sec_worst_pyracast: str
    worst_rank: str
    worst_date: str
    worst_buyer_mae: str
    worst_pyracast_mae: str
    worst_paired: str
    worst_expected: str
    worst_filter_note: str
    # Days sheet headers (28 columns: A..AB)
    days_headers: tuple[str, ...]
    # Hours sheet headers (11 columns: A..K)
    hours_headers: tuple[str, ...]


_COPY: dict[Language, _Copy] = {
    "en": _Copy(
        title="Pyracast 30-day blind solar forecast trial",
        summary_sheet="Summary",
        days_sheet="Days",
        hours_sheet="Hours",
        banner_title="30-day blind solar forecast trial",
        banner_subtitle=(
            "Shaded cells are inputs. White cells calculate automatically. "
            "All dates and timestamps use Türkiye time (UTC+3)."
        ),
        yes="Yes",
        pending="Pending",
        on_time="On time",
        late="Late",
        missing="Missing",
        invalid="Invalid",
        blind="Blind",
        not_blind="Not blind",
        unverified="Unverified",
        scored="Scored",
        day_invalid="Invalid record",
        day_missing="Missing forecast",
        day_late="Late forecast",
        day_blinding="Blinding failed",
        day_no_pairs="No scored hours",
        ready="Ready",
        incomplete="Incomplete",
        excluded="Excluded",
        bad_date_hour="Invalid date/hour",
        outside_trial="Date outside trial",
        duplicate="Duplicate hour",
        outside_daylight="Outside daylight",
        unsupported_status="Unsupported status",
        invalid_val="Invalid value",
        day_dropped="Day dropped",
        meter_points=("Grid export (UEVM / settlement)", "Inverter AC (verified meter)"),
        excluded_statuses=(
            "Restricted meter (quarter/hour)",
            "Faulty / invalid meter",
            "Pre-agreed exclusion",
        ),
        eligible_statuses=(
            "Recorded outage (eligible)",
            "Recorded grid limit (eligible)",
        ),
        date_prompt_title="Full date",
        date_prompt="Enter a full calendar date (dd mmm yyyy).",
        clock_prompt_title="Clock time (UTC+3)",
        clock_prompt="Enter your chosen ordinary D-1 gate clock (HH:MM, Türkiye time).",
        moment_prompt_title="Full timestamp (UTC+3)",
        moment_prompt=(
            "Enter full date and time (dd mmm yyyy hh:mm). "
            "D-1 at/after cutoff or across midnight on D counts as Late."
        ),
        missing_prompt_title="Confirm missing",
        missing_prompt=(
            "Select Yes only to confirm no forecast arrived or mail had no usable figures for D. "
            "Leave blank while entering hours."
        ),
        hour_prompt_title="Hour start (HH:00)",
        hour_prompt=(
            "Enter whole hour start in Türkiye time (08:00 or matching delivery-date timestamp)."
        ),
        energy_prompt_title="Energy (MWh)",
        energy_prompt="Nonnegative MWh. Leave missing values blank; divide kWh by 1,000.",
        status_prompt_title="Meter / hour status",
        status_prompt=(
            "Blank or Recorded outage/grid limit stays scored. "
            "Meter restriction/fault excludes both sides. Log context in Event / reason note."
        ),
        sec_setup="1. Trial setup (enter once before Day 1)",
        col_guide="Rule / paste guide",
        setup_start="Trial start date (Day 1 delivery)",
        setup_start_note="Populates the 30 chronological delivery dates on Days.",
        setup_cutoff="D-1 cutoff clock (Türkiye time, UTC+3)",
        setup_cutoff_note="Pick one ordinary gate (GÖP or first KGÜP); keep fixed for 30 days.",
        setup_point="Measurement point",
        setup_point_note="Lock one point before Day 1; never mix grid export and inverter AC.",
        setup_source="Verified meter source",
        setup_source_note="Settled UEVM injection or verified export series for the agreed point.",
        setup_outage="Pre-agreed outage & exclusion rule",
        setup_outage_note=(
            "Recorded outages/limits stay eligible with valid meter (incl. 0); "
            "flag restricted/faulty meters in Meter / hour status; "
            "log context in Event / reason note."
        ),
        setup_sun="Independent sunrise/sunset source",
        setup_sun_note="Agree before opening forecasts; never derive daylight from actual > 0.",
        setup_unit="Energy unit (fixed)",
        setup_unit_val="MWh",
        setup_unit_note="Check attachment header unit; divide kWh values by 1,000 before pasting.",
        setup_paste="Where to paste values",
        setup_paste_val="Shaded cells on Days & Hours",
        setup_paste_note=(
            "Pyracast: D-1 regular attachment (no -HHMM) -> Hourly values -> block D -> "
            "1st Forecast column untouched."
        ),
        sec_accuracy="2. Trial accuracy (common eligible daylight hours)",
        col_buyer="Buyer",
        col_pyracast="Pyracast",
        col_note="Rule",
        acc_scored_days="Scored days (of 30)",
        acc_scored_days_note="Both sides on time on D-1, blind, and at least 1 common hour.",
        acc_paired_hours="Paired scored hours",
        acc_paired_hours_note="Unique unexcluded daylight hours with all three valid energies.",
        acc_paired_meter="Paired actual production (MWh)",
        acc_paired_meter_note="Sum of meter readings across paired scored hours.",
        acc_abs_err="Total absolute error (MWh)",
        acc_abs_err_note="Sum of |forecast - meter| across paired scored hours.",
        acc_mae="Mean absolute error (MWh/h)",
        acc_mae_note="Total |error| / paired hours (— when no paired hours).",
        acc_pct="Error as % of production (%)",
        acc_pct_note="100 x sum(|error|) / sum(meter) (— at zero production).",
        sec_delivery="3. Delivery reliability & unusable days (of 30)",
        del_on_time="On-time days (of 30)",
        del_on_time_note="Dated D-1, strictly before cutoff, with >= 1 usable daylight hour.",
        del_late="Late days (of 30)",
        del_late_note=(
            "Usable forecast received at/after D-1 cutoff (including across midnight on D)."
        ),
        del_missing="Confirmed missing days (of 30)",
        del_missing_note=(
            "Confirmed via Yes when no forecast arrived or mail had no usable figures for D."
        ),
        del_invalid="Invalid record days (of 30)",
        del_invalid_note=(
            "Time-only, pre-D-1/post-D date, pasted #N/A/error, bad flag, or invalid hour data."
        ),
        del_pending="Pending days (of 30)",
        del_pending_note="Unfinished entry (hours not pasted yet); distinct from confirmed misses.",
        unusable_missing="Unusable days: missing forecast",
        unusable_missing_note="Dropped from both scores.",
        unusable_late="Unusable days: late forecast",
        unusable_late_note="Dropped from both scores.",
        unusable_blinding="Unusable days: blinding failed",
        unusable_blinding_note="Equal freeze/view, earlier view, or unverified first-view time.",
        unusable_invalid="Unusable days: invalid record",
        unusable_invalid_note="Invalid timestamp, wrong date, or invalid daylight bounds.",
        unusable_no_pairs="Unusable days: no scored hours",
        unusable_no_pairs_note="Both on time and blind, but 0 common valid daylight hours.",
        trial_pending="Pending trial days",
        trial_pending_note="Awaiting day or hour entries.",
        sec_coverage="4. Hourly coverage & input checks",
        col_count="Count",
        cov_expected_all="Expected daylight hours (all Days)",
        cov_expected_all_note="Sum of declared daylight hours across Days.",
        cov_expected_scored="Expected daylight hours (eligible days)",
        cov_expected_scored_note="Declared daylight hours on eligible blind on-time days.",
        cov_paired="Paired scored hours",
        cov_paired_note="Common daylight hours scored for both sides.",
        cov_excluded="Excluded daylight hours (eligible days)",
        cov_excluded_note=(
            "Daylight hours excluded by restricted/faulty meter or pre-agreed exclusion."
        ),
        cov_missing_buyer="Missing buyer forecast hours (eligible days)",
        cov_missing_buyer_note="Blank, invalid, duplicate, or unentered daylight hours.",
        cov_missing_pyracast="Missing Pyracast forecast hours (eligible days)",
        cov_missing_pyracast_note="Includes attachment-omitted zero boundary hours & gaps.",
        cov_missing_meter="Missing meter hours (eligible days)",
        cov_missing_meter_note="Blank, invalid, duplicate, or unentered meter hours.",
        cov_duplicates="Duplicate hour rows (Hours sheet)",
        cov_duplicates_note="Both copies are flagged and excluded from both scores.",
        cov_other_invalid="Other invalid or out-of-daylight rows",
        cov_other_invalid_note=(
            "Wrong date, night hours, unsupported status, text, errors, or negative energy."
        ),
        sec_worst_buyer="5. Worst 3 scored days — Buyer (unrounded daily MAE, earlier date first)",
        sec_worst_pyracast=(
            "6. Worst 3 scored days — Pyracast (unrounded daily MAE, earlier date first)"
        ),
        worst_rank="Rank",
        worst_date="Delivery date",
        worst_buyer_mae="Buyer MAE (MWh/h)",
        worst_pyracast_mae="Pyracast MAE (MWh/h)",
        worst_paired="Paired hours",
        worst_expected="Expected hours",
        worst_filter_note=(
            "Filter the Hours sheet by Delivery date to inspect both hourly absolute errors."
        ),
        days_headers=(
            "Day",
            "Delivery date",
            "First daylight hour (HH:00)",
            "Last daylight hour start (HH:00)",
            "Expected daylight hours",
            "Buyer freeze (D-1, UTC+3)",
            "Buyer missing?",
            "Pyracast receipt (D-1, UTC+3)",
            "Pyracast missing?",
            "First view of Pyracast (UTC+3)",
            "Buyer delivery",
            "Pyracast delivery",
            "Blinding",
            "Day status",
            "Paired hours",
            "Excluded hours",
            "Missing buyer hours",
            "Missing Pyracast hours",
            "Missing meter hours",
            "Paired meter (MWh)",
            "Buyer |error| sum (MWh)",
            "Pyracast |error| sum (MWh)",
            "Buyer MAE (MWh/h)",
            "Pyracast MAE (MWh/h)",
            "Buyer error (% prod)",
            "Pyracast error (% prod)",
            "Buyer worst-day rank",
            "Pyracast worst-day rank",
        ),
        hours_headers=(
            "Delivery date",
            "Hour start (HH:00)",
            "Buyer forecast (MWh)",
            "Pyracast forecast (MWh)",
            "Meter actual (MWh)",
            "Meter / hour status",
            "Event / reason note",
            "Slot key",
            "Row check",
            "Scoring status",
            "Buyer |error| (MWh)",
            "Pyracast |error| (MWh)",
        ),
    ),
    "tr": _Copy(
        title="Pyracast 30 günlük kör güneş tahmini denemesi",
        summary_sheet="Özet",
        days_sheet="Günler",
        hours_sheet="Saatler",
        banner_title="30 günlük kör güneş tahmini denemesi",
        banner_subtitle=(
            "Gölgeli hücreler giriş alanıdır. Beyaz hücreler kendiliğinden hesaplanır. "
            "Tüm tarih ve saatler Türkiye saatiyle (UTC+3) girilir."
        ),
        yes="Evet",
        pending="Bekliyor",
        on_time="Zamanında",
        late="Geç",
        missing="Eksik",
        invalid="Geçersiz",
        blind="Kör",
        not_blind="Kör değil",
        unverified="Doğrulanmadı",
        scored="Puanlandı",
        day_invalid="Geçersiz kayıt",
        day_missing="Eksik tahmin",
        day_late="Geç tahmin",
        day_blinding="Körlük sağlanmadı",
        day_no_pairs="Puanlanan saat yok",
        ready="Hazır",
        incomplete="Eksik veri",
        excluded="Dışlandı",
        bad_date_hour="Geçersiz tarih/saat",
        outside_trial="Deneme dışı tarih",
        duplicate="Yinelenen saat",
        outside_daylight="Gün ışığı dışı",
        unsupported_status="Desteklenmeyen durum",
        invalid_val="Geçersiz değer",
        day_dropped="Gün puan dışı",
        meter_points=("Şebeke verişi (UEVM / uzlaştırma)", "İnverter AC (doğrulanmış sayaç)"),
        excluded_statuses=(
            "Kısıtlı sayaç (çeyrek/saat)",
            "Arızalı / geçersiz sayaç",
            "Önceden kararlaştırılan dışlama",
        ),
        eligible_statuses=(
            "Kayıtlı duruş (puanlanır)",
            "Kayıtlı şebeke sınırı (puanlanır)",
        ),
        date_prompt_title="Tam tarih",
        date_prompt="Tam takvim tarihi girin (dd mmm yyyy).",
        clock_prompt_title="Kesim saati (UTC+3)",
        clock_prompt="Seçtiğiniz olağan D-1 kapı saatini girin (SS:DD, Türkiye saati).",
        moment_prompt_title="Tam tarih ve saat (UTC+3)",
        moment_prompt=(
            "Tarih ve saati birlikte girin (dd mmm yyyy hh:mm). "
            "D-1 kesim anı/sonrası veya D günü gece yarısı sonrası Geç sayılır."
        ),
        missing_prompt_title="Eksik onayı",
        missing_prompt=(
            "Yalnız tahmin ulaşmadığında veya e-postada D için kullanılabilir sayı olmadığında "
            "Evet seçin. Saatleri girerken boş bırakın."
        ),
        hour_prompt_title="Saat başlangıcı (HH:00)",
        hour_prompt=(
            "Türkiye saatiyle tam saat başlangıcı girin (08:00 veya teslim günlü saat damgası)."
        ),
        energy_prompt_title="Enerji (MWh)",
        energy_prompt="Negatif olmayan MWh girin. Eksik saati boş bırakın; kWh'yi 1.000'e bölün.",
        status_prompt_title="Sayaç / saat durumu",
        status_prompt=(
            "Boş veya Kayıtlı duruş/şebeke sınırı puanlanır. "
            "Sayaç kısıtı/arızası saati iki taraftan çıkarır. Bağlamı Olay / neden notu'na yazın."
        ),
        sec_setup="1. Deneme kurulumu (1. günden önce bir kez girin)",
        col_guide="Kural / yapıştırma notu",
        setup_start="Deneme başlangıç tarihi (1. teslim günü)",
        setup_start_note="Günler sayfasındaki 30 ardışık teslim tarihini doldurur.",
        setup_cutoff="D-1 kesim saati (Türkiye saati, UTC+3)",
        setup_cutoff_note="Tek olağan kapı seçin (GÖP veya ilk KGÜP); 30 gün sabit tutun.",
        setup_point="Ölçüm noktası",
        setup_point_note=(
            "1. günden önce tek nokta seçin; şebeke verişi ile inverter AC karışmasın."
        ),
        setup_source="Doğrulanmış sayaç kaynağı",
        setup_source_note="Kesinleşmiş UEVM verişi veya seçilen noktanın doğrulanmış veriş serisi.",
        setup_outage="Önceden kararlaştırılan duruş ve dışlama kuralı",
        setup_outage_note=(
            "Kayıtlı duruş/sınır geçerli sayaçla (0 dahil) puanlanır; kısıtlı/arızalı sayacı "
            "Sayaç / saat durumu'nda seçin; bağlamı Olay / neden notu'na yazın."
        ),
        setup_sun="Bağımsız gün doğumu/batımı kaynağı",
        setup_sun_note="Tahminleri açmadan önce belirleyin; üretim > 0 ile gün ışığı seçmeyin.",
        setup_unit="Enerji birimi (sabit)",
        setup_unit_val="MWh",
        setup_unit_note=(
            "Ek başlığındaki birimi denetleyin; kWh değerlerini 1.000'e bölüp yapıştırın."
        ),
        setup_paste="Değerler nereye yapıştırılır",
        setup_paste_val="Günler ve Saatler gölgeli hücreler",
        setup_paste_note=(
            "Pyracast: D-1 olağan e-posta eki (-HHMM olmadan) -> Saatlik değerler -> D bloğu -> "
            "ilk Tahmin sütunu, senaryo değiştirmeden."
        ),
        sec_accuracy="2. Deneme doğruluğu (ortak uygun gün ışığı saatleri)",
        col_buyer="Alıcı",
        col_pyracast="Pyracast",
        col_note="Kural",
        acc_scored_days="Puanlanan gün (30 üzerinden)",
        acc_scored_days_note="İki taraf da D-1 zamanında, kör ve en az 1 ortak saat.",
        acc_paired_hours="Eşleşen puanlı saat",
        acc_paired_hours_note=(
            "Üç geçerli enerjiye sahip benzersiz ve dışlanmamış gün ışığı saatleri."
        ),
        acc_paired_meter="Eşleşen gerçek üretim (MWh)",
        acc_paired_meter_note="Eşleşen puanlı saatlerdeki sayaç okumalarının toplamı.",
        acc_abs_err="Toplam mutlak hata (MWh)",
        acc_abs_err_note="Eşleşen saatlerde |tahmin - sayaç| toplamı.",
        acc_mae="Ortalama mutlak hata (MWh/saat)",
        acc_mae_note="Toplam |hata| / eşleşen saat (eşleşme yoksa —).",
        acc_pct="Üretime göre hata (%)",
        acc_pct_note="100 x toplam(|hata|) / toplam(sayaç) (sıfır üretimde —).",
        sec_delivery="3. Teslim güvenilirliği ve puan dışı günler (30 üzerinden)",
        del_on_time="Zamanında gün (30 üzerinden)",
        del_on_time_note="D-1 tarihli, kesimden önce ve en az 1 kullanılabilir gün ışığı saati.",
        del_late="Geç gün (30 üzerinden)",
        del_late_note=(
            "D-1 kesim anı/sonrası veya D günü gece yarısı sonrası gelen kullanılabilir tahmin."
        ),
        del_missing="Doğrulanmış eksik gün (30 üzerinden)",
        del_missing_note=(
            "Tahmin ulaşmadığında veya e-postada D için sayı olmadığında Evet ile onaylanır."
        ),
        del_invalid="Geçersiz kayıt günü (30 üzerinden)",
        del_invalid_note=(
            "Yalnız saat, D-1 öncesi/D sonrası tarih, yapıştırılan #YOK/hata veya geçersiz veri."
        ),
        del_pending="Bekleyen gün (30 üzerinden)",
        del_pending_note=(
            "Tamamlanmamış giriş (saatler henüz girilmedi); doğrulanmış eksikten ayrı tutulur."
        ),
        unusable_missing="Puan dışı gün: eksik tahmin",
        unusable_missing_note="İki tarafın puanından da düşülür.",
        unusable_late="Puan dışı gün: geç tahmin",
        unusable_late_note="İki tarafın puanından da düşülür.",
        unusable_blinding="Puan dışı gün: körlük sağlanmadı",
        unusable_blinding_note="Eşit dondurma/açma, erken açma veya doğrulanmamış ilk açma zamanı.",
        unusable_invalid="Puan dışı gün: geçersiz kayıt",
        unusable_invalid_note=(
            "Geçersiz zaman damgası, yanlış tarih veya geçersiz gün ışığı sınırı."
        ),
        unusable_no_pairs="Puan dışı gün: puanlanan saat yok",
        unusable_no_pairs_note="İki taraf da zamanında ve kör, ancak 0 ortak geçerli saat.",
        trial_pending="Bekleyen deneme günü",
        trial_pending_note="Gün veya saat girişi bekleniyor.",
        sec_coverage="4. Saatlik kapsam ve veri kontrolleri",
        col_count="Sayı",
        cov_expected_all="Beklenen gün ışığı saati (tüm Günler)",
        cov_expected_all_note="Günler sayfasında bildirilen gün ışığı saatlerinin toplamı.",
        cov_expected_scored="Beklenen gün ışığı saati (uygun günler)",
        cov_expected_scored_note=(
            "Zamanında ve kör teslim edilen uygun günlerdeki gün ışığı saatleri."
        ),
        cov_paired="Eşleşen puanlı saat",
        cov_paired_note="İki taraf için de puanlanan ortak gün ışığı saatleri.",
        cov_excluded="Dışlanan gün ışığı saati (uygun günler)",
        cov_excluded_note=(
            "Kısıtlı/arızalı sayaç veya önceden kararlaştırılan dışlama ile çıkarılan saatler."
        ),
        cov_missing_buyer="Eksik alıcı tahmin saati (uygun günler)",
        cov_missing_buyer_note="Boş, geçersiz, yinelenen veya hiç girilmemiş gün ışığı saatleri.",
        cov_missing_pyracast="Eksik Pyracast tahmin saati (uygun günler)",
        cov_missing_pyracast_note="Ekte sıfıra yuvarlanıp düşen sınır saatleri ve boşluklar dahil.",
        cov_missing_meter="Eksik sayaç saati (uygun günler)",
        cov_missing_meter_note="Boş, geçersiz, yinelenen veya hiç girilmemiş sayaç saatleri.",
        cov_duplicates="Yinelenen saat satırı (Saatler)",
        cov_duplicates_note="Yinelenen satırların tümü işaretlenir ve iki puandan da çıkarılır.",
        cov_other_invalid="Diğer geçersiz veya gün ışığı dışı satır",
        cov_other_invalid_note=(
            "Yanlış tarih, gece saatleri, desteklenmeyen durum, metin, hata veya negatif enerji."
        ),
        sec_worst_buyer=(
            "5. En kötü 3 puanlanan gün — Alıcı (yuvarlanmamış günlük MAE, erken tarih önce)"
        ),
        sec_worst_pyracast=(
            "6. En kötü 3 puanlanan gün — Pyracast (yuvarlanmamış günlük MAE, erken tarih önce)"
        ),
        worst_rank="Sıra",
        worst_date="Teslim tarihi",
        worst_buyer_mae="Alıcı MAE (MWh/saat)",
        worst_pyracast_mae="Pyracast MAE (MWh/saat)",
        worst_paired="Eşleşen saat",
        worst_expected="Beklenen saat",
        worst_filter_note=(
            "İki tarafın saatlik mutlak hatalarını görmek için Saatler sayfasını "
            "Teslim tarihine göre filtreleyin."
        ),
        days_headers=(
            "Gün",
            "Teslim tarihi",
            "İlk gün ışığı saati (HH:00)",
            "Son gün ışığı saat başı (HH:00)",
            "Beklenen gün ışığı saati",
            "Alıcı dondurma (D-1, UTC+3)",
            "Alıcı eksik mi?",
            "Pyracast e-posta alımı (D-1, UTC+3)",
            "Pyracast eksik mi?",
            "Pyracast ilk açılış (UTC+3)",
            "Alıcı teslimi",
            "Pyracast teslimi",
            "Körlük",
            "Gün durumu",
            "Eşleşen saat",
            "Dışlanan saat",
            "Eksik alıcı saati",
            "Eksik Pyracast saati",
            "Eksik sayaç saati",
            "Eşleşen sayaç (MWh)",
            "Alıcı |hata| toplamı (MWh)",
            "Pyracast |hata| toplamı (MWh)",
            "Alıcı MAE (MWh/saat)",
            "Pyracast MAE (MWh/saat)",
            "Alıcı hata (% üretim)",
            "Pyracast hata (% üretim)",
            "Alıcı en kötü gün sırası",
            "Pyracast en kötü gün sırası",
        ),
        hours_headers=(
            "Teslim tarihi",
            "Saat başı (HH:00)",
            "Alıcı tahmini (MWh)",
            "Pyracast tahmini (MWh)",
            "Sayaç gerçek (MWh)",
            "Sayaç / saat durumu",
            "Olay / neden notu",
            "Saat anahtarı",
            "Satır kontrolü",
            "Puanlama durumu",
            "Alıcı |hata| (MWh)",
            "Pyracast |hata| (MWh)",
        ),
    ),
}


def _sheet_ref(name: str) -> str:
    return f"'{name.replace(chr(39), chr(39) * 2)}'"


class _TrialFormats:
    def __init__(self, wb: Any, styles: StyleRegistry) -> None:
        self._wb = wb
        self.styles = styles
        self.title = self._fmt(
            {"bold": True, "font_color": SECTION_FG, "num_format": TEXT_FORMAT, "text_wrap": True}
        )
        self.note_band = self._fmt(
            {
                "bg_color": DOC_NOTE_BG,
                "num_format": TEXT_FORMAT,
                "text_wrap": True,
                "valign": "top",
            }
        )
        self.section_bar = self._fmt(
            {
                "bold": True,
                "font_color": SECTION_FG,
                "bg_color": DOC_TINT_BG,
                "num_format": TEXT_FORMAT,
                "text_wrap": True,
                "valign": "vcenter",
            }
        )
        self.subhead = self._fmt(
            {
                "bold": True,
                "font_color": SECTION_FG,
                "bg_color": DOC_TINT_BG,
                "num_format": TEXT_FORMAT,
                "align": "right",
                "valign": "vcenter",
                "text_wrap": True,
            }
        )
        self.label = self._fmt(
            {
                "num_format": TEXT_FORMAT,
                "text_wrap": True,
                "valign": "top",
                "bottom": 1,
                "bottom_color": _TABLE_BORDER,
            }
        )
        self.note = self._fmt(
            {
                "num_format": TEXT_FORMAT,
                "text_wrap": True,
                "valign": "top",
                "bottom": 1,
                "bottom_color": _TABLE_BORDER,
            }
        )
        self.calc_int = self._fmt(
            {
                "num_format": number_format(0),
                "align": "right",
                "valign": "top",
                "bottom": 1,
                "bottom_color": _TABLE_BORDER,
            }
        )
        self.calc_mwh = self._fmt(
            {
                "num_format": number_format(3),
                "align": "right",
                "valign": "top",
                "bottom": 1,
                "bottom_color": _TABLE_BORDER,
            }
        )
        self.calc_pct = self._fmt(
            {
                "num_format": number_format(2),
                "align": "right",
                "valign": "top",
                "bottom": 1,
                "bottom_color": _TABLE_BORDER,
            }
        )
        self.calc_date = self._fmt(
            {
                "num_format": DATE_FORMAT,
                "align": "left",
                "valign": "top",
                "bottom": 1,
                "bottom_color": _TABLE_BORDER,
            }
        )
        self.calc_text = self._fmt(
            {
                "num_format": TEXT_FORMAT,
                "align": "left",
                "valign": "top",
                "text_wrap": True,
                "bottom": 1,
                "bottom_color": _TABLE_BORDER,
            }
        )
        self.input_date = self._input(DATE_FORMAT, align="left")
        self.input_time = self._input(TIME_FORMAT, align="left")
        self.input_moment = self._input(MOMENT_FORMAT, align="left")
        self.input_text = self._input(TEXT_FORMAT, align="left", wrap=True)
        self.input_mwh = self._input(number_format(3), align="right")

    def _fmt(self, props: dict[str, Any]) -> Any:
        return self._wb.add_format(
            {"font_name": FONT_NAME, "font_size": FONT_SIZE, "font_color": TEXT_COLOR, **props}
        )

    def _input(self, num_fmt: str, *, align: str, wrap: bool = False) -> Any:
        props: dict[str, Any] = {
            "num_format": num_fmt,
            "align": align,
            "valign": "top",
            "bg_color": _INPUT_BG,
            "border": 1,
            "border_color": _INPUT_BORDER,
        }
        if wrap:
            props["text_wrap"] = True
        return self._fmt(props)


def _configure_print(sheet: Any, *, repeat_row_1: bool) -> None:
    sheet.set_paper(_PAPER_A4)
    sheet.set_landscape()
    sheet.fit_to_pages(1, 0)
    if repeat_row_1:
        sheet.repeat_rows(0)


def _write_summary_sheet(wb: Any, copy: _Copy, fmts: _TrialFormats) -> None:
    ws = wb.add_worksheet(copy.summary_sheet)
    d = _sheet_ref(copy.days_sheet)
    h = _sheet_ref(copy.hours_sheet)

    ws.write_string(0, 0, copy.banner_title, fmts.title)
    ws.write_string(1, 0, copy.banner_subtitle, fmts.note_band)
    for col in range(1, 6):
        ws.write_blank(1, col, None, fmts.note_band)

    # Section 1: Setup (row 4..12 -> 0-based 3..11)
    ws.write_string(3, 0, copy.sec_setup, fmts.section_bar)
    ws.write_blank(3, 1, None, fmts.section_bar)
    ws.write_string(3, 2, copy.col_guide, fmts.section_bar)
    for col in range(3, 6):
        ws.write_blank(3, col, None, fmts.section_bar)

    setup_rows: tuple[tuple[int, str, str | None, Any, str], ...] = (
        (4, copy.setup_start, None, fmts.input_date, copy.setup_start_note),
        (5, copy.setup_cutoff, None, fmts.input_time, copy.setup_cutoff_note),
        (6, copy.setup_point, None, fmts.input_text, copy.setup_point_note),
        (7, copy.setup_source, None, fmts.input_text, copy.setup_source_note),
        (8, copy.setup_outage, None, fmts.input_text, copy.setup_outage_note),
        (9, copy.setup_sun, None, fmts.input_text, copy.setup_sun_note),
        (10, copy.setup_unit, copy.setup_unit_val, fmts.calc_text, copy.setup_unit_note),
        (11, copy.setup_paste, copy.setup_paste_val, fmts.calc_text, copy.setup_paste_note),
    )
    for r, label, literal, val_fmt, note in setup_rows:
        ws.write_string(r, 0, label, fmts.label)
        if literal is None:
            ws.write_blank(r, 1, None, val_fmt)
        else:
            ws.write_string(r, 1, literal, val_fmt)
        ws.write_string(r, 2, note, fmts.note)

    ws.data_validation(
        4,
        1,
        4,
        1,
        {
            "validate": "date",
            "criteria": "between",
            "minimum": _MIN_DATE,
            "maximum": _MAX_DATE,
            "input_title": copy.date_prompt_title,
            "input_message": copy.date_prompt,
            "error_type": "stop",
        },
    )
    ws.data_validation(
        5,
        1,
        5,
        1,
        {
            "validate": "time",
            "criteria": "between",
            "minimum": _MIN_CLOCK,
            "maximum": _MAX_CLOCK,
            "input_title": copy.clock_prompt_title,
            "input_message": copy.clock_prompt,
            "error_type": "stop",
        },
    )
    ws.data_validation(
        6,
        1,
        6,
        1,
        {
            "validate": "list",
            "source": list(copy.meter_points),
            "error_type": "warning",
        },
    )

    # Section 2: Accuracy (row 14..20 -> 0-based 13..19)
    ws.write_string(13, 0, copy.sec_accuracy, fmts.section_bar)
    ws.write_string(13, 1, copy.col_buyer, fmts.subhead)
    ws.write_string(13, 2, copy.col_pyracast, fmts.subhead)
    ws.write_string(13, 3, copy.col_note, fmts.section_bar)
    for col in (4, 5):
        ws.write_blank(13, col, None, fmts.section_bar)

    accuracy_rows: tuple[tuple[int, str, str, str, Any, int | str, str], ...] = (
        (
            14,
            copy.acc_scored_days,
            f'=COUNTIF({d}!$N${DAYS_FIRST_ROW}:$N${DAYS_LAST_ROW},"{copy.scored}")',
            "=B15",
            fmts.calc_int,
            0,
            copy.acc_scored_days_note,
        ),
        (
            15,
            copy.acc_paired_hours,
            f"=SUM({d}!$O${DAYS_FIRST_ROW}:$O${DAYS_LAST_ROW})",
            "=B16",
            fmts.calc_int,
            0,
            copy.acc_paired_hours_note,
        ),
        (
            16,
            copy.acc_paired_meter,
            f'=IF(B16>0,SUM({d}!$T${DAYS_FIRST_ROW}:$T${DAYS_LAST_ROW}),"{MISSING_DISPLAY}")',
            "=B17",
            fmts.calc_mwh,
            MISSING_DISPLAY,
            copy.acc_paired_meter_note,
        ),
        (
            17,
            copy.acc_abs_err,
            f'=IF(B16>0,ROUND(SUM({d}!$U${DAYS_FIRST_ROW}:$U${DAYS_LAST_ROW}),6),"{MISSING_DISPLAY}")',
            f'=IF(C16>0,ROUND(SUM({d}!$V${DAYS_FIRST_ROW}:$V${DAYS_LAST_ROW}),6),"{MISSING_DISPLAY}")',
            fmts.calc_mwh,
            MISSING_DISPLAY,
            copy.acc_abs_err_note,
        ),
        (
            18,
            copy.acc_mae,
            f'=IF(B16>0,B18/B16,"{MISSING_DISPLAY}")',
            f'=IF(C16>0,C18/C16,"{MISSING_DISPLAY}")',
            fmts.calc_mwh,
            MISSING_DISPLAY,
            copy.acc_mae_note,
        ),
        (
            19,
            copy.acc_pct,
            f'=IF(AND(ISNUMBER(B17),B17>0),100*B18/B17,"{MISSING_DISPLAY}")',
            f'=IF(AND(ISNUMBER(C17),C17>0),100*C18/C17,"{MISSING_DISPLAY}")',
            fmts.calc_pct,
            MISSING_DISPLAY,
            copy.acc_pct_note,
        ),
    )
    for r, label, f_buyer, f_pyr, val_fmt, cached, note in accuracy_rows:
        ws.write_string(r, 0, label, fmts.label)
        ws.write_formula(r, 1, f_buyer, val_fmt, cached)
        ws.write_formula(r, 2, f_pyr, val_fmt, cached)
        ws.write_string(r, 3, note, fmts.note)

    # Section 3: Delivery & unusable days (row 22..33 -> 0-based 21..32)
    ws.write_string(21, 0, copy.sec_delivery, fmts.section_bar)
    ws.write_string(21, 1, copy.col_buyer, fmts.subhead)
    ws.write_string(21, 2, copy.col_pyracast, fmts.subhead)
    ws.write_string(21, 3, copy.col_note, fmts.section_bar)
    for col in (4, 5):
        ws.write_blank(21, col, None, fmts.section_bar)

    delivery_rows: tuple[tuple[int, str, str, int, str], ...] = (
        (22, copy.del_on_time, copy.on_time, 0, copy.del_on_time_note),
        (23, copy.del_late, copy.late, 0, copy.del_late_note),
        (24, copy.del_missing, copy.missing, 0, copy.del_missing_note),
        (25, copy.del_invalid, copy.invalid, 0, copy.del_invalid_note),
        (26, copy.del_pending, copy.pending, TRIAL_DAYS, copy.del_pending_note),
    )
    for r, label, token, cached, note in delivery_rows:
        ws.write_string(r, 0, label, fmts.label)
        ws.write_formula(
            r,
            1,
            f'=COUNTIF({d}!$K${DAYS_FIRST_ROW}:$K${DAYS_LAST_ROW},"{token}")',
            fmts.calc_int,
            cached,
        )
        ws.write_formula(
            r,
            2,
            f'=COUNTIF({d}!$L${DAYS_FIRST_ROW}:$L${DAYS_LAST_ROW},"{token}")',
            fmts.calc_int,
            cached,
        )
        ws.write_string(r, 3, note, fmts.note)

    unusable_rows: tuple[tuple[int, str, str, int, str], ...] = (
        (27, copy.unusable_missing, copy.day_missing, 0, copy.unusable_missing_note),
        (28, copy.unusable_late, copy.day_late, 0, copy.unusable_late_note),
        (29, copy.unusable_blinding, copy.day_blinding, 0, copy.unusable_blinding_note),
        (30, copy.unusable_invalid, copy.day_invalid, 0, copy.unusable_invalid_note),
        (31, copy.unusable_no_pairs, copy.day_no_pairs, 0, copy.unusable_no_pairs_note),
        (32, copy.trial_pending, copy.pending, TRIAL_DAYS, copy.trial_pending_note),
    )
    for r, label, token, cached, note in unusable_rows:
        ws.write_string(r, 0, label, fmts.label)
        ws.write_formula(
            r,
            1,
            f'=COUNTIF({d}!$N${DAYS_FIRST_ROW}:$N${DAYS_LAST_ROW},"{token}")',
            fmts.calc_int,
            cached,
        )
        ws.write_string(r, 2, MISSING_DISPLAY, fmts.calc_text)
        ws.write_string(r, 3, note, fmts.note)

    # Section 4: Coverage & input checks (row 35..44 -> 0-based 34..43)
    ws.write_string(34, 0, copy.sec_coverage, fmts.section_bar)
    ws.write_string(34, 1, copy.col_count, fmts.subhead)
    ws.write_string(34, 2, copy.col_note, fmts.section_bar)
    for col in (3, 4, 5):
        ws.write_blank(34, col, None, fmts.section_bar)

    def eligible_sum(col_letter: str) -> str:
        col_rng = f"{d}!${col_letter}${DAYS_FIRST_ROW}:${col_letter}${DAYS_LAST_ROW}"
        status_rng = f"{d}!$N${DAYS_FIRST_ROW}:$N${DAYS_LAST_ROW}"
        return (
            f'=SUMIFS({col_rng},{status_rng},"{copy.scored}")'
            f'+SUMIFS({col_rng},{status_rng},"{copy.day_no_pairs}")'
        )

    coverage_rows: tuple[tuple[int, str, str, str], ...] = (
        (
            35,
            copy.cov_expected_all,
            f"=SUM({d}!$E${DAYS_FIRST_ROW}:$E${DAYS_LAST_ROW})",
            copy.cov_expected_all_note,
        ),
        (36, copy.cov_expected_scored, eligible_sum("E"), copy.cov_expected_scored_note),
        (37, copy.cov_paired, "=B16", copy.cov_paired_note),
        (38, copy.cov_excluded, eligible_sum("P"), copy.cov_excluded_note),
        (39, copy.cov_missing_buyer, eligible_sum("Q"), copy.cov_missing_buyer_note),
        (40, copy.cov_missing_pyracast, eligible_sum("R"), copy.cov_missing_pyracast_note),
        (41, copy.cov_missing_meter, eligible_sum("S"), copy.cov_missing_meter_note),
        (
            42,
            copy.cov_duplicates,
            f'=COUNTIF({h}!$I${HOURS_FIRST_ROW}:$I${HOURS_LAST_ROW},"{copy.duplicate}")',
            copy.cov_duplicates_note,
        ),
        (
            43,
            copy.cov_other_invalid,
            (
                f'=COUNTIF({h}!$I${HOURS_FIRST_ROW}:$I${HOURS_LAST_ROW},"{copy.bad_date_hour}")'
                f'+COUNTIF({h}!$I${HOURS_FIRST_ROW}:$I${HOURS_LAST_ROW},"{copy.outside_trial}")'
                f'+COUNTIF({h}!$I${HOURS_FIRST_ROW}:$I${HOURS_LAST_ROW},"{copy.outside_daylight}")'
                f'+COUNTIF({h}!$I${HOURS_FIRST_ROW}:$I${HOURS_LAST_ROW},"{copy.unsupported_status}")'
                f'+COUNTIF({h}!$I${HOURS_FIRST_ROW}:$I${HOURS_LAST_ROW},"{copy.invalid_val}")'
            ),
            copy.cov_other_invalid_note,
        ),
    )
    for r, label, formula, note in coverage_rows:
        ws.write_string(r, 0, label, fmts.label)
        ws.write_formula(r, 1, formula, fmts.calc_int, 0)
        ws.write_string(r, 2, note, fmts.note)

    # Section 5 & 6: Worst 3 scored days per side (rows 46..57 -> 0-based 45..56)
    _write_worst_table(
        ws,
        start_row=45,
        heading=copy.sec_worst_buyer,
        headers=(
            copy.worst_rank,
            copy.worst_date,
            copy.worst_buyer_mae,
            copy.worst_pyracast_mae,
            copy.worst_paired,
            copy.worst_expected,
        ),
        days_ref=d,
        rank_col="AA",
        primary_mae_col="W",
        secondary_mae_col="X",
        fmts=fmts,
    )
    _write_worst_table(
        ws,
        start_row=51,
        heading=copy.sec_worst_pyracast,
        headers=(
            copy.worst_rank,
            copy.worst_date,
            copy.worst_pyracast_mae,
            copy.worst_buyer_mae,
            copy.worst_paired,
            copy.worst_expected,
        ),
        days_ref=d,
        rank_col="AB",
        primary_mae_col="X",
        secondary_mae_col="W",
        fmts=fmts,
    )
    ws.write_string(56, 0, copy.worst_filter_note, fmts.note_band)
    for col in range(1, 6):
        ws.write_blank(56, col, None, fmts.note_band)

    widths = (36.0, 24.0, 24.0, 26.0, 16.0, 18.0)
    for idx, width in enumerate(widths):
        ws.set_column(idx, idx, min(XLSXWRITER_MAX_WIDTH, width))
    ws.set_row(0, 24)
    ws.set_row(1, 30)
    _configure_print(ws, repeat_row_1=False)


def _write_worst_table(
    ws: Any,
    *,
    start_row: int,
    heading: str,
    headers: tuple[str, str, str, str, str, str],
    days_ref: str,
    rank_col: str,
    primary_mae_col: str,
    secondary_mae_col: str,
    fmts: _TrialFormats,
) -> None:
    ws.write_string(start_row, 0, heading, fmts.section_bar)
    for col in range(1, 6):
        ws.write_blank(start_row, col, None, fmts.section_bar)

    header_row = start_row + 1
    for col, text in enumerate(headers):
        align = "left" if col == 1 else "right"
        ws.write_string(header_row, col, text, fmts.styles.header(align=align))

    rank_rng = f"{days_ref}!${rank_col}${DAYS_FIRST_ROW}:${rank_col}${DAYS_LAST_ROW}"
    for offset in range(3):
        r = start_row + 2 + offset
        excel_row = r + 1
        match_expr = f"MATCH(A{excel_row},{rank_rng},0)"
        ws.write_number(r, 0, offset + 1, fmts.calc_int)
        col_specs = (
            (1, "B", fmts.calc_date),
            (2, primary_mae_col, fmts.calc_mwh),
            (3, secondary_mae_col, fmts.calc_mwh),
            (4, "O", fmts.calc_int),
            (5, "E", fmts.calc_int),
        )
        for col_idx, target_col, fmt in col_specs:
            target_rng = f"{days_ref}!${target_col}${DAYS_FIRST_ROW}:${target_col}${DAYS_LAST_ROW}"
            formula = (
                f'=IF(ISNUMBER({match_expr}),INDEX({target_rng},{match_expr}),"{MISSING_DISPLAY}")'
            )
            ws.write_formula(r, col_idx, formula, fmt, MISSING_DISPLAY)


def _setup_guard(s_ref: str, row_num: int, pending: str, body: str) -> str:
    return (
        f'IF(NOT(AND(ISNUMBER(B{row_num}),ISNUMBER({s_ref}!$B$6))),"{pending}",'
        f'IF(OR({s_ref}!$B$6<=0,{s_ref}!$B$6>=1),"{pending}",{body}))'
    )


def _usable_side_hours_expr(h_ref: str, row_num: int, val_col: str, copy: _Copy) -> str:
    a_rng = f"{h_ref}!$A${HOURS_FIRST_ROW}:$A${HOURS_LAST_ROW}"
    check_rng = f"{h_ref}!$I${HOURS_FIRST_ROW}:$I${HOURS_LAST_ROW}"
    v_rng = f"{h_ref}!${val_col}${HOURS_FIRST_ROW}:${val_col}${HOURS_LAST_ROW}"
    statuses = (copy.ready, copy.incomplete, copy.excluded, copy.invalid_val)
    return "+".join(
        f'COUNTIFS({a_rng},B{row_num},{check_rng},"{status}",{v_rng},">=0")' for status in statuses
    )


def _valid_nonexcluded_hours_expr(h_ref: str, row_num: int, val_col: str, copy: _Copy) -> str:
    a_rng = f"{h_ref}!$A${HOURS_FIRST_ROW}:$A${HOURS_LAST_ROW}"
    check_rng = f"{h_ref}!$I${HOURS_FIRST_ROW}:$I${HOURS_LAST_ROW}"
    v_rng = f"{h_ref}!${val_col}${HOURS_FIRST_ROW}:${val_col}${HOURS_LAST_ROW}"
    return (
        f'COUNTIFS({a_rng},B{row_num},{check_rng},"{copy.ready}")'
        f'+COUNTIFS({a_rng},B{row_num},{check_rng},"{copy.incomplete}",{v_rng},">=0")'
        f'+COUNTIFS({a_rng},B{row_num},{check_rng},"{copy.invalid_val}",{v_rng},">=0")'
    )


def _delivery_formula(
    *,
    s_ref: str,
    h_ref: str,
    row_num: int,
    ts_col: str,
    miss_col: str,
    val_col: str,
    copy: _Copy,
) -> str:
    a_rng = f"{h_ref}!$A${HOURS_FIRST_ROW}:$A${HOURS_LAST_ROW}"
    v_rng = f"{h_ref}!${val_col}${HOURS_FIRST_ROW}:${val_col}${HOURS_LAST_ROW}"
    usable = _usable_side_hours_expr(h_ref, row_num, val_col, copy)
    side_entered = f'COUNTIFS({a_rng},B{row_num},{v_rng},"<>")'
    ts = f"{ts_col}{row_num}"
    miss = f"{miss_col}{row_num}"
    # Floor to whole minute with 0.06 ms epsilon so float drift stays on exact minute
    # boundaries while sub-second timestamps like 12:29:59.700 never round up to 12:30.
    ts_min = f"INT({ts}*1440+0.000001)"
    cutoff_min = f"(B{row_num}-1)*1440+INT({s_ref}!$B$6*1440+0.000001)"
    body = (
        f'IF(OR(ISERROR({miss}),ISERROR({ts})),"{copy.invalid}",'
        f'IF(TRIM({miss})="{copy.yes}","{copy.missing}",'
        f'IF(TRIM({miss})<>"","{copy.invalid}",'
        f'IF({ts}="",IF({side_entered}>0,"{copy.invalid}","{copy.pending}"),'
        f'IF(NOT(ISNUMBER({ts})),"{copy.invalid}",'
        f'IF({ts}<1,"{copy.invalid}",'
        f'IF(OR(INT({ts_min}/1440)<B{row_num}-1,INT({ts_min}/1440)>B{row_num}),"{copy.invalid}",'
        f'IF(NOT(ISNUMBER(E{row_num})),"{copy.invalid}",'
        f'IF({usable}>=1,IF({ts_min}>={cutoff_min},"{copy.late}","{copy.on_time}"),'
        f'IF({side_entered}>0,"{copy.invalid}","{copy.pending}"))))))))))'
    )
    return f"={_setup_guard(s_ref, row_num, copy.pending, body)}"


def _write_days_sheet(wb: Any, copy: _Copy, fmts: _TrialFormats) -> None:
    ws = wb.add_worksheet(copy.days_sheet)
    s_ref = _sheet_ref(copy.summary_sheet)
    h_ref = _sheet_ref(copy.hours_sheet)
    a_rng = f"{h_ref}!$A${HOURS_FIRST_ROW}:$A${HOURS_LAST_ROW}"
    check_rng = f"{h_ref}!$I${HOURS_FIRST_ROW}:$I${HOURS_LAST_ROW}"
    score_rng = f"{h_ref}!$J${HOURS_FIRST_ROW}:$J${HOURS_LAST_ROW}"

    tracker = WidthTracker(len(copy.days_headers))
    numeric_cols = {0, 4, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27}
    for col, heading in enumerate(copy.days_headers):
        align = "right" if col in numeric_cols else "left"
        ws.write_string(0, col, heading, fmts.styles.header(align=align))
        tracker.note_header(col, heading)

    ws.set_row(0, header_height(copy.days_headers, (0,) * len(copy.days_headers)))

    for day_idx in range(TRIAL_DAYS):
        r = day_idx + 1
        n = r + 1
        ws.write_number(r, 0, day_idx + 1, fmts.calc_int)
        ws.write_formula(
            r,
            1,
            (
                f"=IF(ISNUMBER({s_ref}!$B$5),"
                f"IF(AND({s_ref}!$B$5>=1,ABS({s_ref}!$B$5-ROUND({s_ref}!$B$5,0))<0.0001),"
                f'ROUND({s_ref}!$B$5,0)+A{n}-1,"{MISSING_DISPLAY}"),"{MISSING_DISPLAY}")'
            ),
            fmts.calc_date,
            MISSING_DISPLAY,
        )
        ws.write_blank(r, 2, None, fmts.input_time)
        ws.write_blank(r, 3, None, fmts.input_time)
        ws.write_formula(
            r,
            4,
            (
                f'=IF(OR(ISERROR(C{n}),ISERROR(D{n})),"{copy.invalid}",'
                f'IF(AND(C{n}="",D{n}=""),"{MISSING_DISPLAY}",'
                f"IF(AND(ISNUMBER(C{n}),ISNUMBER(D{n})),"
                f"IF(AND(C{n}>=0,D{n}>=0,"
                f"ABS(C{n}*24-ROUND(C{n}*24,0))<0.001,ABS(D{n}*24-ROUND(D{n}*24,0))<0.001,"
                f"OR(C{n}<1,AND(ISNUMBER(B{n}),INT(ROUND(C{n}*24,0)/24)=B{n})),"
                f"OR(D{n}<1,AND(ISNUMBER(B{n}),INT(ROUND(D{n}*24,0)/24)=B{n})),"
                f"MOD(ROUND(D{n}*24,0),24)>=MOD(ROUND(C{n}*24,0),24)),"
                f'MOD(ROUND(D{n}*24,0),24)-MOD(ROUND(C{n}*24,0),24)+1,"{copy.invalid}"),"{copy.invalid}")))'
            ),
            fmts.calc_int,
            MISSING_DISPLAY,
        )
        ws.write_blank(r, 5, None, fmts.input_moment)
        ws.write_blank(r, 6, None, fmts.input_text)
        ws.write_blank(r, 7, None, fmts.input_moment)
        ws.write_blank(r, 8, None, fmts.input_text)
        ws.write_blank(r, 9, None, fmts.input_moment)
        ws.write_formula(
            r,
            10,
            _delivery_formula(
                s_ref=s_ref,
                h_ref=h_ref,
                row_num=n,
                ts_col="F",
                miss_col="G",
                val_col="C",
                copy=copy,
            ),
            fmts.calc_text,
            copy.pending,
        )
        ws.write_formula(
            r,
            11,
            _delivery_formula(
                s_ref=s_ref,
                h_ref=h_ref,
                row_num=n,
                ts_col="H",
                miss_col="I",
                val_col="D",
                copy=copy,
            ),
            fmts.calc_text,
            copy.pending,
        )
        blinding_body = (
            f'IF(OR(ISERROR(F{n}),ISERROR(J{n})),"{copy.unverified}",'
            f'IF(AND(K{n}="{copy.pending}",L{n}="{copy.pending}",F{n}="",J{n}=""),"{copy.pending}",'
            f'IF(OR(F{n}="",J{n}="",NOT(ISNUMBER(F{n})),NOT(ISNUMBER(J{n}))),"{copy.unverified}",'
            f'IF(OR(F{n}<1,J{n}<1),"{copy.unverified}",'
            f"IF(INT(F{n}*1440+0.000001)<INT(J{n}*1440+0.000001),"
            f'"{copy.blind}","{copy.not_blind}")))))'
        )
        ws.write_formula(
            r,
            12,
            f"={_setup_guard(s_ref, n, copy.pending, blinding_body)}",
            fmts.calc_text,
            copy.pending,
        )
        day_status_body = (
            f'IF(AND(COUNTA(C{n}:J{n})=0,COUNTIF({a_rng},B{n})=0),"{copy.pending}",'
            f'IF(OR(K{n}="{copy.invalid}",L{n}="{copy.invalid}",E{n}="{copy.invalid}"),"{copy.day_invalid}",'
            f'IF(OR(K{n}="{copy.missing}",L{n}="{copy.missing}"),"{copy.day_missing}",'
            f'IF(OR(K{n}="{copy.late}",L{n}="{copy.late}"),"{copy.day_late}",'
            f'IF(OR(K{n}="{copy.pending}",L{n}="{copy.pending}"),"{copy.pending}",'
            f'IF(NOT(ISNUMBER(E{n})),"{copy.day_invalid}",'
            f'IF(M{n}<>"{copy.blind}","{copy.day_blinding}",'
            f'IF(COUNTIFS({a_rng},B{n},{check_rng},"{copy.ready}")=0,"{copy.day_no_pairs}","{copy.scored}"))))))))'
        )
        ws.write_formula(
            r,
            13,
            f"={_setup_guard(s_ref, n, copy.pending, day_status_body)}",
            fmts.calc_text,
            copy.pending,
        )
        ws.write_formula(
            r,
            14,
            (
                f'=IF(OR(N{n}="{copy.scored}",N{n}="{copy.day_no_pairs}"),'
                f'COUNTIFS({a_rng},B{n},{score_rng},"{copy.scored}"),"{MISSING_DISPLAY}")'
            ),
            fmts.calc_int,
            MISSING_DISPLAY,
        )
        ws.write_formula(
            r,
            15,
            (
                f'=IF(AND(ISNUMBER(B{n}),N{n}<>"{copy.pending}"),'
                f'COUNTIFS({a_rng},B{n},{check_rng},"{copy.excluded}"),"{MISSING_DISPLAY}")'
            ),
            fmts.calc_int,
            MISSING_DISPLAY,
        )
        for col_idx, val_col in ((16, "C"), (17, "D"), (18, "E")):
            valid_expr = _valid_nonexcluded_hours_expr(h_ref, n, val_col, copy)
            ws.write_formula(
                r,
                col_idx,
                (
                    f'=IF(AND(OR(N{n}="{copy.scored}",N{n}="{copy.day_no_pairs}"),ISNUMBER(E{n})),'
                    f'MAX(0,E{n}-P{n}-({valid_expr})),"{MISSING_DISPLAY}")'
                ),
                fmts.calc_int,
                MISSING_DISPLAY,
            )
        ws.write_formula(
            r,
            19,
            (
                f"=IF(AND(ISNUMBER(O{n}),O{n}>0),"
                f'SUMIFS({h_ref}!$E${HOURS_FIRST_ROW}:$E${HOURS_LAST_ROW},{a_rng},B{n},{score_rng},"{copy.scored}"),"{MISSING_DISPLAY}")'
            ),
            fmts.calc_mwh,
            MISSING_DISPLAY,
        )
        ws.write_formula(
            r,
            20,
            (
                f"=IF(AND(ISNUMBER(O{n}),O{n}>0),"
                f'ROUND(SUMIFS({h_ref}!$K${HOURS_FIRST_ROW}:$K${HOURS_LAST_ROW},{a_rng},B{n},{score_rng},"{copy.scored}"),6),"{MISSING_DISPLAY}")'
            ),
            fmts.calc_mwh,
            MISSING_DISPLAY,
        )
        ws.write_formula(
            r,
            21,
            (
                f"=IF(AND(ISNUMBER(O{n}),O{n}>0),"
                f'ROUND(SUMIFS({h_ref}!$L${HOURS_FIRST_ROW}:$L${HOURS_LAST_ROW},{a_rng},B{n},{score_rng},"{copy.scored}"),6),"{MISSING_DISPLAY}")'
            ),
            fmts.calc_mwh,
            MISSING_DISPLAY,
        )
        ws.write_formula(
            r,
            22,
            f'=IF(AND(ISNUMBER(O{n}),O{n}>0),ROUND(U{n}/O{n},10),"{MISSING_DISPLAY}")',
            fmts.calc_mwh,
            MISSING_DISPLAY,
        )
        ws.write_formula(
            r,
            23,
            f'=IF(AND(ISNUMBER(O{n}),O{n}>0),ROUND(V{n}/O{n},10),"{MISSING_DISPLAY}")',
            fmts.calc_mwh,
            MISSING_DISPLAY,
        )
        ws.write_formula(
            r,
            24,
            f'=IF(AND(ISNUMBER(T{n}),T{n}>0),100*U{n}/T{n},"{MISSING_DISPLAY}")',
            fmts.calc_pct,
            MISSING_DISPLAY,
        )
        ws.write_formula(
            r,
            25,
            f'=IF(AND(ISNUMBER(T{n}),T{n}>0),100*V{n}/T{n},"{MISSING_DISPLAY}")',
            fmts.calc_pct,
            MISSING_DISPLAY,
        )
        ws.write_formula(
            r,
            26,
            (
                f"=IF(ISNUMBER(W{n}),"
                f"SUMPRODUCT((ISNUMBER($W${DAYS_FIRST_ROW}:$W${DAYS_LAST_ROW}))*($W${DAYS_FIRST_ROW}:$W${DAYS_LAST_ROW}>W{n}))"
                f'+SUMPRODUCT((ISNUMBER($W${DAYS_FIRST_ROW}:W{n}))*($W${DAYS_FIRST_ROW}:W{n}=W{n})),"{MISSING_DISPLAY}")'
            ),
            fmts.calc_int,
            MISSING_DISPLAY,
        )
        ws.write_formula(
            r,
            27,
            (
                f"=IF(ISNUMBER(X{n}),"
                f"SUMPRODUCT((ISNUMBER($X${DAYS_FIRST_ROW}:$X${DAYS_LAST_ROW}))*($X${DAYS_FIRST_ROW}:$X${DAYS_LAST_ROW}>X{n}))"
                f'+SUMPRODUCT((ISNUMBER($X${DAYS_FIRST_ROW}:X{n}))*($X${DAYS_FIRST_ROW}:X{n}=X{n})),"{MISSING_DISPLAY}")'
            ),
            fmts.calc_int,
            MISSING_DISPLAY,
        )

    for col in (2, 3):
        ws.data_validation(
            1,
            col,
            TRIAL_DAYS,
            col,
            {
                "validate": "time",
                "criteria": "between",
                "minimum": time(0, 0),
                "maximum": time(23, 0),
                "input_title": copy.hour_prompt_title,
                "input_message": copy.hour_prompt,
                "error_type": "warning",
            },
        )
    for col in (5, 7, 9):
        ws.data_validation(
            1,
            col,
            TRIAL_DAYS,
            col,
            {
                "validate": "date",
                "criteria": "between",
                "minimum": _MIN_DATE,
                "maximum": _MAX_DATE,
                "input_title": copy.moment_prompt_title,
                "input_message": copy.moment_prompt,
                "error_type": "warning",
            },
        )
    for col in (6, 8):
        ws.data_validation(
            1,
            col,
            TRIAL_DAYS,
            col,
            {
                "validate": "list",
                "source": [copy.yes],
                "input_title": copy.missing_prompt_title,
                "input_message": copy.missing_prompt,
                "error_type": "stop",
            },
        )

    # Ensure wide enough columns for dates, timestamps, and localized statuses.
    min_widths = {
        1: 15.0,
        5: 22.0,
        7: 22.0,
        9: 22.0,
        10: 15.0,
        11: 15.0,
        12: 15.0,
        13: 22.0,
    }
    for col, min_w in min_widths.items():
        tracker.note_width(col, min_w)

    widths = tracker.xlsxwriter_widths()
    for col, width in enumerate(widths):
        ws.set_column(col, col, width)
    ws.freeze_panes(1, 0)
    ws.autofilter(0, 0, TRIAL_DAYS, len(copy.days_headers) - 1)
    _configure_print(ws, repeat_row_1=True)


def _write_hours_sheet(wb: Any, copy: _Copy, fmts: _TrialFormats) -> None:
    ws = wb.add_worksheet(copy.hours_sheet)
    d_ref = _sheet_ref(copy.days_sheet)
    b_rng = f"{d_ref}!$B${DAYS_FIRST_ROW}:$B${DAYS_LAST_ROW}"
    c_rng = f"{d_ref}!$C${DAYS_FIRST_ROW}:$C${DAYS_LAST_ROW}"
    d_rng = f"{d_ref}!$D${DAYS_FIRST_ROW}:$D${DAYS_LAST_ROW}"
    e_rng = f"{d_ref}!$E${DAYS_FIRST_ROW}:$E${DAYS_LAST_ROW}"
    n_rng = f"{d_ref}!$N${DAYS_FIRST_ROW}:$N${DAYS_LAST_ROW}"
    slot_rng = f"$H${HOURS_FIRST_ROW}:$H${HOURS_LAST_ROW}"

    tracker = WidthTracker(len(copy.hours_headers))
    numeric_cols = {2, 3, 4, 7, 10, 11}
    for col, heading in enumerate(copy.hours_headers):
        align = "right" if col in numeric_cols else "left"
        ws.write_string(0, col, heading, fmts.styles.header(align=align))
        tracker.note_header(col, heading)
    ws.set_row(0, header_height(copy.hours_headers, (0,) * len(copy.hours_headers)))

    for offset in range(HOUR_CAPACITY):
        r = offset + 1
        n = r + 1
        day_match = f"MATCH(ROUND(A{n},0),{b_rng},0)"
        ws.write_blank(r, 0, None, fmts.input_date)
        ws.write_blank(r, 1, None, fmts.input_time)
        ws.write_blank(r, 2, None, fmts.input_mwh)
        ws.write_blank(r, 3, None, fmts.input_mwh)
        ws.write_blank(r, 4, None, fmts.input_mwh)
        ws.write_blank(r, 5, None, fmts.input_text)
        ws.write_blank(r, 6, None, fmts.input_text)
        ws.write_formula(
            r,
            7,
            (
                f"=IF(AND(ISNUMBER(A{n}),ISNUMBER(B{n})),"
                f"IF(AND(A{n}>=1,ABS(A{n}-ROUND(A{n},0))<0.0001,B{n}>=0,"
                f"ABS(B{n}*24-ROUND(B{n}*24,0))<0.001,"
                f"OR(B{n}<1,INT(ROUND(B{n}*24,0)/24)=ROUND(A{n},0))),"
                f'ROUND(A{n},0)*24+MOD(ROUND(B{n}*24,0),24),"{MISSING_DISPLAY}"),"{MISSING_DISPLAY}")'
            ),
            fmts.calc_int,
            MISSING_DISPLAY,
        )
        out_of_daylight = (
            f"OR(MOD(H{n},24)<MOD(ROUND(INDEX({c_rng},{day_match})*24,0),24),"
            f"MOD(H{n},24)>MOD(ROUND(INDEX({d_rng},{day_match})*24,0),24))"
        )
        status_excluded = (
            "OR(" + ",".join(f'TRIM(F{n})="{item}"' for item in copy.excluded_statuses) + ")"
        )
        status_allowed = (
            f'OR(TRIM(F{n})="",'
            + ",".join(f'TRIM(F{n})="{item}"' for item in copy.eligible_statuses)
            + ")"
        )
        bad_energy = (
            f'OR(AND(C{n}<>"",OR(NOT(ISNUMBER(C{n})),C{n}<0)),'
            f'AND(D{n}<>"",OR(NOT(ISNUMBER(D{n})),D{n}<0)),'
            f'AND(E{n}<>"",OR(NOT(ISNUMBER(E{n})),E{n}<0)))'
        )
        ws.write_formula(
            r,
            8,
            (
                f'=IF(COUNTA(A{n}:G{n})=0,"{MISSING_DISPLAY}",'
                f'IF(NOT(ISNUMBER(H{n})),"{copy.bad_date_hour}",'
                f'IF(NOT(ISNUMBER({day_match})),"{copy.outside_trial}",'
                f'IF(COUNTIF({slot_rng},H{n})>1,"{copy.duplicate}",'
                f'IF(NOT(ISNUMBER(INDEX({e_rng},{day_match}))),"{copy.outside_daylight}",'
                f'IF({out_of_daylight},"{copy.outside_daylight}",'
                f'IF(ISERROR(F{n}),"{copy.unsupported_status}",'
                f'IF({status_excluded},"{copy.excluded}",'
                f'IF(NOT({status_allowed}),"{copy.unsupported_status}",'
                f'IF(OR(ISERROR(C{n}),ISERROR(D{n}),ISERROR(E{n})),"{copy.invalid_val}",'
                f'IF({bad_energy},"{copy.invalid_val}",'
                f'IF(AND(ISNUMBER(C{n}),ISNUMBER(D{n}),ISNUMBER(E{n})),"{copy.ready}","{copy.incomplete}"))))))))))))'
            ),
            fmts.calc_text,
            MISSING_DISPLAY,
        )
        ws.write_formula(
            r,
            9,
            (
                f'=IF(I{n}="{MISSING_DISPLAY}","{MISSING_DISPLAY}",'
                f'IF(I{n}="{copy.ready}",'
                f'IF(INDEX({n_rng},{day_match})="{copy.scored}","{copy.scored}","{copy.day_dropped}"),I{n}))'
            ),
            fmts.calc_text,
            MISSING_DISPLAY,
        )
        ws.write_formula(
            r,
            10,
            (
                f'=IF(J{n}="{copy.scored}",'
                f'ABS(ROUND(C{n}*1000000,0)-ROUND(E{n}*1000000,0))/1000000,"{MISSING_DISPLAY}")'
            ),
            fmts.calc_mwh,
            MISSING_DISPLAY,
        )
        ws.write_formula(
            r,
            11,
            (
                f'=IF(J{n}="{copy.scored}",'
                f'ABS(ROUND(D{n}*1000000,0)-ROUND(E{n}*1000000,0))/1000000,"{MISSING_DISPLAY}")'
            ),
            fmts.calc_mwh,
            MISSING_DISPLAY,
        )

    ws.data_validation(
        1,
        0,
        HOUR_CAPACITY,
        0,
        {
            "validate": "date",
            "criteria": "between",
            "minimum": _MIN_DATE,
            "maximum": _MAX_DATE,
            "input_title": copy.date_prompt_title,
            "input_message": copy.date_prompt,
            "error_type": "warning",
        },
    )
    ws.data_validation(
        1,
        1,
        HOUR_CAPACITY,
        1,
        {
            "validate": "time",
            "criteria": "between",
            "minimum": time(0, 0),
            "maximum": time(23, 0),
            "input_title": copy.hour_prompt_title,
            "input_message": copy.hour_prompt,
            "error_type": "warning",
        },
    )
    for col in (2, 3, 4):
        ws.data_validation(
            1,
            col,
            HOUR_CAPACITY,
            col,
            {
                "validate": "decimal",
                "criteria": "between",
                "minimum": 0.0,
                "maximum": _MAX_ENERGY_MWH,
                "input_title": copy.energy_prompt_title,
                "input_message": copy.energy_prompt,
                "error_type": "warning",
            },
        )
    ws.data_validation(
        1,
        5,
        HOUR_CAPACITY,
        5,
        {
            "validate": "list",
            "source": list(copy.excluded_statuses + copy.eligible_statuses),
            "input_title": copy.status_prompt_title,
            "input_message": copy.status_prompt,
            "error_type": "stop",
        },
    )

    for col, min_w in ((0, 15.0), (5, 28.0), (6, 26.0), (7, 14.0), (8, 22.0), (9, 18.0)):
        tracker.note_width(col, min_w)
    widths = tracker.xlsxwriter_widths()
    for col, width in enumerate(widths):
        ws.set_column(col, col, width)
    ws.freeze_panes(1, 0)
    ws.autofilter(0, 0, HOUR_CAPACITY, len(copy.hours_headers) - 1)
    _configure_print(ws, repeat_row_1=True)


def blind_trial_workbook(language: Language) -> bytes:
    """Build the standalone local 30-day blind-trial scoring workbook for one language."""
    copy = _COPY[language]
    output = BytesIO()
    wb = xlsxwriter.Workbook(
        output,
        {
            "in_memory": True,
            "strings_to_formulas": False,
            "strings_to_urls": False,
            "strings_to_numbers": False,
        },
    )
    wb.set_properties({"author": "Pyracast", "title": copy.title, "created": _FIXED_CREATED})
    try:
        styles = StyleRegistry(wb)
        fmts = _TrialFormats(wb, styles)
        _write_summary_sheet(wb, copy, fmts)
        _write_days_sheet(wb, copy, fmts)
        _write_hours_sheet(wb, copy, fmts)
    finally:
        wb.close()
    return output.getvalue()
