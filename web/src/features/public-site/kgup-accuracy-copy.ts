import type { Language } from "@/i18n/language";
import { inPartOf, partOf } from "@/lib/format/turkish-number";

const tr = {
    audience: "Lisanslı güneş santrali işleten şirketler için",
    heading: (closer: number, plants: number) =>
        `Modelimiz ${plants} santralin ${inPartOf(closer)}`,
    headingAccent: "üretime ilk KGÜP'ten daha yakın.",
    daily: "Günlük hata farkı, MWh",
    days: "gün",
    sum: "Bugünkü modelimizin ve ilk KGÜP'ün gündüz saatlerindeki mutlak hatalarını her santral için saat saat topladık.",
    resultHeading: "Gündüz saatlerinde ortalama hata",
    inBrief:
        "lisanslı güneş santralinde bugünkü modelimiz üretime ilk KGÜP'ten daha yakın.",
    results: (period: string) => `${period} sonuçları`,
    model: "Model tahmini",
    modelMeaning:
        "Bugünkü modelimiz o gün çalışsaydı ne tahmin ederdi? Bir gün önceki hava tahminleri ve önceki günlerin üretimiyle hesaplandı.",
    lastBeforePlan: "KGÜP'ün son saatinden önceki son tahmin.",
    recordedOutages: "Kayıtlı kesintiler hesaba katıldı.",
    plan: "İlk KGÜP",
    planMeaning: "Santral için bildirilen ilk üretim programı.",
    planUpdates: "Sonraki güncellemeler sayılmadı.",
    groups: { yekdem: "YEKDEM", other: "Diğer", all: "Tümü" },
    closer: "Model daha yakın",
    errorChange: "KGÜP'e göre hata",
    ofAcPower: "AC güce oranla",
    ofAcPowerTotal: "AC güce oranla, santrallerin ortalaması",
    perHour: (megawatts: number) =>
        `MWh: ${megawatts} MW santralde saat başına`,
    ofOutput: "Üretime oranla",
    ofOutputTotal: "Toplam üretime oranla",
    lowPriceStops: "Düşük fiyatta duruş",
    lowPriceStopsMeaning:
        "Modelimiz, piyasa fiyatından satan santralin hangi fiyatta durduğunu öğrenir. KGÜP saatinden önce açıklanan kesin fiyat bu düzeye inerse o saatleri sıfır tahmin eder.",
    scope: "Santraller",
    scopeMeaning: (compared: number, all: number) =>
        `Saatlik üretimi yayımlanan ${all} lisanslı güneş santralinden verisi ve ilk KGÜP'ü karşılaştırmaya yeten ${partOf(compared)}, toplayıcıların bildirdiği KGÜP'ler dahil.`,
    groupMeaning: (year: number) =>
        `YEKDEM: EPDK'nın ${year} nihai YEK listesindekiler. Diğer: listede olmayanlar.`,
    source: "Kaynak",
    sourceMeaning: (day: string) =>
        `Veri: EPİAŞ Şeffaflık Platformu. Hesap: Pyracast, ${day}.`,
    method: "Nasıl ölçüyoruz",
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
    heading: (closer, plants) =>
        `At ${closer} of ${plants} plants, our model is`,
    headingAccent: "closer to output than the first KGÜP.",
    daily: "Daily error difference, MWh",
    days: "days",
    sum: "We summed the absolute errors of our current model and the first KGÜP for each plant and daylight hour.",
    resultHeading: "Average error in daylight hours",
    inBrief:
        "licensed solar plants in Türkiye where our current model is closer to output than the first KGÜP.",
    results: (period) => `Results, ${period}`,
    model: "Model forecast",
    modelMeaning:
        "What would our current model have forecast had it been running that day? Calculated from the previous day's weather forecasts and the output of earlier days.",
    lastBeforePlan: "The last forecast before the KGÜP deadline.",
    recordedOutages: "Recorded outages were taken into account.",
    plan: "First KGÜP",
    planMeaning: "The first production plan filed for the plant.",
    planUpdates: "Later updates were not counted.",
    groups: { yekdem: "YEKDEM", other: "Other", all: "All" },
    closer: "Model closer",
    errorChange: "Error vs KGÜP",
    ofAcPower: "Of AC power",
    ofAcPowerTotal: "Of AC power, average of the plants",
    perHour: (megawatts) => `MWh: per hour at a ${megawatts} MW plant`,
    ofOutput: "Of output",
    ofOutputTotal: "Of total output",
    lowPriceStops: "Stops at low prices",
    lowPriceStopsMeaning:
        "For a plant that sells at the market price, our model learns at which price it stops. When the final price is out before the KGÜP deadline and falls to that level, it forecasts zero for those hours.",
    scope: "Plants",
    scopeMeaning: (compared, all) =>
        `The ${compared} of the ${all} licensed solar plants with published hourly output whose data and first KGÜP allow a comparison, including plans filed by aggregators.`,
    groupMeaning: (year) =>
        `YEKDEM: on EPDK's final ${year} list for the renewable support scheme. Other: not on it.`,
    source: "Source",
    sourceMeaning: (day) =>
        `Data: EPİAŞ Transparency Platform. Calculation: Pyracast, ${day}.`,
    method: "How we measure",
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
