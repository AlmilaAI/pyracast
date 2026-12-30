const DATABASE = "pyracast-saved";
const FORMAT = 1;
const READ_LIMIT_MS = 3000;
const DAY_MS = 86_400_000;
const MAX_TIME = 8.64e15;
const COPY_DAYS = 90;
// Matches METER_LAG_DAYS (2) + 3 in src/pyracast/forecast_method/levels.py.
const LATEST_PRODUCTION_WARNING_DAYS = 5;
const MAX_ROWS = 104;
const LANGUAGES = ["en", "tr"];

const PAGE_HEADERS = {
    "Content-Type": "text/html; charset=utf-8",
    "Cache-Control": "no-store",
    "Content-Security-Policy":
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
};

const DATE_TIME = {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
};

function scenarioTexts(baseTotal, total, language) {
    return {
        baseTotal,
        baseColumn: (unit) => `${baseTotal} (${unit})`,
        total,
        curve:
            language === "tr"
                ? `${baseTotal} ve ${total}`
                : `${baseTotal} and ${total}`,
        legend:
            language === "tr"
                ? `Soldaki çubuk: ${baseTotal}. Sağdaki çubuk: ${total}.`
                : `Left bar: ${baseTotal}. Right bar: ${total}.`,
        column: (unit) => `${total} (${unit})`,
    };
}

const TEXTS = {
    en: {
        title: "Pyracast cannot be reached",
        unreachable: "The server did not answer. Try again in a moment.",
        tryAgain: "Try again",
        invitation:
            "If you came here from an invitation link, open that link again from the email.",
        showingSaved: "Pyracast cannot be reached · Saved on this device",
        dayNavigation: "Saved day navigation",
        views: "Saved plant figures",
        fullDay: "Full-day chart",
        intervalValues: "Interval values",
        localTime: "Plant local time",
        daylight: "Daylight",
        noDaylight: "No daylight on this plant day.",
        allZero: "All plotted interval values are zero.",
        invalidReadings:
            "Invalid readings are available in the interval table.",
        marks: "Short lines mark zero. Gaps mark unavailable values.",
        savedPlants: "Figures saved on this device",
        plant: "Plant",
        workspace: "Workspace",
        savedPlantsLink: "Saved plants",
        expired:
            "The saved figures were removed from this device because no one signed in here for 90 days or the device clock was changed.",
        removed: "The saved figures were removed from this device.",
        remove: "Remove saved figures from this device",
        confirmHeading: "Remove saved figures from this device?",
        confirmText:
            "Every saved plant and day is removed from this browser. While keeping figures stays on, they are saved again after the next sign-in.",
        confirm: "Remove saved figures",
        keep: "Keep the saved figures",
        read: (time, age) => `Read from the server on ${time}, ${age}.`,
        notRead: "Not read from the server yet.",
        age: (hours) =>
            hours < 1
                ? "less than an hour ago"
                : hours < 24
                  ? `${hours} ${hours === 1 ? "hour" : "hours"} ago`
                  : `${Math.floor(hours / 24)} ${hours < 48 ? "day" : "days"} ago`,
        kinds: { forecast: "Forecast", production: "Production" },
        previous: "Previous saved day",
        next: "Next saved day",
        capacity: "Panel capacity",
        gridLimit: "Grid limit",
        noExport: "No export",
        untilLifted: "Until lifted",
        exportLimit: "Grid export limit",
        inverter: "Inverter capacity",
        meterPoint: "Meter point",
        net: "Energy delivered to the grid",
        generation: "Inverter output",
        history: "History used",
        from: "History from",
        measured: (n) => `${n} measured ${n === 1 ? "day" : "days"}`,
        assumed: "Assumes",
        stopped: "Apart from the recorded full outage",
        whole: (panels, count) =>
            `whole plant in service (${count == null ? "" : `${count} inverter ${count === 1 ? "station" : "stations"}, `}${panels} of panel capacity)`,
        working: (power) => `${power} of panel capacity in service`,
        stations: (active, count) =>
            `${active} of ${count} inverter ${count === 1 ? "station" : "stations"} in service`,
        since: (detail, date) => `${detail} since ${date}`,
        forecastData: (time) => `Forecast data: ${time}`,
        calculatedAfterwards: "Calculated afterwards",
        latestUsableProduction: (day) => `Latest usable production: ${day}`,
        latestUsableProductionStale:
            "The forecast is corrected with production up to that day. Until newer data arrives, it can become less accurate.",
        provisionalForecast: (days) =>
            `Provisional forecast, based on ${days} days of the plant's production.`,
        forecastEmailLater:
            "The forecast email starts with 14 days of production.",
        updatedAt: (when) => `Updated ${when}`,
        checkOnline: "Connect to the internet to check this day's forecast.",
        forecastOverdue: "Newer forecast data was not available.",
        reasons: {
            configuration_unavailable: "No forecast data for this day.",
            forecast_unavailable: "No forecast data for this day.",
            calculation_out_of_range: "This forecast could not be calculated.",
        },
        total: "Day total",
        partial: "partial estimate",
        impacts: {
            unknown_impact:
                "An outage of unknown effect is not included in the forecast.",
        },
        curve: (plant, day, scenario) =>
            `Energy per interval of ${plant} on ${day}${scenario ? `, ${scenario.curve}` : ""}. See the interval values for details.`,
        // Kept in sync with web/messages/en/forecast.json (tested by saved-forecast-texts.spec.ts).
        scenarios: {
            outage_over: scenarioTexts("Forecast", "If the outage ends", "en"),
            outage_goes_on: scenarioTexts(
                "Forecast",
                "If the outage goes on",
                "en",
            ),
            no_outage: scenarioTexts("Forecast", "Without an outage", "en"),
            other: scenarioTexts("Forecast", "Without an outage", "en"),
        },
        intervals: "Energy per interval",
        interval: "Time interval",
        energy: (unit) => `Energy (${unit})`,
        noRows: "No interval data is saved for this day.",
        complete: { true: "Complete day", false: "Incomplete day" },
        quality: "Quality",
        productionSource: "Source",
        mark: "Mark",
        provisional: "Provisional",
        qualities: {
            valid: "Valid",
            outage: "Outage",
            curtailed: "Curtailed",
            invalid: "Invalid",
            mixed: "Mixed",
        },
        sources: {
            settlement_injection: "UEVM",
            settlement: "UEVM",
            realtime_generation: "Real-time",
            provisional: "Real-time",
            manual: "Entered",
            operator: "Entered",
            meter: "Entered",
            multiple_manual: "Entered",
        },
        incompleteHour: "Incomplete",
        quarterValues: "15-minute values",
        noDays: "No figures of this kind are saved for this plant yet.",
        dayNotSaved: "This day is not saved on this device.",
        savedDays: "Saved days",
    },
    tr: {
        title: "Pyracast'e ulaşılamıyor",
        unreachable: "Sunucu yanıt vermedi. Biraz sonra tekrar deneyin.",
        tryAgain: "Tekrar dene",
        invitation:
            "Buraya bir davet bağlantısıyla geldiyseniz bağlantıyı e-postadan yeniden açın.",
        showingSaved: "Pyracast'e ulaşılamıyor · Bu cihazda kayıtlı",
        dayNavigation: "Kayıtlı günler arasında gezinme",
        views: "Kayıtlı santral verileri",
        fullDay: "Tam gün grafiği",
        intervalValues: "Aralık değerleri",
        localTime: "Santral saati",
        daylight: "Gün ışığı",
        noDaylight: "Bu santral gününde gün ışığı yok.",
        allZero: "Grafikteki tüm aralık değerleri sıfır.",
        invalidReadings: "Geçersiz ölçümler aralık tablosunda gösterilir.",
        marks: "Kısa çizgi sıfırı, boşluk kullanılabilir değer olmadığını gösterir.",
        savedPlants: "Bu cihazda kayıtlı rakamlar",
        plant: "Santral",
        workspace: "Çalışma alanı",
        savedPlantsLink: "Kayıtlı santraller",
        expired:
            "Bu cihazda 90 gündür oturum açılmadığı ya da cihaz saati değiştirildiği için kayıtlı rakamlar silindi.",
        removed: "Kayıtlı rakamlar bu cihazdan silindi.",
        remove: "Kayıtlı rakamları bu cihazdan sil",
        confirmHeading: "Kayıtlı rakamlar bu cihazdan silinsin mi?",
        confirmText:
            "Kayıtlı tüm santraller ve günler bu tarayıcıdan silinir. Rakamları saklama açık kaldıkça bir sonraki oturum açışta yeniden kaydedilir.",
        confirm: "Kayıtlı rakamları sil",
        keep: "Kayıtlı rakamları koru",
        read: (time, age) => `Sunucudan okunma: ${time}, ${age}.`,
        notRead: "Henüz sunucudan okunmadı.",
        age: (hours) =>
            hours < 1
                ? "bir saatten kısa süre önce"
                : hours < 24
                  ? `${hours} saat önce`
                  : `${Math.floor(hours / 24)} gün önce`,
        kinds: { forecast: "Tahmin", production: "Üretim" },
        previous: "Önceki kayıtlı gün",
        next: "Sonraki kayıtlı gün",
        capacity: "Panel gücü",
        gridLimit: "Şebeke sınırı",
        noExport: "Veriş yok",
        untilLifted: "Kaldırılana kadar",
        exportLimit: "Şebekeye veriş sınırı",
        inverter: "İnverter gücü",
        meterPoint: "Ölçüm noktası",
        net: "Şebekeye verilen enerji",
        generation: "İnverter çıkışındaki üretim",
        history: "Kullanılan geçmiş",
        from: "Geçmiş başlangıcı",
        measured: (n) => `${n} ölçümlü gün`,
        assumed: "Varsayım",
        stopped: "Kayıtlı tam kesinti dışında",
        whole: (panels, count) =>
            `santralin tamamı devrede (${count == null ? "" : `${count} inverter istasyonu, `}${panels} panel gücü)`,
        working: (power) => `${power} panel gücü devrede`,
        stations: (active, count) =>
            `${count} inverter istasyonundan ${active} tanesi devrede`,
        since: (detail, date) => `${date} tarihinden beri ${detail}`,
        forecastData: (time) => `Tahmin verisi: ${time}`,
        calculatedAfterwards: "Sonradan hesaplandı",
        latestUsableProduction: (day) => `Son kullanılabilir üretim: ${day}`,
        latestUsableProductionStale:
            "Tahmin o tarihe kadarki üretimle düzeltiliyor. Yeni üretim verisi gelene kadar doğruluğu azalabilir.",
        provisionalForecast: (days) =>
            `Geçici tahmin: santralin ${days} günlük üretimiyle hesaplandı.`,
        forecastEmailLater: "Tahmin e-postası 14 günlük üretimle başlar.",
        updatedAt: (when) => `Güncellendi ${when}`,
        checkOnline:
            "Bu günün tahminini kontrol etmek için internete bağlanın.",
        forecastOverdue: "Daha yeni tahmin verisi alınamadı.",
        reasons: {
            configuration_unavailable: "Bu gün için tahmin verisi yok.",
            forecast_unavailable: "Bu gün için tahmin verisi yok.",
            calculation_out_of_range: "Bu tahmin hesaplanamadı.",
        },
        total: "Gün toplamı",
        partial: "kısmi tahmin",
        impacts: {
            unknown_impact: "Etkisi bilinmeyen kesinti tahmine dahil değil.",
        },
        curve: (plant, day, scenario) =>
            `${plant} santralinin ${day} günü aralık başına enerjisi${scenario ? `, ${scenario.curve}` : ""}. Ayrıntılar aralık değerlerinde yer alır.`,
        // Kept in sync with web/messages/tr/forecast.json (tested by saved-forecast-texts.spec.ts).
        scenarios: {
            outage_over: scenarioTexts("Tahmin", "Kesinti biterse", "tr"),
            outage_goes_on: scenarioTexts("Tahmin", "Kesinti sürerse", "tr"),
            no_outage: scenarioTexts("Tahmin", "Kesintisiz", "tr"),
            other: scenarioTexts("Tahmin", "Kesintisiz", "tr"),
        },
        intervals: "Aralık başına enerji",
        interval: "Zaman aralığı",
        energy: (unit) => `Enerji (${unit})`,
        noRows: "Bu gün için kayıtlı aralık verisi yok.",
        complete: { true: "Tam gün", false: "Eksik gün" },
        quality: "Nitelik",
        productionSource: "Kaynak",
        mark: "İşaret",
        provisional: "Geçici",
        qualities: {
            valid: "Geçerli",
            outage: "Kesinti",
            curtailed: "Kısıtlanmış",
            invalid: "Geçersiz",
            mixed: "Karışık",
        },
        sources: {
            settlement_injection: "UEVM",
            settlement: "UEVM",
            realtime_generation: "Gerçek zamanlı",
            provisional: "Gerçek zamanlı",
            manual: "Girilen",
            operator: "Girilen",
            meter: "Girilen",
            multiple_manual: "Girilen",
        },
        incompleteHour: "Eksik",
        quarterValues: "15 dakikalık değerler",
        noDays: "Bu santral için bu türde kayıtlı rakam henüz yok.",
        dayNotSaved: "Bu gün bu cihazda kayıtlı değil.",
        savedDays: "Kayıtlı günler",
    },
};

