import type { Language } from "@/i18n/language";

const tr = {
    audience: "Lisanslı güneş santrali işleten şirketler için",
    heading: "Model tahmini ve ilk KGÜP",
    headingAccent: "üretime ne kadar yakın?",
    resultHeading: "Gündüz saatlerinde ortalama hata",
    model: "Model tahmini",
    modelMeaning:
        "Bugünkü modelimiz o gün çalışsaydı ne tahmin ederdi? Bir gün önceki hava tahminleriyle hesaplandı.",
    lastBeforePlan: "KGÜP'ün son saatinden önceki son tahmin.",
    settledLearning: "Model, sonradan kesinleşen üretim kayıtlarıyla öğrendi.",
    weatherArrival: "Bazı hava tahminlerinin ne zaman ulaştığı doğrulanamadı.",
    recordedOutages: "Kayıtlı kesintiler hesaba katıldı.",
    plan: "İlk KGÜP",
    planMeaning:
        "Santral için bildirilen ilk üretim programı. Sonradan güncellenebilir; güncellemeleri saymadık.",
    groups: { yekdem: "YEKDEM", other: "Diğer", all: "Tümü" },
    closer: "Model daha yakın",
    ofAcPower: "AC güce oranla",
    ofAcPowerTotal: "AC güce oranla, santrallerin ortalaması",
    perHour: (megawatts: number) =>
        `MWh: ${megawatts} MW santralde saat başına`,
    ofOutput: "Üretime oranla",
    ofOutputTotal: "Toplam üretime oranla",
    lowPriceStops: "Düşük fiyatta duruş",
    lowPriceStopsMeaning:
        "Modelimiz, piyasa fiyatından satan santralin geçmişte hangi fiyatta durduğunu öğreniyor. Ertesi günün kesin fiyatı bu düzeye inerse o saatleri sıfır tahmin ediyor. Karşılaştırılan dönemde bu fiyat piyasa takvimine göre 14:00'te, KGÜP saatinden önce açıklanıyordu.",
    scope: "Santraller",
    scopeMeaning: (compared: number, all: number) =>
        `Saatlik üretimi yayımlanan ${all} lisanslı güneş santralinin ${compared} tanesi, toplayıcıların bildirdiği KGÜP'ler dahil. Kalan ${all - compared} santralde gerekli bilgi eksikti, inşaat sürüyordu ya da ilk KGÜP yoktu.`,
    groupMeaning: (year: number) =>
        `YEKDEM: EPDK'nın ${year} nihai YEK listesindekiler. Diğer: listede olmayanlar.`,
    outputInTheDark: (plants: number, days: number) =>
        `${plants === 1 ? "Bir" : plants} santralde ${days} gün sayılmadı: yayımlanan üretim gece saatlerine kaymıştı.`,
    source: "Kaynak",
    sourceMeaning: (day: string) =>
        `Veri: EPİAŞ Şeffaflık Platformu. Hesap: Pyracast, ${day}.`,
    action: "Kendi santraliniz için görün",
    monthly: "Aylara göre",
    chooseGroup: "Santraller",
    chart: "Gündüz saatlerinde AC güce oranla hata, %",
    table: "Gündüz saatlerinde hata",
    month: "Ay",
    plantCount: "Santral",
};

const en: typeof tr = {
    audience: "For companies operating licensed solar plants in Türkiye",
    heading: "Model forecast and first KGÜP:",
    headingAccent: "how close to output?",
    resultHeading: "Average error in daylight hours",
    model: "Model forecast",
    modelMeaning:
        "What would our current model have forecast had it been running that day? Calculated from the previous day's weather forecasts.",
    lastBeforePlan: "The last forecast before the KGÜP deadline.",
    settledLearning:
        "The model learned from output records that were settled later.",
    weatherArrival:
        "We could not verify when some of the weather forecasts arrived.",
    recordedOutages: "Recorded outages were taken into account.",
    plan: "First KGÜP",
    planMeaning:
        "The first production plan filed for the plant. It can be updated later; we did not count the updates.",
    groups: { yekdem: "YEKDEM", other: "Other", all: "All" },
    closer: "Model closer",
    ofAcPower: "Of AC power",
    ofAcPowerTotal: "Of AC power, average of the plants",
    perHour: (megawatts) => `MWh: per hour at a ${megawatts} MW plant`,
    ofOutput: "Of output",
    ofOutputTotal: "Of total output",
    lowPriceStops: "Stops at low prices",
    lowPriceStopsMeaning:
        "For a plant that sells at the market price, our model learns at which price it stopped in the past. If the next day's final prices fall to that level, it forecasts zero for those hours. In the compared period, the market's timetable had these prices out at 14:00, before the KGÜP deadline.",
    scope: "Plants",
    scopeMeaning: (compared, all) =>
        `${compared} of the ${all} licensed solar plants with published hourly output, including plans filed by aggregators. The other ${all - compared} lacked necessary information, were under construction or had no first KGÜP.`,
    groupMeaning: (year) =>
        `YEKDEM: on EPDK's final ${year} list for the renewable support scheme. Other: not on it.`,
    outputInTheDark: (plants, days) =>
        `${days === 1 ? "1 day" : `${days} days`} at ${plants === 1 ? "one plant" : `${plants} plants`} ${days === 1 ? "was" : "were"} not counted: the published output had slipped into the night.`,
    source: "Source",
    sourceMeaning: (day) =>
        `Data: EPİAŞ Transparency Platform. Calculation: Pyracast, ${day}.`,
    action: "See it for your own plant",
    monthly: "By month",
    chooseGroup: "Plants",
    chart: "Error in daylight hours, % of AC power",
    table: "Error in daylight hours",
    month: "Month",
    plantCount: "Plants",
};

const copy = { tr, en } as const;

export function kgupAccuracyCopy(language: Language): typeof tr {
    return copy[language];
}