const STYLE = `:root {
    color-scheme: light;
    --ink: #172f2a;
    --muted: #5c6d65;
    --success: #176b56;
    --line: #dfe6df;
    --surface: #fafbf8;
    --white: #fff;
    --status: #edf5ee;
    --blue: #3874a1;
    --daylight: #edf5ee;
    --axis: #788d80;
}
@media (prefers-color-scheme: dark) {
    :root {
        color-scheme: dark;
        --ink: #eef4ef;
        --muted: #b1c2b7;
        --success: #8bd4b9;
        --line: #475d51;
        --surface: #14221d;
        --white: #1b2d26;
        --status: #273c31;
        --blue: #9ac8eb;
        --daylight: #294032;
        --axis: #a4b7ad;
    }
}
body { margin: 0; font-family: "Segoe UI", system-ui, sans-serif; background: var(--surface); color: var(--ink); line-height: 1.5; }
main { max-width: 48rem; margin: 2.5rem auto; padding: 0 1rem; overflow-wrap: anywhere; }
section + section { margin-top: 2rem; padding-top: 2rem; border-top: 1px solid var(--line); }
a { color: var(--success); display: inline-block; min-height: 1.5rem; text-underline-offset: 0.2em; }
a:focus-visible, summary:focus-visible, .table:focus-visible { outline: 2px solid var(--success); outline-offset: 3px; }
li + li { margin-top: 0.25rem; }
.days { padding-left: 1.25rem; }
.saved-list { margin: 0; padding: 0; list-style: none; }
.saved-list li + li { margin-top: 0.5rem; }
.saved-list li { padding: 0.625rem 0.875rem; border: 1px solid var(--line); border-radius: 0.75rem; background: var(--white); }
.saved-list p { margin: 0; }
.saved-list a { display: flex; align-items: center; min-height: 2.5rem; font-weight: 600; }
.plant { max-width: 60rem; margin-block: clamp(1rem, 4vw, 3rem); }
.plant p, .plant h1, .plant h2, .plant h3 { margin: 0; }
.plant h1 { font-size: clamp(1.85rem, 5vw, 2.65rem); line-height: 1.12; letter-spacing: -0.025em; }
.plant h2 { font-size: clamp(1.15rem, 2.8vw, 1.4rem); line-height: 1.3; }
.plant h3 { margin-block: 0.75rem 0.25rem; }
.workspace, .day-meta, .meta, .saved-at, .chart-note { color: var(--muted); font-size: 0.875rem; }
.plant-header { margin-block-end: 1rem; }
.back, .retry, .day-navigation a, .view-links a, .view-links span, summary { display: inline-flex; align-items: center; min-height: 2.5rem; }
.back { margin-block-end: 0.5rem; }
.saved-state { display: grid; grid-template-columns: minmax(0, 1fr) auto; grid-template-areas: "status retry" "saved retry"; align-items: center; column-gap: 0.75rem; padding: 0.5rem 0.875rem; background: var(--status); border: 1px solid var(--line); border-radius: 0.75rem; }
.saved-label { grid-area: status; font-size: 0.875rem; }
.saved-at { grid-area: saved; }
.retry { grid-area: retry; font-size: 0.875rem; font-weight: 600; }
.view-links { display: flex; gap: 1.25rem; margin-block: 0.75rem 1px; border-bottom: 1px solid var(--line); }
.view-links a, .view-links span { padding-inline: 0.25rem; font-weight: 600; }
.view-links span { border-bottom: 2px solid var(--success); }
.figures { margin-block-start: 1rem; padding: clamp(0.875rem, 2.5vw, 1.5rem); border: 1px solid var(--line); border-radius: 1rem; background: var(--white); }
.day-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 0.375rem 1rem; flex-wrap: wrap; }
.day-navigation { display: flex; flex-wrap: wrap; gap: 0.25rem 0.75rem; }
.day-navigation a { font-size: 0.875rem; }
.day-content { display: grid; grid-template-columns: minmax(0, 1fr); gap: 0.75rem; margin-block-start: 1rem; }
.mark { font-weight: 600; }
.totals { display: flex; justify-content: flex-start; flex-wrap: wrap; gap: 0.5rem 1.25rem; }
.total { flex: 0 1 clamp(7rem, 32%, 9.75rem); min-width: min(100%, 7rem); }
.total > span, .total small { display: block; color: var(--muted); font-size: 0.875rem; }
.total strong { display: block; font-size: clamp(1.55rem, 4vw, 2.15rem); line-height: 1.2; font-variant-numeric: tabular-nums; }
.total strong span { font-size: 0.95rem; font-weight: 600; }
.meta { display: flex; gap: 0.25rem 1rem; flex-wrap: wrap; }
.chart-title { font-size: 0.9rem; }
.chart-legend { display: flex; flex-wrap: wrap; gap: 0.375rem 1rem; margin-block: 0.25rem; color: var(--muted); font-size: 0.8125rem; }
.chart-legend span { display: inline-flex; align-items: center; gap: 0.375rem; }
.chart-legend i { display: inline-block; width: 0.625rem; height: 0.625rem; border-radius: 2px; }
.chart-legend .normal { background: var(--success); }
.chart-legend .affected { background: var(--blue); }
.chart { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 0.25rem 0.5rem; margin-block-start: 0.375rem; }
.chart-y { display: flex; flex-direction: column; justify-content: space-between; text-align: end; }
.chart-y, .chart-time { color: var(--muted); font-size: 0.75rem; line-height: 1; font-variant-numeric: tabular-nums; }
.chart svg { display: block; width: 100%; height: clamp(9rem, 23vw, 13rem); outline: 1px solid var(--line); }
.chart-time { grid-column: 2; position: relative; height: 1rem; }
.chart-time span { position: absolute; transform: translateX(-50%); white-space: nowrap; }
.chart-time span:first-child { transform: none; }
.chart-time span:last-child { transform: translateX(-100%); }
.grid, .baseline { stroke: var(--axis); vector-effect: non-scaling-stroke; }
.grid { stroke-dasharray: 2 3; opacity: 0.5; }
.daylight { fill: var(--daylight); }
.energy { fill: var(--success); }
.affected { fill: var(--blue); }
.zero { stroke-width: 2px; vector-effect: non-scaling-stroke; }
.zero-energy { stroke: var(--success); }
.zero-affected { stroke: var(--blue); }
.chart-note { margin-block: 0.25rem; }
.chart-note p + p { margin-block-start: 0.125rem; }
.full-day[open] + .focused-chart { display: none; }
summary { display: list-item; min-height: auto; padding-block: 0.625rem; color: var(--success); cursor: pointer; font-weight: 600; }
.interval-values { border-top: 1px solid var(--line); }
.hour-groups { display: grid; grid-template-columns: minmax(0, 1fr); gap: 0.375rem; margin-block-start: 0.25rem; }
.hour-group { min-width: 0; border: 1px solid var(--line); border-radius: 0.5rem; background: var(--white); padding: 0 0.625rem; }
.hour-group > summary { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.375rem 0.5rem; padding-block: 0.5rem; color: var(--ink); font-variant-numeric: tabular-nums; }
.hour-group > summary::before { content: "▸"; color: var(--success); }
.hour-group[open] > summary::before { content: "▾"; }
.hour-group > summary .hour-label { color: var(--success); }
.hour-group > summary .hour-total { margin-inline-start: auto; }
.hour-group > summary .hour-totals { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 0.15rem 0.75rem; margin-inline-start: auto; font-size: 0.875rem; font-weight: 500; }
.hour-group > summary .hour-series { display: inline-flex; align-items: center; gap: 0.3rem; white-space: nowrap; }
.hour-group > summary .hour-series i { display: inline-block; width: 0.5625rem; height: 0.5625rem; border-radius: 2px; flex: none; }
.hour-group > summary .hour-series .normal { background: var(--success); }
.hour-group > summary .hour-series .affected { background: var(--blue); }
.hour-group > summary .hour-series-name { color: var(--muted); font-weight: 400; }
.hour-group > summary .hour-flag { font-size: 0.75rem; font-weight: 500; color: var(--muted); }
.hour-groups-head { display: grid; grid-template-columns: 53fr 47fr; column-gap: 0.5rem; align-items: end; padding: 0.375rem calc(0.625rem + 0.5rem + 1px); border-bottom: 1px solid var(--line); font-size: 0.8125rem; font-weight: 600; color: var(--muted); }
.hour-groups-head.has-outage { grid-template-columns: 36fr 32fr 32fr; }
.hour-groups-head .number { text-align: right; }
.hour-quarters { table-layout: fixed; }
.hour-quarters col.col-time { width: 53%; }
.hour-quarters col.col-val { width: 47%; }
.hour-quarters.has-outage col.col-time { width: 36%; }
.hour-quarters.has-outage col.col-val { width: 32%; }
.hour-group .table { max-width: 100%; margin-block: 0 0.5rem; }
.table { overflow-x: auto; margin-block-start: 0.25rem; }
table { border-collapse: collapse; width: 100%; overflow-wrap: break-word; }
caption { text-align: left; font-weight: 600; margin-bottom: 0.5rem; }
th, td { padding: 0.375rem 0.5rem; border-bottom: 1px solid var(--line); text-align: left; }
th:first-child, td:first-child { white-space: nowrap; }
td.number { text-align: right; font-variant-numeric: tabular-nums; }
.plant footer { text-align: end; margin-block-start: 1rem; font-size: 0.875rem; }
@media (max-width: 28rem) {
    .saved-state { grid-template-areas: "status retry" "saved saved"; }
    .day-navigation:not(:empty) { width: 100%; justify-content: space-between; }
    .chart-time span:nth-child(even):not(:last-child) { display: none; }
    .hour-group { padding: 0 0.375rem; }
    .hour-group > summary .hour-totals { width: 100%; justify-content: flex-start; margin-inline-start: 0; padding-inline-start: 0.95rem; font-size: 0.8125rem; }
    .hour-groups-head { padding: 0.3rem calc(0.375rem + 0.1875rem + 1px); font-size: 0.75rem; }
    .hour-group table { font-size: 0.78125rem; }
    .hour-group th, .hour-group td { padding: 0.3rem 0.1875rem; }
}`;

const NOTICE = noticePage({ languages: LANGUAGES });
// Only a window can tell whether it opened in standalone display mode.
const DISPLAY_SCRIPT = `(async () => {
    const installed = navigator.standalone === true ||
        matchMedia("(display-mode: standalone)").matches;
    const response = await fetch(location.href, {
        credentials: "omit",
        headers: { "X-Pyracast-Saved-Display": installed ? "installed" : "tab" },
    });
    if (response.status !== 503) return;
    const view = new DOMParser().parseFromString(await response.text(), "text/html");
    document.documentElement.lang = view.documentElement.lang;
    document.head.replaceChildren(...view.head.childNodes);
    document.body.replaceChildren(...view.body.childNodes);
})().catch(() => {});`;
const DISPLAY_CHECK = NOTICE.replace(
    "</body>",
    `<script>${DISPLAY_SCRIPT}</script></body>`,
);
const DISPLAY_HEADERS = {
    ...PAGE_HEADERS,
    "Content-Security-Policy":
        PAGE_HEADERS["Content-Security-Policy"] +
        "; connect-src 'self'; script-src 'sha256-Wf9BKJKo1y6nFHSO2RU/VxU5e+LuDWQBYkQRIgPeuR4='",
};

function escape(value) {
    return String(value)
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;");
}

function noticePage({ languages, title, body, showingPlants = false }) {
    const sections = languages.map((language) => {
        const text = TEXTS[language];
        return `<section lang="${language}">
<h1>${escape(showingPlants ? text.savedPlantsLink : text.title)}</h1>
<p>${escape(showingPlants ? text.showingSaved : text.unreachable)}</p>
<p><a href="">${escape(text.tryAgain)}</a></p>
${showingPlants ? "" : `<p>${escape(text.invitation)}</p>`}
${body ? body(text, language) : ""}</section>`;
    });
    return `<!doctype html>
<html lang="${languages[0]}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>${escape(title ?? languages.map((language) => TEXTS[language].title).join(" | "))}</title>
<style>
${STYLE}
</style>
</head>
<body>
<main>
${sections.join("\n")}
</main>
</body>
</html>
`;
}

self.addEventListener("install", () => {
    self.skipWaiting();
});

self.addEventListener("activate", (event) => {
    if (self.registration.navigationPreload)
        event.waitUntil(self.registration.navigationPreload.enable());
});

self.addEventListener("fetch", (event) => {
    const { request } = event;
    if (
        request.method !== "GET" ||
        !request.url.startsWith(self.registration.scope)
    )
        return;
    const pathname = new URL(request.url).pathname;
    if (pathname === "/app/proof" || pathname.startsWith("/app/proof/")) return;
    if (request.mode === "navigate") {
        event.respondWith(answer(event));
        return;
    }
    const display = request.headers.get("X-Pyracast-Saved-Display");
    if (display === "installed" || display === "tab")
        event.respondWith(offline(request.url, display));
});

async function answer(event) {
    try {
        return (await event.preloadResponse) ?? (await fetch(event.request));
    } catch {
        return offline(event.request.url);
    }
}

async function offline(url, display) {
    const html = await saved(url, display).catch(() => NOTICE);
    return new Response(html, {
        status: 503,
        headers: html === DISPLAY_CHECK ? DISPLAY_HEADERS : PAGE_HEADERS,
    });
}

async function saved(url, display) {
    const address = addressOf(new URL(url));
    const build = (copy, outcome) =>
        buildPage(copy, address, {
            now: copy.readAt,
            zone: Intl.DateTimeFormat().resolvedOptions().timeZone,
            outcome,
        });
    const read = await limited((limit) =>
        connected(limit, (database) => readCopy(database, limit, address)),
    );
    if (!read.copy?.holder) return NOTICE;
    const { holder, marks } = read.copy;
    const tabAllowed = marks.some(
        (mark) =>
            Array.isArray(mark) && mark[0] === "on" && mark[1] === holder.user,
    );
    if (!tabAllowed && display !== "installed") {
        if (display === undefined) return DISPLAY_CHECK;
        if (holder.installed !== true)
            await limited((limit) =>
                connected(limit, (database) =>
                    readCopy(database, limit, address, {
                        holder,
                        legacyTab: true,
                    }),
                ),
            );
        return NOTICE;
    }
    const removal = removalOf(read.copy, address);
    if (!removal) return build(read.copy);
    const written = await limited((limit) =>
        connected(limit, (database) =>
            readCopy(database, limit, address, removal),
        ),
    );
    if (!written.copy) return NOTICE;
    return build(
        written.copy,
        written.outcome === "removed" ? removal.sentence : undefined,
    );
}

function removalOf(copy, address) {
    const holder = copy.holder;
    if (!holder || copy.held === 0) return undefined;
    if (expired(holder, copy.readAt))
        return { holder, deactivates: false, sentence: "expired" };
    if (address.removal && address.token === holder.removal)
        return { holder, deactivates: true, sentence: "removed" };
    return undefined;
}

function addressOf(url) {
    const date = url.searchParams.get("date");
    const forecast = url.searchParams.get("forecast");
    const plant = url.pathname.match(
        /^\/app\/w\/([1-9]\d*)\/plants\/([1-9]\d*)(?=\/|$)(?:\/([^/]*))?/,
    );
    const tenant = Number(plant?.[1]);
    const site = Number(plant?.[2]);
    if (isId(tenant) && isId(site))
        return {
            tenant,
            site,
            kind: plant[3] === "production" ? "production" : "forecast",
            forecast:
                forecast === "best" ||
                (forecast !== null &&
                    /^[1-9]\d*$/.test(forecast) &&
                    isId(Number(forecast))),
            date: isDate(date) ? date : undefined,
        };
    return {
        entry: url.pathname === "/app/" && url.search === "",
        removal:
            url.pathname === "/app/" &&
            url.searchParams.get("saved") === "remove",
        token: url.searchParams.get("token") ?? undefined,
    };
}

function limited(work) {
    const deadline = performance.now() + READ_LIMIT_MS;
    const limit = { timedOut: false, transaction: undefined };
    limit.over = () => limit.timedOut || performance.now() >= deadline;
    const finished = work(limit).then(
        (copy) =>
            limit.over()
                ? { outcome: "timeout" }
                : { outcome: copy.outcome ?? "read", copy },
        () => ({ outcome: "failed" }),
    );
    let timer;
    const late = new Promise((resolve) => {
        timer = setTimeout(() => {
            limit.timedOut = true;
            resolve({ outcome: "timeout" });
            if (limit.transaction) abandoned(limit.transaction);
        }, READ_LIMIT_MS);
    });
    return Promise.race([finished, late]).finally(() => clearTimeout(timer));
}

// abort() throws once the transaction has begun to commit; that write then stands.
function abandoned(transaction) {
    try {
        transaction.abort();
        return true;
    } catch {
        return false;
    }
}

function opened() {
    return new Promise((resolve, reject) => {
        const request = indexedDB.open(DATABASE);
        request.onupgradeneeded = () => request.transaction.abort();
        request.onerror = () => reject(request.error);
        request.onsuccess = () => {
            const database = request.result;
            database.onversionchange = () => database.close();
            if (database.version === FORMAT) resolve(database);
            else {
                database.close();
                reject(new Error("Another format of the copy."));
            }
        };
    });
}

async function connected(limit, work) {
    const database = await opened();
    try {
        if (limit.over()) throw new Error("The copy opened after its limit.");
        return await work(database);
    } finally {
        database.close();
    }
}

function completed(transaction, result) {
    return new Promise((resolve, reject) => {
        transaction.oncomplete = () => resolve(result());
        transaction.onerror = () => reject(transaction.error);
        transaction.onabort = () => reject(transaction.error);
    });
}

function readCopy(database, limit, address, removal) {
    const transaction = database.transaction(
        ["holder", "plants", "days"],
        removal ? "readwrite" : "readonly",
    );
    limit.transaction = transaction;
    const copy = {
        holder: undefined,
        marks: [],
        held: 0,
        plants: [],
        plant: undefined,
        days: [],
        outcome: undefined,
        readAt: undefined,
    };
    const holders = transaction.objectStore("holder");
    const holder = holders.get("holder");
    holder.onsuccess = () => {
        copy.holder = holderOf(holder.result);
    };
    const marks = holders.getAllKeys();
    marks.onsuccess = () => {
        copy.marks = marks.result;
    };
    const plants = transaction.objectStore("plants");
    const keys = plants.getAllKeys();
    const values = plants.getAll();
    values.onsuccess = () => {
        copy.held = values.result.length;
        if (removal) {
            if (limit.over()) {
                abandoned(transaction);
                return;
            }
            copy.readAt = Date.now();
            copy.outcome = removed(transaction, copy, removal);
            if (copy.outcome === "removed") return;
        }
        copy.plants = values.result
            .map((value, index) => plantOf(value, keys.result[index]))
            .filter(Boolean);
        copy.plant =
            address.tenant === undefined
                ? undefined
                : copy.plants.find(
                      (held) =>
                          held.tenant === address.tenant &&
                          held.site === address.site,
                  );
        if (copy.plant && copy.plant.refreshedAt !== null)
            readDays(transaction, copy, address.kind);
    };
    return completed(transaction, () => {
        if (!removal) copy.readAt = Date.now();
        return copy;
    });
}

function readDays(transaction, copy, kind) {
    const { tenant, site, plant } = copy.plant;
    const prefix = [tenant, site, plant, kind];
    const range = IDBKeyRange.bound(prefix, [...prefix, []]);
    const days = transaction.objectStore("days");
    const keys = days.getAllKeys(range);
    const values = days.getAll(range);
    values.onsuccess = () => {
        copy.days = values.result
            .map((value, index) =>
                dayOf(value, keys.result[index], copy.plant, kind),
            )
            .filter(Boolean);
    };
}

const HOLDER_IDENTITY = ["user", "session", "active", "confirmedAt", "removal"];

function removed(transaction, copy, removal) {
    if (
        !copy.holder ||
        HOLDER_IDENTITY.some(
            (field) => copy.holder[field] !== removal.holder[field],
        )
    )
        return "changed";
    if (removal.legacyTab) {
        if (
            copy.holder.installed === true ||
            copy.marks.some(
                (mark) =>
                    Array.isArray(mark) &&
                    mark[0] === "on" &&
                    mark[1] === copy.holder.user,
            )
        )
            return "changed";
        transaction.objectStore("holder").delete("holder");
    } else if (copy.held === 0) return "nothing";
    if (removal.sentence === "expired" && !expired(copy.holder, copy.readAt))
        return "changed";
    transaction.objectStore("plants").clear();
    transaction.objectStore("days").clear();
    if (removal.deactivates)
        transaction
            .objectStore("holder")
            .put({ ...copy.holder, active: false }, "holder");
    return "removed";
}

// The application's rule (store.ts `refuses`): nothing is shown for a person who turned keeping off here or for a session that is ending or ended.
function refused(holder, marks) {
    return marks.some(
        (mark) =>
            Array.isArray(mark) &&
            ((mark[0] === "off" && mark[1] === holder.user) ||
                (mark[0] === "ended" && mark[2] === holder.session)),
    );
}

function expired(holder, now) {
    return (
        now - holder.confirmedAt > COPY_DAYS * DAY_MS ||
        holder.confirmedAt - now > DAY_MS
    );
}

const isId = (value) => Number.isSafeInteger(value) && value > 0;
const isText = (value) => typeof value === "string";
const isFlag = (value) => typeof value === "boolean";
const isTime = (value) =>
    Number.isSafeInteger(value) && Math.abs(value) <= MAX_TIME;
const isFigure = (value) =>
    value === null || (typeof value === "number" && Number.isFinite(value));
const isEnergy = (value) => isFigure(value) && (value === null || value >= 0);
const orNull = (check) => (value) => value === null || check(value);
const isRecord = (value) =>
    typeof value === "object" && value !== null && !Array.isArray(value);
const isList = (value) =>
    Array.isArray(value) &&
    value.findIndex((_, index) => !Object.hasOwn(value, index)) === -1;
const sameKey = (key, expected) =>
    Array.isArray(key) &&
    key.length === expected.length &&
    key.every((part, index) => part === expected[index]);

function isDate(value) {
    if (!isText(value) || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
    const day = new Date(`${value}T00:00:00Z`);
    return !Number.isNaN(day.getTime()) && day.toISOString().startsWith(value);
}

const INSTANT =
    /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,9})?(?:Z|[+-](\d{2}):(\d{2}))$/;

function isInstant(value) {
    const parts = isText(value) && INSTANT.exec(value);
    if (!parts) return false;
    const [, date, hour, minute, second, offsetHour = 0, offsetMinute = 0] =
        parts;
    return (
        isDate(date) &&
        Number(hour) < 24 &&
        Number(minute) < 60 &&
        Number(second) < 60 &&
        Number(offsetHour) < 24 &&
        Number(offsetMinute) < 60 &&
        !Number.isNaN(Date.parse(value))
    );
}

const isBoundary = (value) => isInstant(value) && !value.includes(".");

function localDate(timeZone) {
    const format = new Intl.DateTimeFormat("en-US", {
        timeZone,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
    });
    return (instant) => {
        const parts = format.formatToParts(instant);
        const part = (type) => parts.find((item) => item.type === type).value;
        return `${part("year").padStart(4, "0")}-${part("month")}-${part("day")}`;
    };
}

function onDay(day) {
    const dateOf = localDate(day.timezone);
    return day.rows.every(
        (row) =>
            dateOf(Date.parse(row.start)) === day.date &&
            dateOf(Date.parse(row.end) - 1) === day.date,
    );
}

function ordered(rows) {
    let previous = -Infinity;
    return rows.every((row) => {
        const start = Date.parse(row.start);
        const end = Date.parse(row.end);
        const follows = previous <= start && start < end;
        previous = end;
        return follows;
    });
}

function isZone(value) {
    if (!isText(value)) return false;
    try {
        new Intl.DateTimeFormat("en", { timeZone: value });
        return true;
    } catch {
        return false;
    }
}

function matches(value, shape) {
    return (
        isRecord(value) &&
        Object.entries(shape).every(([field, check]) => check(value[field]))
    );
}

function holderOf(value) {
    return matches(value, {
        user: isId,
        language: (language) => LANGUAGES.includes(language),
        session: isText,
        active: isFlag,
        confirmedAt: isTime,
        removal: (token) => isText(token) && /^[0-9a-f]{32}$/i.test(token),
        retryAt: orNull(isTime),
    })
        ? value
        : undefined;
}

function displayUnitsOf(value) {
    if (typeof value !== "object" || value === null) return null;
    const validPair =
        (value.energy === "MWh" && value.scale === 1) ||
        (value.energy === "kWh" && value.scale === 1000);
    if (
        !validPair ||
        !Number.isInteger(value.summary_decimals) ||
        value.summary_decimals < 0 ||
        value.summary_decimals > 5 ||
        !Number.isInteger(value.hourly_decimals) ||
        value.hourly_decimals < 0 ||
        value.hourly_decimals > 5
    )
        return null;
    return {
        energy: value.energy,
        power: value.scale === 1 ? "MW" : "kW",
        dc_power: value.scale === 1 ? "MWp" : "kWp",
        scale: value.scale,
        summary_decimals: value.summary_decimals,
        hourly_decimals: value.hourly_decimals,
    };
}

function scaleDecimalText(value, scale) {
    if (value === 0) return "0";
    if (scale === 1) return String(value);
    const [mantissa = "0", exponent = "0"] = value.toExponential().split("e");
    return `${mantissa}e${Number(exponent) + 3}`;
}

function formatFixed(formatter, text) {
    const parts = formatter.formatToParts(text);
    const zero = parts.every(
        ({ type, value }) =>
            (type !== "integer" && type !== "fraction") || /^0+$/.test(value),
    );
    return parts
        .filter(({ type }) => !zero || type !== "minusSign")
        .map(({ value }) => value)
        .join("");
}

function scaleDecimal(value, scale) {
    if (
        value === null ||
        value === undefined ||
        !Number.isFinite(value) ||
        value === 0 ||
        scale === 1
    )
        return value;
    const [mantissa = "0", exponent = "0"] = value.toExponential().split("e");
    return Number(`${mantissa}e${Number(exponent) + 3}`);
}

function plantOf(value, key) {
    if (
        !matches(value, {
            tenant: isId,
            site: isId,
            plant: isId,
            name: isText,
            workspace: isText,
            openedAt: orNull(isTime),
            attemptedAt: orNull(isTime),
            refreshedAt: orNull(isTime),
        }) ||
        !sameKey(key, [value.tenant, value.site, value.plant])
    )
        return undefined;
    const displayUnits = displayUnitsOf(value.displayUnits);
    if (value.refreshedAt !== null && displayUnits === null) return undefined;
    const timezone = isZone(value.timezone) ? value.timezone : null;
    return {
        ...value,
        timezone,
        readOn: timezone && isDate(value.readOn) ? value.readOn : null,
        displayUnits,
    };
}

const rowsOf = (check, figured) => (rows) =>
    isList(rows) &&
    rows.length <= MAX_ROWS &&
    rows.every(check) &&
    (rows.length === 0 || rows.some(figured)) &&
    ordered(rows);

const FORECAST_DAY = {
    freshness: isText,
    stale_reason: orNull(isText),
    unavailable_reason: orNull(isText),
    rule: (value) => value == null || isText(value),
    issue: (value) =>
        value === undefined ||
        value === null ||
        matches(value, {
            slot_at: isInstant,
            issued_at: isInstant,
        }),
    updated_at: (value) =>
        value === undefined || value === null || isInstant(value),
    calculated_afterwards: (value) => value === undefined || isFlag(value),
    outage_unknown: (value) => value === undefined || isFlag(value),
    day_outages: (value) =>
        value === undefined ||
        (Array.isArray(value) &&
            value.every(
                (row) =>
                    isRecord(row) &&
                    (row.effect !== "grid_limit" ||
                        (Number.isFinite(row.grid_limit_mw) &&
                            row.grid_limit_mw >= 0 &&
                            isInstant(row.starts_at) &&
                            orNull(isInstant)(row.ends_at))),
            )),
    full_stop: (value) => value === undefined || isFlag(value),
    total_mwh: isFigure,
    partial: isFlag,
    affected: orNull((affected) =>
        matches(affected, {
            status: isText,
            total_mwh: isFigure,
            partial: isFlag,
        }),
    ),
    rows: rowsOf(
        (row) =>
            matches(row, {
                start: isBoundary,
                end: isBoundary,
                mwh: isEnergy,
                affected_mwh: isEnergy,
            }),
        (row) => row.mwh !== null || row.affected_mwh !== null,
    ),
};

const PRODUCTION_DAY = {
    total_mwh: isFigure,
    complete: isFlag,
    rows: rowsOf(
        (row) =>
            matches(row, {
                start: isBoundary,
                end: isBoundary,
                mwh: isEnergy,
                quality: orNull(isText),
                source: orNull(isText),
                provisional: orNull(isFlag),
            }) &&
            [row.quality, row.source, row.provisional].every(
                (field) => (field === null) === (row.mwh === null),
            ),
        (row) => row.mwh !== null,
    ),
};

function forecastFits(day) {
    if ("source_kind" in day && day.source_kind !== "forecast") return false;
    if (day.unavailable_reason === null)
        return (
            day.issue != null &&
            day.rows.every((row) => row.sources == null) &&
            (day.affected !== null ||
                day.rows.every((row) => row.affected_mwh === null))
        );
    return (
        day.freshness === "missing" &&
        day.stale_reason === null &&
        day.issue == null &&
        day.total_mwh === null &&
        day.partial === false &&
        day.affected === null &&
        day.rows.length === 0
    );
}

// Round the exclusive end outwards: a microsecond of daylight still overlaps the next interval.
function daylightEnd(stamp) {
    const submillisecond = /\.\d{3}(\d+)(?:Z|[+-])/.exec(stamp)?.[1];
    return Date.parse(stamp) + Number(/[1-9]/.test(submillisecond ?? ""));
}

function savedDaylightWindows(day) {
    const windows = day.daylight_windows;
    if (!Array.isArray(windows) || windows.length > MAX_ROWS) return undefined;
    const rows = [];
    for (const window of windows) {
        if (!matches(window, { starts_at: isInstant, ends_at: isInstant }))
            return undefined;
        rows.push({
            start: window.starts_at,
            end: new Date(daylightEnd(window.ends_at)).toISOString(),
        });
    }
    return ordered(rows) && onDay({ ...day, rows }) ? windows : undefined;
}

function dayOf(value, key, plant, kind) {
    if (
        !matches(value, {
            tenant: (tenant) => tenant === plant.tenant,
            site: (site) => site === plant.site,
            plant: (id) => id === plant.plant,
            kind: (stored) => stored === kind,
            date: isDate,
            timezone: isZone,
            ...(kind === "forecast" ? FORECAST_DAY : PRODUCTION_DAY),
        }) ||
        !sameKey(key, [
            plant.tenant,
            plant.site,
            plant.plant,
            kind,
            value.date,
        ]) ||
        (kind === "forecast" && !forecastFits(value)) ||
        !onDay(value)
    )
        return undefined;
    if (value.daylight_windows == null) return value;
    return { ...value, daylight_windows: savedDaylightWindows(value) };
}

function cleanLabel(name, fallback) {
    return (
        name
            .replace(/\p{White_Space}+/gu, " ")
            // Python also treats the four information separators as whitespace.
            .replace(/[\p{Cc}\p{Bidi_Control}\p{Cs}\ufffe\uffff]/gu, (ch) =>
                ch >= "\u001c" && ch <= "\u001f" ? " " : "",
            )
            .replace(/ +/g, " ")
            .trim() || fallback
    );
}

function buildPage(copy, address, { now, zone, outcome }) {
    const holder = copy.holder;
    if (!holder) return NOTICE;
    const languages = [holder.language];
    const sentence = (key) => (text) => `<p>${escape(text[key])}</p>\n`;
    if (outcome) return noticePage({ languages, body: sentence(outcome) });
    if (!holder.active || expired(holder, now) || refused(holder, copy.marks))
        return noticePage({ languages });
    const text = TEXTS[holder.language];
    const namedPlant = (plant) => ({
        ...plant,
        name: cleanLabel(plant.name, text.plant),
        workspace: cleanLabel(plant.workspace, text.workspace),
    });
    const format = formats(holder.language, zone, now);
    if (
        address.removal &&
        address.token === undefined &&
        copy.plants.length > 0
    )
        return noticePage({
            languages,
            title: TEXTS[holder.language].confirmHeading,
            body: (text) => confirmation(text, holder.removal),
        });
    if (copy.plant)
        return plantPage(
            holder.language,
            namedPlant(copy.plant),
            address,
            copy.days,
            format,
        );
    const plants = copy.plants
        .map(namedPlant)
        .sort(
            (first, second) =>
                first.workspace.localeCompare(second.workspace) ||
                first.name.localeCompare(second.name),
        );
    const showingPlants = address.entry === true && plants.length > 0;
    return noticePage({
        languages,
        showingPlants,
        title: showingPlants
            ? TEXTS[holder.language].savedPlantsLink
            : undefined,
        body: (text) => savedList(text, plants, format, !showingPlants),
    });
}

function formats(language, zone, now) {
    const device = new Intl.DateTimeFormat(language, {
        ...DATE_TIME,
        timeZone: zone,
        timeZoneName: "shortOffset",
    });
    const calendar = new Intl.DateTimeFormat(language, {
        dateStyle: "long",
        timeZone: "UTC",
    });
    return {
        now,
        device: (value) => device.format(new Date(value)),
        day: (date) => calendar.format(new Date(`${date}T00:00:00Z`)),
    };
}

function plantLink(plant, kind, date) {
    return `/app/w/${plant.tenant}/plants/${plant.site}/${kind}/${date ? `?date=${date}` : ""}`;
}

function link(href, label) {
    return `<a href="${escape(href)}">${escape(label)}</a>`;
}

function readTime(text, plant, format) {
    if (plant.refreshedAt === null) return text.notRead;
    const hours = Math.floor(
        Math.max(0, format.now - plant.refreshedAt) / 3_600_000,
    );
    return text.read(format.device(plant.refreshedAt), text.age(hours));
}

function workspaceLine(plant) {
    return `<p class="workspace"><bdi>${escape(plant.workspace)}</bdi> (#${plant.tenant}) · #${plant.site}</p>`;
}

function savedList(text, plants, format, heading) {
    if (plants.length === 0) return "";
    const items = plants.map(
        (plant) =>
            `<li><bdi>${link(plantLink(plant, "forecast"), plant.name)}</bdi>
${workspaceLine(plant)}
<p class="saved-at">${escape(readTime(text, plant, format))}</p></li>`,
    );
    return `${heading ? `<h2>${escape(text.savedPlants)}</h2>` : ""}
<ul class="saved-list" role="list">
${items.join("\n")}
</ul>
<p>${link("/app/?saved=remove", text.remove)}</p>
`;
}

function confirmation(text, token) {
    return `<h2>${escape(text.confirmHeading)}</h2>
<p>${escape(text.confirmText)}</p>
<p>${link(`/app/?saved=remove&token=${token}`, text.confirm)}</p>
<p>${link("/app/", text.keep)}</p>
`;
}

function chosenDay(days, address, now, timezone) {
    if (address.date) return days.find((day) => day.date === address.date);
    if (days.length === 0) return undefined;
    const zone = timezone ?? days.at(-1).timezone;
    const target = plantDay(zone, address.kind === "forecast" ? 1 : -1, now);
    return (
        days.find((day) => day.date === target) ??
        days.findLast((day) => day.date < target) ??
        days[0]
    );
}

function plantDay(timeZone, offset, now) {
    const today = Date.parse(`${localDate(timeZone)(now)}T00:00:00Z`);
    return new Date(today + offset * DAY_MS).toISOString().slice(0, 10);
}

function forecastWindow(plant, days, now) {
    const zone = plant.timezone ?? days.at(-1)?.timezone;
    if (!zone) return null;
    const anchor = Date.parse(plant.readOn ?? localDate(zone)(now));
    return (date) => {
        const offset = (Date.parse(date) - anchor) / DAY_MS;
        return offset >= -7 && offset <= 2;
    };
}

function plantPage(language, plant, address, storedDays, format) {
    const text = TEXTS[language];
    const { kind } = address;
    const inWindow =
        kind === "forecast"
            ? forecastWindow(plant, storedDays, format.now)
            : null;
    const days = inWindow
        ? storedDays.filter((day) => inWindow(day.date))
        : storedDays;
    const outside = address.date && inWindow && !inWindow(address.date);
    const day = chosenDay(days, address, format.now, plant.timezone);
    const index = day ? days.indexOf(day) : -1;
    const neighbours = [
        index > 0 &&
            link(plantLink(plant, kind, days[index - 1].date), text.previous),
        index >= 0 &&
            index < days.length - 1 &&
            link(plantLink(plant, kind, days[index + 1].date), text.next),
    ].filter(Boolean);
    const views = ["forecast", "production"].map((view) =>
        view === kind
            ? `<span aria-current="page">${escape(text.kinds[view])}</span>`
            : link(plantLink(plant, view), text.kinds[view]),
    );
    const content =
        kind === "forecast" && address.forecast && !outside
            ? forecastMark(text.checkOnline)
            : day
              ? kind === "forecast"
                  ? forecastDay(text, plant, day, format, language)
                  : productionDay(text, plant, day, format, language)
              : days.length > 0
                ? heldDays(text, plant, kind, days, format)
                : `<p>${escape(outside ? text.dayNotSaved : text.noDays)}</p>\n`;
    return `<!doctype html>
<html lang="${language}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>${escape(`${plant.name}: ${text.kinds[kind]} | Pyracast`)}</title>
<style>
${STYLE}
</style>
</head>
<body>
<main class="plant">
<header class="plant-header">
<div class="back">${link("/app/", text.savedPlantsLink)}</div>
<h1><bdi>${escape(plant.name)}</bdi></h1>
${workspaceLine(plant)}
</header>
<div class="saved-state">
<p class="saved-label"><strong>${escape(text.showingSaved)}</strong></p>
<p class="saved-at">${escape(readTime(text, plant, format))}</p>
<a href="" class="retry">${escape(text.tryAgain)}</a>
</div>
<nav class="view-links" aria-label="${escape(text.views)}">${views.join("")}</nav>
<section class="figures">
${dayHeader(text, day, kind, format, neighbours)}
<div class="day-content">
${content}</div>
</section>
<footer>${link("/app/?saved=remove", text.remove)}</footer>
</main>
</body>
</html>
`;
}

function dayHeader(text, day, kind, format, neighbours) {
    if (!day) return `<h2>${escape(text.kinds[kind])}</h2>`;
    return `<div class="day-header">
<div>
<h2><time datetime="${escape(day.date)}">${escape(format.day(day.date))}</time></h2>
<p class="day-meta">${escape(text.localTime)} · ${escape(day.timezone)}</p>
</div>
${neighbours.length ? `<nav class="day-navigation" aria-label="${escape(text.dayNavigation)}">${neighbours.join("")}</nav>` : ""}
</div>`;
}

function heldDays(text, plant, kind, days, format) {
    return `<p>${escape(text.dayNotSaved)}</p>
<h3>${escape(text.savedDays)}</h3>
<ul class="days">
${days.map((day) => `<li>${link(plantLink(plant, kind, day.date), format.day(day.date))}</li>`).join("\n")}
</ul>
`;
}

function label(labels, code) {
    return Object.hasOwn(labels, code) ? labels[code] : code;
}

const OTHER_ASSUMPTIONS = new Set([
    "outage_over",
    "outage_goes_on",
    "no_outage",
]);
const LEGACY_FULL_OUTAGE = new Set(["estimated", "planned"]);

function isOtherFigure({ status }) {
    return OTHER_ASSUMPTIONS.has(status);
}

function normalizeSavedDay(day) {
    if (!day.affected || !LEGACY_FULL_OUTAGE.has(day.affected.status))
        return day;
    return {
        ...day,
        full_stop: true,
        total_mwh: day.affected.total_mwh,
        partial: day.affected.partial,
        affected: null,
        rows: day.rows.map((row) => ({
            ...row,
            mwh: row.affected_mwh,
            affected_mwh: null,
        })),
    };
}

function sourceLabel(sources, code) {
    return typeof code === "string" && Object.hasOwn(sources, code)
        ? sources[code]
        : "—";
}

function intervalFormat(language, day) {
    const offset = new Intl.DateTimeFormat(language, {
        timeZone: day.timezone,
        timeZoneName: "shortOffset",
    });
    const offsets = new Set(
        day.rows
            .flatMap((row) => [row.start, row.end])
            .map(
                (instant) =>
                    offset
                        .formatToParts(new Date(instant))
                        .find((part) => part.type === "timeZoneName")?.value,
            ),
    );
    const time = new Intl.DateTimeFormat(language, {
        timeZone: day.timezone,
        hour: "2-digit",
        minute: "2-digit",
        hourCycle: "h23",
        ...(offsets.size > 1 ? { timeZoneName: "shortOffset" } : {}),
    });
    return (row) =>
        `${time.format(new Date(row.start))}–${time.format(new Date(row.end))}`;
}

function unitFormatters(language, units) {
    const summary = new Intl.NumberFormat(language, {
        minimumFractionDigits: units.summary_decimals,
        maximumFractionDigits: units.summary_decimals,
        roundingMode: "halfExpand",
    });
    const hourly = new Intl.NumberFormat(language, {
        minimumFractionDigits: units.hourly_decimals,
        maximumFractionDigits: units.hourly_decimals,
        roundingMode: "halfExpand",
    });
    return {
        unit: units.energy,
        summary: (value) =>
            value === null
                ? "—"
                : formatFixed(summary, scaleDecimalText(value, units.scale)),
        hourly: (value) =>
            value === null
                ? "—"
                : formatFixed(hourly, scaleDecimalText(value, units.scale)),
    };
}

function total(text, title, value, partial, unitFormat) {
    return `<p class="total"><span>${escape(title)}</span>
<strong>${escape(unitFormat.summary(value))} <span>${escape(unitFormat.unit)}</span></strong>
${partial ? `<small>${escape(text.partial)}</small>` : ""}</p>
`;
}

function forecastMark(message) {
    return `<p class="mark">${escape(message)}</p>`;
}

function isFullStop(day) {
    return (
        day.full_stop === true ||
        (day.affected !== null && LEGACY_FULL_OUTAGE.has(day.affected.status))
    );
}

function gridNotes(text, day, language, units) {
    const number = new Intl.NumberFormat(language, {
        maximumSignificantDigits: 17,
    });
    const parts = [];
    for (const row of day.day_outages ?? []) {
        if (row.effect !== "grid_limit") continue;
        const time = new Intl.DateTimeFormat(language, {
            ...DATE_TIME,
            timeZone: day.timezone,
        });
        const value =
            row.grid_limit_mw === 0
                ? text.noExport
                : `${text.gridLimit} ${number.format(scaleDecimalText(row.grid_limit_mw, units.scale))} ${units.power} AC`;
        const end = row.ends_at
            ? time.format(new Date(row.ends_at))
            : text.untilLifted;
        parts.push(
            `${value} · ${time.format(new Date(row.starts_at))} – ${end}`,
        );
    }
    return parts;
}

function forecastNotes(text, day, format, language, units) {
    const number = new Intl.NumberFormat(language, {
        maximumFractionDigits: Math.max(units.summary_decimals, 2),
    });
    const power = (value, unit) =>
        `${number.format(scaleDecimal(value, units.scale))} ${unit}`;
    const state = day.assumed_state;
    const basis = day.forecast_basis;
    const parts = [];
    const stopped = isFullStop(day);
    const showState =
        Number.isFinite(state?.panels_mwp) &&
        state.panels_mwp >= 0 &&
        isFlag(state.whole_plant) &&
        !(stopped && state.whole_plant);
    if (showState) {
        const panels = power(state.panels_mwp, units.dc_power);
        const count =
            Number.isInteger(state.station_count) &&
            Number.isInteger(state.stations_in_service)
                ? state.station_count
                : null;
        const detail =
            state.whole_plant && !stopped
                ? text.whole(panels, count)
                : [
                      text.working(panels),
                      count == null
                          ? null
                          : text.stations(state.stations_in_service, count),
                  ]
                      .filter(Boolean)
                      .join(", ");
        parts.push(
            `${stopped ? text.stopped : text.assumed}: ${isDate(state.since) ? text.since(detail, format.day(state.since)) : detail}`,
        );
    }
    parts.push(...gridNotes(text, day, language, units));
    if (!basis) return parts;
    if (
        !(showState && state.whole_plant) &&
        Number.isFinite(basis.panel_capacity_mwp) &&
        basis.panel_capacity_mwp > 0
    )
        parts.push(
            `${text.capacity}: ${power(basis.panel_capacity_mwp, units.dc_power)}`,
        );
    if (
        Number.isFinite(basis.limit_mw) &&
        basis.limit_mw > 0 &&
        ["export_limit", "inverter_capacity"].includes(basis.limit_kind)
    )
        parts.push(
            `${basis.limit_kind === "export_limit" ? text.exportLimit : text.inverter}: ${power(basis.limit_mw, units.power)}`,
        );
    if (["net_export", "ac_generation"].includes(basis.measurement_basis))
        parts.push(
            `${text.meterPoint}: ${basis.measurement_basis === "net_export" ? text.net : text.generation}`,
        );
    if (isDate(basis.history_from)) {
        const first = format.day(basis.history_from);
        if (isDate(basis.history_through)) {
            const count =
                Number.isSafeInteger(basis.meter_days) && basis.meter_days >= 0
                    ? ` (${text.measured(basis.meter_days)})`
                    : "";
            parts.push(
                `${text.history}: ${first} – ${format.day(basis.history_through)}${count}`,
            );
        } else parts.push(`${text.from}: ${first}`);
    }
    return parts;
}

function formatUpdateWhen(language, zone, stamp, today) {
    const at = new Date(stamp);
    const stampDay = localDate(zone)(at);
    const clock = new Intl.DateTimeFormat(language, {
        hour: "2-digit",
        minute: "2-digit",
        hourCycle: "h23",
        timeZone: zone,
    }).format(at);
    if (stampDay === today) return clock;
    const sameYear = stampDay.slice(0, 4) === today.slice(0, 4);
    const day = new Intl.DateTimeFormat(language, {
        day: "numeric",
        month: "short",
        ...(sameYear ? {} : { year: "numeric" }),
        timeZone: zone,
    }).format(at);
    return `${day}, ${clock}`;
}

function isLatestProductionStale(forecastDate, latestDay) {
    if (!isDate(forecastDate) || !isDate(latestDay)) return false;
    const diff =
        (Date.parse(`${forecastDate}T00:00:00Z`) -
            Date.parse(`${latestDay}T00:00:00Z`)) /
        DAY_MS;
    return diff > LATEST_PRODUCTION_WARNING_DAYS;
}

function forecastDayNotes(text, day, zone, format) {
    const latestDay = isDate(day.forecast_basis?.latest_usable_production_day)
        ? day.forecast_basis.latest_usable_production_day
        : null;
    const latestStale =
        latestDay !== null && isLatestProductionStale(day.date, latestDay);
    const hasUnknownNote =
        day.outage_unknown === true ||
        day.affected?.status === "unknown_impact";
    const unknownStatusNote =
        day.affected &&
        !isOtherFigure(day.affected) &&
        day.affected.status !== "unknown_impact"
            ? label(text.impacts, day.affected.status)
            : "";
    return [
        Number.isSafeInteger(day.provisional_record_days)
            ? `${text.provisionalForecast(day.provisional_record_days)}${day.date === plantDay(zone, 1, format.now) ? ` ${text.forecastEmailLater}` : ""}`
            : "",
        day.stale_reason !== null ? text.forecastOverdue : "",
        latestStale
            ? `${text.latestUsableProduction(format.day(latestDay))} ${text.latestUsableProductionStale}`
            : "",
        hasUnknownNote ? text.impacts.unknown_impact : "",
        unknownStatusNote,
    ].filter(Boolean);
}

function resolveSecondFigure(text, day) {
    if (day.affected === null || day.affected.status === "unknown_impact")
        return { affected: null, scenario: null };
    const hasSecond =
        OTHER_ASSUMPTIONS.has(day.affected.status) ||
        day.affected.total_mwh !== null ||
        day.rows.some((row) => row.affected_mwh !== null);
    if (!hasSecond) return { affected: null, scenario: null };
    const affected = day.affected;
    const key = OTHER_ASSUMPTIONS.has(affected.status)
        ? affected.status
        : "other";
    return { affected, scenario: text.scenarios[key] };
}

function forecastDay(text, plant, rawDay, format, language) {
    const day = normalizeSavedDay(rawDay);
    const zone = plant.timezone ?? day.timezone;
    const today = localDate(zone)(format.now);
    const past = day.date < today;
    if (day.unavailable_reason !== null) {
        const checked = plant.readOn !== null && plant.readOn > day.date;
        return forecastMark(
            past && !checked
                ? text.checkOnline
                : label(text.reasons, day.unavailable_reason),
        );
    }
    if (past && day.freshness !== "archived")
        return forecastMark(text.checkOnline);
    const unitFormat = unitFormatters(language, plant.displayUnits);
    const time = new Intl.DateTimeFormat(language, {
        ...DATE_TIME,
        timeZone: zone,
    }).format(new Date(day.issue.slot_at));
    const updatedLine =
        !past && day.updated_at
            ? text.updatedAt(
                  formatUpdateWhen(language, zone, day.updated_at, today),
              )
            : "";
    const notes = forecastDayNotes(text, day, zone, format);
    const basis = forecastNotes(
        text,
        rawDay,
        format,
        language,
        plant.displayUnits,
    ).join(" · ");
    const made = day.calculated_afterwards
        ? text.calculatedAfterwards
        : text.forecastData(time);
    const provenance = `<div class="meta"><p>${escape(made)}</p>${updatedLine ? `<p>${escape(updatedLine)}</p>` : ""}${basis ? `<p>${escape(basis)}</p>` : ""}</div>
${notes.map((value) => `<p class="mark">${escape(value)}</p>`).join("")}`;
    const { affected, scenario } = resolveSecondFigure(text, day);
    const totals = `<div class="totals">
${total(text, scenario ? scenario.baseTotal : text.total, day.total_mwh, day.partial, unitFormat)}
${affected ? total(text, scenario.total, affected.total_mwh, affected.partial, unitFormat) : ""}
</div>`;
    if (day.rows.length === 0)
        return `${totals}${provenance}${emptyChart(text, day)}`;
    const interval = intervalFormat(language, day);
    const head = [
        text.interval,
        ...(affected
            ? [
                  scenario.baseColumn(unitFormat.unit),
                  scenario.column(unitFormat.unit),
              ]
            : [text.energy(unitFormat.unit)]),
    ];
    const rowHtml = (row) => {
        const cells = [
            `<td>${escape(interval(row))}</td>`,
            `<td class="number">${escape(unitFormat.hourly(row.mwh))}</td>`,
        ];
        if (affected)
            cells.push(
                `<td class="number">${escape(unitFormat.hourly(row.affected_mwh))}</td>`,
            );
        return `<tr>${cells.join("")}</tr>`;
    };
    const chartHtml = charts(
        text,
        plant,
        day,
        format,
        language,
        scenario,
        unitFormat,
    );
    const hasQuarters = day.rows.some(
        (row) => Date.parse(row.end) - Date.parse(row.start) < 30 * 60_000,
    );
    if (!hasQuarters)
        return `${totals}${provenance}${chartHtml}${table(text, head, day.rows.map(rowHtml))}`;
    const parsedRows = day.rows.map((row) => ({
        ...row,
        start: Date.parse(row.start),
        end: Date.parse(row.end),
    }));
    const full = dayRange(day, parsedRows);
    const plainSum = (values) => values.reduce((sum, value) => sum + value, 0);
    const grouped = groupQuarterHours(day.rows, full[0], full[1], {
        valueOf: (row) => row.mwh,
        sum: plainSum,
        expectedDurationMs: 15 * 60_000,
    });
    const groups = grouped.map((group) => {
        const hourLabel = interval({ start: group.start, end: group.end });
        const baseDisplay = group.complete
            ? `${unitFormat.hourly(group.total)} ${unitFormat.unit}`
            : "—";
        const affectedSummary = affected
            ? sumHourTile(group.ordered, group.start, group.end, {
                  valueOf: (row) => row.affected_mwh,
                  sum: plainSum,
                  expectedDurationMs: 15 * 60_000,
              })
            : null;
        const affectedDisplay = affectedSummary
            ? affectedSummary.complete
                ? `${unitFormat.hourly(affectedSummary.total)} ${unitFormat.unit}`
                : "—"
            : null;
        const totalHtml = affectedSummary
            ? `<span class="hour-totals"><span class="hour-series"><i class="normal" aria-hidden="true"></i><span class="hour-series-name">${escape(scenario.baseTotal)}:</span> ${escape(baseDisplay)}</span><span class="hour-series"><i class="affected" aria-hidden="true"></i><span class="hour-series-name">${escape(scenario.total)}:</span> ${escape(affectedDisplay)}</span></span>`
            : `<span class="hour-total">${escape(baseDisplay)}</span>`;
        const incomplete =
            !group.complete || (affectedSummary && !affectedSummary.complete);
        const flag = incomplete
            ? ` <span class="hour-flag">${escape(text.incompleteHour)}</span>`
            : "";
        return `<details class="hour-group">
<summary><span class="hour-label">${escape(hourLabel)}</span>${totalHtml}${flag}</summary>
${quarterTableBlock(group.ordered.map(rowHtml), `${text.quarterValues} · ${hourLabel}`, Boolean(affected))}
</details>`;
    });
    const groupsHead = `<div class="hour-groups-head${affected ? " has-outage" : ""}"><span>${escape(head[0])}</span>${head
        .slice(1)
        .map((cell) => `<span class="number">${escape(cell)}</span>`)
        .join("")}</div>`;
    return `${totals}${provenance}${chartHtml}<details class="interval-values" open>
<summary>${escape(text.intervalValues)}</summary>
<div class="hour-groups">
${groupsHead}
${groups.join("\n")}
</div>
</details>
`;
}

function quarterTableBlock(rows, regionLabel, hasOutage) {
    const cols = hasOutage
        ? '<colgroup><col class="col-time"><col class="col-val"><col class="col-val"></colgroup>'
        : '<colgroup><col class="col-time"><col class="col-val"></colgroup>';
    return `<div class="table" role="region" aria-label="${escape(regionLabel)}" tabindex="0">
<table class="hour-quarters${hasOutage ? " has-outage" : ""}" aria-label="${escape(regionLabel)}">
${cols}
<tbody>
${rows.join("\n")}
</tbody>
</table>
</div>`;
}

function tableBlock(caption, head, rows, regionLabel = caption) {
    return `<div class="table" role="region" aria-label="${escape(regionLabel)}" tabindex="0">
<table>
<caption>${escape(caption)}</caption>
<thead><tr>${head.map((cell) => `<th scope="col">${escape(cell)}</th>`).join("")}</tr></thead>
<tbody>
${rows.join("\n")}
</tbody>
</table>
</div>`;
}

function table(text, head, rows) {
    return `<details class="interval-values" open>
<summary>${escape(text.intervalValues)}</summary>
${tableBlock(text.intervals, head, rows)}
</details>
`;
}

function emptyChart(text, day) {
    return `${day.daylight_windows?.length === 0 ? `<p>${escape(text.noDaylight)}</p>` : ""}<p>${escape(text.noRows)}</p>`;
}

function dayEdge(dateOf, date, low, high, start) {
    while (high - low > 1) {
        const mid = Math.floor((high + low) / 2);
        if ((dateOf(mid) === date) === start) high = mid;
        else low = mid;
    }
    return high;
}

function dayRange(day, rows) {
    const dateOf = localDate(day.timezone);
    const first = rows[0].start;
    const last = rows.at(-1).end - 1;
    // A sample within the day anchors each search even when local midnight is skipped.
    const margin = 2 * DAY_MS;
    return [
        dayEdge(dateOf, day.date, first - margin, first, true),
        dayEdge(dateOf, day.date, last, last + margin, false),
    ];
}

function focusRange(rows, daylight, full) {
    const positive = rows.filter((row) => row.mwh > 0 || row.affected_mwh > 0);
    if (daylight.length === 0) {
        const known = positive.length
            ? positive
            : rows.filter((row) => row.mwh != null || row.affected_mwh != null);
        return [known[0].start, known.at(-1).end];
    }
    const overlapping = rows.filter((row) =>
        daylight.some(({ start, end }) => row.start < end && row.end > start),
    );
    const shown = [...daylight, ...overlapping, ...positive];
    return [
        Math.max(full[0], Math.min(...shown.map((row) => row.start))),
        Math.min(full[1], Math.max(...shown.map((row) => row.end))),
    ];
}

function chartTicks(first, last, dayStart) {
    const hour = 3_600_000;
    const span = last - first;
    const step = Math.ceil(span / (4 * hour)) * hour;
    const ticks = [first];
    let tick = dayStart + (Math.floor((first - dayStart) / step) + 1) * step;
    for (; tick < last; tick += step) {
        if (tick - first >= span * 0.12 && last - tick >= span * 0.12)
            ticks.push(tick);
    }
    ticks.push(last);
    return ticks;
}

function charts(text, plant, day, format, language, scenario, unitFormat) {
    const time = new Intl.DateTimeFormat(language, {
        timeZone: day.timezone,
        hour: "2-digit",
        minute: "2-digit",
        hourCycle: "h23",
    });
    const clock = (instant) => time.format(instant);
    const invalid = (row) =>
        day.kind === "production" && row.quality === "invalid";
    const rows = day.rows.map((row) => ({
        ...row,
        mwh: invalid(row) ? null : row.mwh,
        affected_mwh: scenario ? row.affected_mwh : null,
        start: Date.parse(row.start),
        end: Date.parse(row.end),
    }));
    if (!rows.some((row) => row.mwh != null || row.affected_mwh != null))
        return `<p class="chart-note">${escape(text.invalidReadings)}</p>`;
    const daylight = (day.daylight_windows ?? []).map((window) => ({
        start: Date.parse(window.starts_at),
        end: daylightEnd(window.ends_at),
    }));
    const full = dayRange(day, rows);
    const top = Math.max(
        0,
        ...rows.flatMap((row) => [row.mwh ?? 0, row.affected_mwh ?? 0]),
    );
    const focus =
        day.daylight_windows?.length === 0 && top === 0
            ? null
            : focusRange(rows, daylight, full);
    const quarter =
        day.kind === "forecast" &&
        rows.some((row) => row.end - row.start < 30 * 60_000);
    const chart = (range) =>
        curve(text.curve(plant.name, format.day(day.date), scenario), {
            rows,
            daylight,
            range,
            dayStart: full[0],
            top,
            number: unitFormat.hourly,
            clock,
            affected: scenario !== null,
            quarter,
        });
    const zoomed = focus && (focus[0] !== full[0] || focus[1] !== full[1]);
    const plot =
        focus && !zoomed
            ? chart(full)
            : `<details class="full-day">
<summary>${escape(text.fullDay)}</summary>
${chart(full)}
</details>
${focus ? `<div class="focused-chart">${chart(focus)}</div>` : ""}`;
    const daylightNote = daylight.length
        ? `${text.daylight} · ${daylight.map(({ start, end }) => `${clock(start)}–${clock(end)}`).join(", ")}`
        : day.daylight_windows?.length === 0
          ? text.noDaylight
          : "";
    const legend =
        quarter && scenario
            ? `<div class="chart-legend"><span><i class="normal" aria-hidden="true"></i>${escape(scenario.baseTotal)}</span><span><i class="affected" aria-hidden="true"></i>${escape(scenario.total)}</span></div>\n`
            : "";
    const notes = [
        daylightNote,
        day.rows.some(invalid) ? text.invalidReadings : "",
        top === 0 ? text.allZero : "",
        quarter ? "" : (scenario?.legend ?? ""),
        text.marks,
    ].filter(Boolean);
    return `<div>
<strong class="chart-title">${escape(text.intervals)} (${escape(unitFormat.unit)})</strong>
${legend}${plot}
<div class="chart-note">${notes.map((note) => `<p>${escape(note)}</p>`).join("")}</div>
</div>
`;
}

function curve(
    label,
    { rows, daylight, range, dayStart, top, number, clock, affected, quarter },
) {
    const width = 600;
    const height = 180;
    const baseline = height - 1;
    const [first, last] = range;
    const point = (time) => ((time - first) / (last - first)) * width;
    const sun = daylight.map(({ start, end }) => {
        const startX = Math.max(0, point(start));
        const endX = Math.min(width, point(end));
        return endX > startX
            ? `<rect class="daylight" x="${startX.toFixed(2)}" y="0" width="${(endX - startX).toFixed(2)}" height="${height}"></rect>`
            : "";
    });
    const bars = rows.flatMap((row) => {
        if (row.start >= last || row.end <= first) return [];
        const start = point(row.start);
        const size = point(row.end) - start;
        if (quarter) {
            return [
                chartBar(row.mwh, start, size, "energy", baseline, top),
                affected
                    ? chartBar(
                          row.affected_mwh,
                          start,
                          size,
                          "affected",
                          baseline,
                          top,
                      )
                    : "",
            ];
        }
        const slot = affected ? size / 2 : size;
        const bar = (value, offset, kind) =>
            chartBar(
                value,
                start + offset + slot * 0.08,
                slot * 0.84,
                kind,
                baseline,
                top,
            );
        return [
            bar(row.mwh, 0, "energy"),
            affected ? bar(row.affected_mwh, slot, "affected") : "",
        ];
    });
    const ticks = chartTicks(first, last, dayStart);
    return `<div class="chart">
<div class="chart-y" aria-hidden="true"><span>${top > 0 ? escape(number(top)) : ""}</span><span>0</span></div>
<svg role="img" aria-label="${escape(label)}" viewBox="0 0 ${width} ${height}" preserveAspectRatio="none">
${sun.join("")}
${top > 0 ? `<line class="grid" x1="0" x2="${width}" y1="${height / 2}" y2="${height / 2}"></line>` : ""}
<line class="baseline" x1="0" x2="${width}" y1="${baseline}" y2="${baseline}"></line>
${bars.join("")}
</svg>
<div class="chart-time">${ticks.map((time) => `<span style="left:${((point(time) / width) * 100).toFixed(2)}%">${escape(clock(time))}</span>`).join("")}</div>
</div>
`;
}

function chartBar(value, x, width, kind, baseline, top) {
    if (value == null) return "";
    if (value === 0)
        return `<line class="zero zero-${kind}" x1="${x.toFixed(2)}" x2="${(x + width).toFixed(2)}" y1="${baseline}" y2="${baseline}"></line>`;
    const height = (value / top) * baseline;
    return `<rect class="${kind}" x="${x.toFixed(2)}" y="${(baseline - height).toFixed(2)}" width="${width.toFixed(2)}" height="${height.toFixed(2)}"></rect>`;
}

function sumHourTile(
    ordered,
    hourStart,
    hourEnd,
    { valueOf, sum, expectedDurationMs = null },
) {
    let cursor = hourStart;
    const values = [];
    for (const row of ordered) {
        const startMs = Date.parse(row.start);
        const endMs = Date.parse(row.end);
        const val = valueOf(row);
        if (
            startMs !== cursor ||
            endMs <= cursor ||
            endMs > hourEnd ||
            (expectedDurationMs !== null &&
                endMs - startMs !== expectedDurationMs) ||
            val === null
        ) {
            return { total: null, complete: false };
        }
        values.push(val);
        cursor = endMs;
    }
    const complete = cursor === hourEnd && values.length > 0;
    return { total: complete ? sum(values) : null, complete };
}

function groupQuarterHours(
    rows,
    dayStart,
    dayEnd,
    { valueOf, sum, expectedDurationMs = null },
) {
    const hourMs = 3_600_000;
    const buckets = new Map();
    for (const row of rows) {
        const index = Math.floor((Date.parse(row.start) - dayStart) / hourMs);
        const bucket = buckets.get(index);
        if (bucket) bucket.push(row);
        else buckets.set(index, [row]);
    }
    const groups = [];
    for (const index of [...buckets.keys()].sort((a, b) => a - b)) {
        const bucket = buckets.get(index);
        const hourStart = dayStart + index * hourMs;
        const hourEnd =
            dayEnd != null
                ? Math.min(hourStart + hourMs, dayEnd)
                : hourStart + hourMs;
        const ordered = [...bucket].sort(
            (a, b) => Date.parse(a.start) - Date.parse(b.start),
        );
        const summary = sumHourTile(ordered, hourStart, hourEnd, {
            valueOf,
            sum,
            expectedDurationMs,
        });
        groups.push({
            start: hourStart,
            end: hourEnd,
            rows: bucket,
            ordered,
            total: summary.total,
            complete: summary.complete,
        });
    }
    return groups;
}

function productionDay(text, plant, day, format, language) {
    const unitFormat = unitFormatters(language, plant.displayUnits);
    const lines = [
        total(text, text.total, day.total_mwh, false, unitFormat),
        `<p class="mark">${escape(text.complete[day.complete])}</p>\n`,
    ];
    if (day.rows.length === 0) {
        lines.push(emptyChart(text, day));
        return lines.join("");
    }
    const interval = intervalFormat(language, day);
    const head = [
        text.interval,
        text.energy(unitFormat.unit),
        text.quality,
        text.productionSource,
        text.mark,
    ];
    const rowHtml = (row) =>
        `<tr><td>${escape(interval(row))}</td><td class="number">${escape(unitFormat.hourly(row.mwh))}</td><td>${escape(row.quality === null ? "—" : label(text.qualities, row.quality))}</td><td>${escape(sourceLabel(text.sources, row.source))}</td><td>${escape(row.provisional ? text.provisional : "—")}</td></tr>`;
    const hasQuarters = day.rows.some(
        (row) => Date.parse(row.end) - Date.parse(row.start) < 30 * 60_000,
    );
    lines.push(charts(text, plant, day, format, language, null, unitFormat));
    if (!hasQuarters) {
        lines.push(table(text, head, day.rows.map(rowHtml)));
        return lines.join("");
    }
    const parsedRows = day.rows.map((row) => ({
        start: Date.parse(row.start),
        end: Date.parse(row.end),
    }));
    const [dayStart, dayEnd] = dayRange(day, parsedRows);
    const grouped = groupQuarterHours(day.rows, dayStart, dayEnd, {
        valueOf: (row) =>
            row.mwh === null || row.quality === "invalid" ? null : row.mwh,
        sum: (values) =>
            values.reduce(
                (totalWh, value) => totalWh + Math.round(value * 1e6),
                0,
            ) / 1e6,
    });
    const groups = grouped.map((group) => {
        const hourLabel = interval({ start: group.start, end: group.end });
        const totalDisplay = group.complete
            ? `${unitFormat.hourly(group.total)} ${unitFormat.unit}`
            : "—";
        const flag = group.complete
            ? ""
            : ` <span class="hour-flag">${escape(text.incompleteHour)}</span>`;
        return `<details class="hour-group">
<summary><span class="hour-label">${escape(hourLabel)}</span><span class="hour-total">${escape(totalDisplay)}</span>${flag}</summary>
${tableBlock(text.quarterValues, head, group.rows.map(rowHtml), `${text.quarterValues} · ${hourLabel}`)}
</details>`;
    });
    lines.push(
        `<details class="interval-values" open>
<summary>${escape(text.intervalValues)}</summary>
<div class="hour-groups">
${groups.join("\n")}
</div>
</details>
`,
    );
    return lines.join("");
}
