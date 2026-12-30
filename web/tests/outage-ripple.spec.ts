import { accessibilityViolations } from "./support/accessibility";
import { expect, test } from "./support/test";
import budget from "../bundle-budget.json";
import { gzipBytes } from "../testing/bundle-budget";
import {
    DEFAULT_INPUT,
    MW_PROBLEMS,
    TIME_PROBLEM,
    evaluateOutage,
    inferStartDay,
    outageRules,
    parseClock,
    readLossMw,
    minuteOf,
} from "../src/features/public-site/instruments/outage-ripple/model";
import { dotUnclearText } from "../src/features/public-site/number-input";
import { clock } from "../src/features/public-site/instruments/gates";
import {
    outageRippleDescription,
    outageRipplePath,
    outageRippleTitle,
    outageRippleUpdated,
} from "../src/lib/outage-ripple-metadata";
import { readBundle } from "../src/lib/content/store";

const bundleRules = readBundle().ruleData.rules;
const rules2026 = outageRules(bundleRules, "2026-12-30")!;
const rulesDec31 = outageRules(bundleRules, "2026-12-31")!;
const rules2027 = outageRules(bundleRules, "2027-01-01")!;
const rulesJan02 = outageRules(bundleRules, "2027-01-02")!;

test("outage model judges gates at askedAt, handles yesterday starts, DBP regimes, TEİAŞ, YEK-G, and day-ahead delay", () => {
    // Example: aggregator, 10 MW, 10:05–14:05, asked at 10:05, before 1 Jan 2027
    const base = evaluateOutage(DEFAULT_INPUT, rules2026);
    expect(base.askedAt).toBe(10 * 60 + 5);
    expect(base.returnNextDay).toBe(false);
    expect(base.returnLabel).toBeNull();
    expect(base.headline).toBe("Toplayıcınıza hemen bildirin.");
    expect(base.dbpLine).toBe(
        "EPİAŞ Dâhilî Bilgi Platformu'nda (DBP) 1 saat içinde açıklama zorunluluğu 1 Ocak 2027 günü yürürlüğe girer.",
    );
    expect(base.notes).toEqual([
        "Santraliniz iletime bağlıysa zorunlu kaybı TEİAŞ'a siz bildirin; lisanssızsa üretim planını (KGÜP) ve kullanılabilir gücü (EAK) de siz verirsiniz.",
    ]);
    expect(base.saleLine).toBe(
        "Satışı düzeltilebilen ilk saat 12:00–13:00, son 11:00.",
    );
    expect(base.tomorrowLine).toBeNull();
    expect(base.affectedHours.map((h) => [h.hour, h.state])).toEqual([
        [10, "closed"],
        [11, "plan_only"],
        [12, "sale_and_plan"],
        [13, "sale_and_plan"],
        [14, "sale_and_plan"],
    ]);
    expect(base.messageText.startsWith("ÖRNEK\nArıza bildirimi\n")).toBe(true);
    expect(base.messageText).toContain("Kayıp güç: 10 MW");
    expect(base.messageText).toContain("Başlangıç: 30 Aralık 2026 10:05");
    expect(base.messageText).toContain("Beklenen dönüş: 30 Aralık 2026 14:05");
    expect(base.messageText).toContain("30 Aralık 2026 10:05 itibarıyla:");
    expect(base.messageText).toContain(
        "Satış düzeltmesi açık: 12:00–13:00 (son 11:00), 13:00–14:00 (son 12:00), 14:00–15:00 (son 13:00)",
    );
    expect(base.messageText).toContain(
        "Yalnız plan açık: 11:00–12:00 (son 10:30)",
    );
    expect(base.messageText).toContain("Kapandı: 10:00–11:00");
    // DBP not in force -> no DBP line in the message at all
    expect(base.messageText).not.toContain("DBP");

    // Fault (a) by hand: 30 Dec 11:20, fault 10:05–14:05 -> 10 & 11 shut, 12 plan-only, 13 & 14 open
    const askedLater = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            nowMin: 11 * 60 + 20,
            isExample: false,
        },
        rules2026,
    );
    expect(askedLater.askedAt).toBe(11 * 60 + 20);
    expect(askedLater.firstSaleOpen?.hour).toBe(13);
    expect(askedLater.saleLine).toBe(
        "Satışı düzeltilebilen ilk saat 13:00–14:00, son 12:00.",
    );
    expect(askedLater.affectedHours.map((h) => [h.hour, h.state])).toEqual([
        [10, "closed"],
        [11, "closed"],
        [12, "plan_only"],
        [13, "sale_and_plan"],
        [14, "sale_and_plan"],
    ]);
    expect(askedLater.messageText).toContain(
        "30 Aralık 2026 11:20 itibarıyla:",
    );
    expect(askedLater.messageText).toContain(
        "Kapandı: 10:00–11:00, 11:00–12:00",
    );
    expect(askedLater.messageText).toContain(
        "Yalnız plan açık: 12:00–13:00 (son 11:30)",
    );
    expect(askedLater.messageText).toContain(
        "Satış düzeltmesi açık: 13:00–14:00 (son 12:00), 14:00–15:00 (son 13:00)",
    );

    // Fault finished before now: start 09:00, return 10:00, now 11:20 -> all affected hours shut
    const finished = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            startMin: 9 * 60,
            returnClockMin: 10 * 60,
            nowMin: 11 * 60 + 20,
            isExample: false,
        },
        rules2027,
    );
    expect(finished.returnNextDay).toBe(false);
    expect(finished.returnLabel).toBeNull();
    expect(finished.affectedHours.map((h) => [h.hour, h.state])).toEqual([
        [9, "closed"],
    ]);
    expect(finished.firstSaleOpen).toBeNull();
    expect(finished.saleLine).toBe(
        "Bugün satışı düzeltilebilecek saat kalmadı.",
    );

    // Now before start (coming case): now 09:00, start 10:05 -> askedAt = 10:05
    const coming = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            seller: "own",
            lostMw: 30,
            startMin: 10 * 60 + 5,
            returnClockMin: 14 * 60 + 5,
            nowMin: 9 * 60,
            isExample: false,
        },
        rules2027,
    );
    expect(coming.askedAt).toBe(10 * 60 + 5);
    expect(coming.firstSaleOpen?.hour).toBe(12);
    expect(coming.headline).toBe(
        "Dâhilî Bilgi Platformu'na (DBP) girin, son 11:05.",
    );
    expect(coming.notes).toContain(
        "Açıklamadan önce işlem yapmayın; eksik üretim için elektrik almak da buna dâhil.",
    );

    // Exact boundary: minute on a gate is shut (hour 12: sale 11:00, plan 11:30)
    const hour12At = (nowMin: number) =>
        evaluateOutage(
            {
                ...DEFAULT_INPUT,
                startMin: 10 * 60,
                returnClockMin: 14 * 60,
                nowMin,
                isExample: false,
            },
            rules2027,
        ).hours.find((h) => h.hour === 12)!;
    expect(hour12At(10 * 60 + 59).state).toBe("sale_and_plan");
    expect(hour12At(11 * 60).state).toBe("plan_only");
    expect(hour12At(11 * 60 + 29).state).toBe("plan_only");
    expect(hour12At(11 * 60 + 30).state).toBe("closed");

    // Start yesterday 23:40 (-20) asked 00:30 (30), return 09:00 today (shownDay = 2026-12-31)
    const fromYesterday = evaluateOutage(
        {
            seller: "own",
            lostMw: 35,
            startMin: minuteOf("2026-12-30", 23 * 60 + 40, "2026-12-31"),
            returnClockMin: 9 * 60,
            nowMin: 30,
            isExample: false,
        },
        rulesDec31,
    );
    expect(fromYesterday.startMin).toBe(-20);
    expect(fromYesterday.startDay).toBe("2026-12-30");
    expect(fromYesterday.askedAt).toBe(30);
    expect(fromYesterday.returnNextDay).toBe(false);
    expect(fromYesterday.returnLabel).toBe("bugün");
    expect(fromYesterday.affectedHours.map((h) => [h.hour, h.state])).toEqual([
        [7, "sale_and_plan"],
        [8, "sale_and_plan"],
    ]);
    expect(fromYesterday.firstSaleOpen?.span).toBe("07:00–08:00");
    expect(fromYesterday.saleLine).toBe(
        "Satışı düzeltilebilen ilk saat 07:00–08:00, son 06:00.",
    );
    // DBP not in force on 30 Dec 2026 -> leads with 10 MW installed-capacity rule
    expect(fromYesterday.headline).toBe(
        "Kurulu gücünüz 10 MW veya üzerindeyse arızayı hemen bildirin.",
    );
    expect(fromYesterday.dbpLine).toBe(
        "EPİAŞ Dâhilî Bilgi Platformu'nda (DBP) 1 saat içinde açıklama zorunluluğu 1 Ocak 2027 günü yürürlüğe girer. Arıza o gün sürüyorsa açıklama gerekip gerekmediğine yeniden bakın.",
    );
    expect(fromYesterday.messageText).toContain(
        "Başlangıç: 30 Aralık 2026 23:40",
    );
    expect(fromYesterday.messageText).toContain(
        "Beklenen dönüş: 31 Aralık 2026 09:00",
    );
    expect(fromYesterday.messageText).toContain(
        "31 Aralık 2026 00:30 itibarıyla:",
    );
    expect(fromYesterday.messageText).not.toContain("DBP");

    // Start yesterday 31 Dec 2026 23:40 asked on 1 Jan 2027 00:30 -> still not in force on start day; no backdated deadline!
    const acrossNewYear = evaluateOutage(
        {
            seller: "own",
            lostMw: 35,
            startMin: -20,
            returnClockMin: 9 * 60,
            nowMin: 30,
            isExample: false,
        },
        rules2027,
    );
    expect(acrossNewYear.startDay).toBe("2026-12-31");
    expect(acrossNewYear.headline).toBe(
        "Kurulu gücünüz 10 MW veya üzerindeyse arızayı hemen bildirin.",
    );
    expect(acrossNewYear.dbpLine).toContain("geriye dönük süre doğmaz");
    expect(acrossNewYear.messageText).not.toContain("DBP");

    // Start yesterday 1 Jan 2027 23:40 asked on 2 Jan 2027 00:30 -> DBP in force, deadline 00:40 on shown day (not passed yet)
    const jan2Open = evaluateOutage(
        {
            seller: "own",
            lostMw: 35,
            startMin: -20,
            returnClockMin: 9 * 60,
            nowMin: 30,
            isExample: false,
        },
        rulesJan02,
    );
    expect(jan2Open.headline).toBe(
        "Dâhilî Bilgi Platformu'na (DBP) girin, son 00:40.",
    );
    expect(jan2Open.messageText).toContain("DBP girişi: son 2 Ocak 2027 00:40");

    // Same fault at 00:40 (exact deadline minute -> passed!)
    const jan2Passed = evaluateOutage(
        {
            seller: "own",
            lostMw: 35,
            startMin: -20,
            returnClockMin: 9 * 60,
            nowMin: 40,
            isExample: false,
        },
        rulesJan02,
    );
    expect(jan2Passed.headline).toBe(
        "Dâhilî Bilgi Platformu'na (DBP) hemen girin.",
    );
    expect(jan2Passed.dbpLine).toBe(
        "Son saat 00:40 geçti. Kayıp MW, başlangıç, beklenen dönüş ve neden; değişiklikleri gecikmeden güncelleyin. Gece ve tatilde de geçerli.",
    );
    expect(jan2Passed.messageText).toContain(
        "DBP girişi: son saat 2 Ocak 2027 00:40 geçti",
    );

    // Start yesterday 22:30 -> deadline 23:30 (dün) on shown day
    const yesterdayDeadline = evaluateOutage(
        {
            seller: "own",
            lostMw: 35,
            startMin: -90,
            returnClockMin: 9 * 60,
            nowMin: 30,
            isExample: false,
        },
        rulesJan02,
    );
    expect(yesterdayDeadline.headline).toBe(
        "Dâhilî Bilgi Platformu'na (DBP) hemen girin.",
    );
    expect(yesterdayDeadline.dbpLine).toContain("Son saat 23:30 (dün) geçti.");
    // Deadline is on the start day (1 Jan 2027) -> message omits date on DBP time
    expect(yesterdayDeadline.messageText).toContain(
        "DBP girişi: son saat 23:30 geçti",
    );

    // DBP passed on 1 Jan 2027 for aggregator >= 30, aggregator < 30, own < 30 (YEK-G)
    const agg30Passed = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            lostMw: 30,
            nowMin: 11 * 60 + 5,
            isExample: false,
        },
        rules2027,
    );
    expect(agg30Passed.dbpLine).toBe(
        "Dâhilî Bilgi Platformu (DBP) açıklamasını toplayıcı yapar; son saat 11:05 geçti.",
    );
    expect(agg30Passed.notes).toEqual([
        "Santraliniz iletime bağlıysa zorunlu kaybı TEİAŞ'a siz bildirin; lisanssızsa üretim planını (KGÜP) ve kullanılabilir gücü (EAK) de siz verirsiniz.",
    ]);
    expect(agg30Passed.messageText).toContain("DBP: son saat 11:05 geçti");

    const aggSubPassed = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            lostMw: 10,
            nowMin: 11 * 60 + 20,
            isExample: false,
        },
        rules2027,
    );
    expect(aggSubPassed.dbpLine).toBe(
        "Portföydeki kayıp 50 MW'a ulaşırsa, santral yenilenebilir enerji kaynak garantisi (YEK-G) kapsamındaysa veya olay fiyatı etkileyebilecekse Dâhilî Bilgi Platformu'nda (DBP) toplayıcı açıklar; son saat 11:05 geçti.",
    );

    const ownSubOpen = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            seller: "own",
            lostMw: 29.9,
            nowMin: 10 * 60 + 30,
            isExample: false,
        },
        rules2027,
    );
    expect(ownSubOpen.headline).toBe("DBP gerekip gerekmediğini kontrol edin.");
    expect(ownSubOpen.dbpLine).toBe(
        "Tesis kaybı 30 MW eşiğinin altında. Portföy kaybı 50 MW'a ulaşıyorsa, olay fiyatı önemli ölçüde etkileyebilecek dâhilî bilgiyse veya santral yenilenebilir enerji kaynak garantisi (YEK-G) kapsamındaysa açıklayın; son 11:05.",
    );
    expect(ownSubOpen.notes).toContain(
        "Açıklama gerekiyorsa önce açıklayın, sonra işlem yapın; eksik üretim için elektrik almak da buna dâhil.",
    );
    expect(ownSubOpen.notes).toContain(
        "İletime bağlıysanız zorunlu kaybı tahmini süresiyle TEİAŞ'a bildirin; dengeleme birimiyseniz önce MYTM ile görüşüp PYS'ye girin.",
    );

    const ownSubPassed = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            seller: "own",
            lostMw: 29.9,
            nowMin: 11 * 60 + 5,
            isExample: false,
        },
        rules2027,
    );
    expect(ownSubPassed.dbpLine).toBe(
        "Tesis kaybı 30 MW eşiğinin altında. Portföy kaybı 50 MW'a ulaşıyorsa, olay fiyatı önemli ölçüde etkileyebilecek dâhilî bilgiyse veya santral yenilenebilir enerji kaynak garantisi (YEK-G) kapsamındaysa açıklayın; son saat 11:05 geçti.",
    );

    // Incumbent supplier (unlicensed) suppresses market gates, DBP and tomorrow trading
    const supplierEval = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            seller: "supplier",
            lostMw: 5,
            isExample: false,
        },
        rules2027,
    );
    expect(supplierEval.headline).toBe("Görevli tedarik şirketinize bildirin.");
    expect(supplierEval.saleLine).toBeNull();
    expect(supplierEval.tomorrowLine).toBeNull();
    expect(supplierEval.assumptionLine).toBeNull();
    expect(supplierEval.shareTitle).toBe(
        "Arıza bildirimi — görevli tedarik şirketi",
    );
    expect(supplierEval.messageText).not.toMatch(/DBP|GİP|KGÜP|Satış/);
    expect(supplierEval.messageText).toContain("Kayıp güç: 5 MW");

    // Start today 23:40, return 09:00 tomorrow -> tomorrow sun only, no today sun
    const tonightToTomorrow = evaluateOutage(
        {
            seller: "own",
            lostMw: 35,
            startMin: 23 * 60 + 40,
            returnClockMin: 9 * 60,
            nowMin: 23 * 60 + 40,
            isExample: false,
        },
        rules2027,
    );
    expect(tonightToTomorrow.returnNextDay).toBe(true);
    expect(tonightToTomorrow.returnLabel).toBe("yarın");
    expect(tonightToTomorrow.affectedHours).toHaveLength(0);
    expect(tonightToTomorrow.hasTomorrowSun).toBe(true);
    expect(tonightToTomorrow.saleLine).toBeNull();
    expect(tonightToTomorrow.headline).toBe(
        "Dâhilî Bilgi Platformu'na (DBP) girin, son 00:40 (yarın).",
    );
    expect(tonightToTomorrow.tomorrowLine).toBe(
        "Arıza yarına sarkıyor: yarının teklifi ve ilk planı kapandı; yarının satışını GİP'te, planını KGÜP'te güncelleyin.",
    );
    expect(tonightToTomorrow.messageText).toContain(
        "DBP girişi: son 2 Ocak 2027 00:40",
    );
    expect(tonightToTomorrow.messageText).not.toContain(
        "Bu saatlerde güneş yok",
    );

    // Tomorrow-line regimes by askedAt, including 2027 dayAheadMaxDelay (12:30–14:15) vs 2026 (no delay)
    const tomorrowAt = (nowMin: number, rules = rules2027) =>
        evaluateOutage(
            {
                ...DEFAULT_INPUT,
                startMin: 10 * 60,
                returnClockMin: 9 * 60,
                nowMin,
                isExample: false,
            },
            rules,
        ).tomorrowLine;

    expect(tomorrowAt(12 * 60 + 29)).toBe(
        "Arıza yarına sarkıyor: yarının teklifini (son 12:30), EAK ve KGÜP'ünü (son 15:30) kalan güce göre verin.",
    );
    expect(tomorrowAt(12 * 60 + 30, rules2027)).toBe(
        "Arıza yarına sarkıyor: teklif kapanışı ertelendiyse (en geç 14:15) yarının teklifini, her durumda EAK ve KGÜP'ünü (son 15:30) kalan güce göre verin.",
    );
    expect(tomorrowAt(14 * 60 + 14, rules2027)).toContain("en geç 14:15");
    expect(tomorrowAt(14 * 60 + 15, rules2027)).toBe(
        "Arıza yarına sarkıyor: yarının teklifi kapandı; EAK ve KGÜP'ü kalan güce göre verin (son 15:30), satışı GİP açılınca (18:00) düzeltin.",
    );
    // In 2026 dayAheadMaxDelay does not apply: 12:30 immediately says offers closed
    expect(tomorrowAt(12 * 60 + 30, rules2026)).toBe(
        "Arıza yarına sarkıyor: yarının teklifi kapandı; EAK ve KGÜP'ü kalan güce göre verin (son 15:30), satışı GİP açılınca (18:00) düzeltin.",
    );
    expect(tomorrowAt(15 * 60 + 30)).toBe(
        "Arıza yarına sarkıyor: yarının teklifi ve ilk planı kapandı; KGÜP'ü güncelleyin, satışı GİP açılınca (18:00) düzeltin.",
    );
    expect(tomorrowAt(18 * 60)).toBe(
        "Arıza yarına sarkıyor: yarının teklifi ve ilk planı kapandı; yarının satışını GİP'te, planını KGÜP'te güncelleyin.",
    );

    // Back before tomorrow's sun -> no tomorrow line
    const overnight = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            startMin: 14 * 60,
            returnClockMin: 3 * 60,
            nowMin: 14 * 60,
            isExample: false,
        },
        rules2027,
    );
    expect(overnight.returnNextDay).toBe(true);
    expect(overnight.hasTomorrowSun).toBe(false);
    expect(overnight.tomorrowLine).toBeNull();

    // Fault with no sun at all
    const nightOnly = evaluateOutage(
        {
            seller: "own",
            lostMw: 35,
            startMin: 23 * 60 + 15,
            returnClockMin: 23 * 60 + 45,
            nowMin: 23 * 60 + 15,
            isExample: false,
        },
        rules2027,
    );
    expect(nightOnly.hasTomorrowSun).toBe(false);
    expect(nightOnly.saleLine).toBe(
        "Bu saatlerde güneş yok; satış ve plan değişmez.",
    );

    // inferStartDay boundary: >12 hours after now means yesterday, <=12 hours means today
    expect(inferStartDay("2026-12-31", 30, 23 * 60 + 40)).toBe("2026-12-30");
    expect(inferStartDay("2026-12-31", 9 * 60, 10 * 60 + 5)).toBe("2026-12-31");
    expect(inferStartDay("2026-12-31", 30, 12 * 60 + 30)).toBe("2026-12-31");
    expect(inferStartDay("2026-12-31", 30, 12 * 60 + 31)).toBe("2026-12-30");

    // Rule-book gate overrides flow directly into deadlines and tomorrow line
    const custom = outageRules(
        {
            ...bundleRules,
            "plan.intradayGateBeforeDelivery": [
                {
                    ...bundleRules["plan.intradayGateBeforeDelivery"]![0],
                    validFrom: "2027-01-01",
                    value: 90,
                },
                ...bundleRules["plan.intradayGateBeforeDelivery"]!,
            ],
            "market.dayAheadOfferClose": [
                {
                    ...bundleRules["market.dayAheadOfferClose"]![0],
                    validFrom: "2027-01-01",
                    value: 14 * 60 + 15,
                },
                ...bundleRules["market.dayAheadOfferClose"]!,
            ],
        },
        "2027-01-01",
    )!;
    const customEval = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            returnClockMin: 9 * 60,
            nowMin: 10 * 60 + 5,
            isExample: false,
        },
        custom,
    );
    expect(
        clock(customEval.hours.find((h) => h.hour === 12)!.saleLimitMin),
    ).toBe("10:30");
    expect(customEval.assumptionLine).toBe(
        "TEİAŞ talimatı veya kısıt listesi planı daha erken kilitleyebilir.",
    );
    expect(customEval.tomorrowLine).toContain("son 14:15");
});

test("only aggregator messages that name EAK or KGÜP end with the filing clarification", () => {
    const clarification =
        "EAK ve KGÜP'ü biz veriyorsak onları biz güncelleriz.";
    const overnight = {
        ...DEFAULT_INPUT,
        startMin: 10 * 60,
        returnClockMin: 9 * 60,
        nowMin: 11 * 60,
        isExample: false,
    };
    const both = evaluateOutage(overnight, rules2026).messageText;
    expect(both).toContain("EAK ve KGÜP'ünü (son 15:30)");
    expect(both.split("\n").at(-1)).toBe(clarification);

    const planOnly = evaluateOutage(
        { ...overnight, nowMin: 16 * 60 },
        rules2026,
    ).messageText;
    expect(planOnly).toContain("KGÜP'ü güncelleyin");
    expect(planOnly.split("\n").at(-1)).toBe(clarification);

    const own = evaluateOutage(
        { ...overnight, seller: "own" },
        rules2026,
    ).messageText;
    expect(own).toContain("EAK ve KGÜP'ünü (son 15:30)");
    expect(own).not.toContain(clarification);
    expect(evaluateOutage(DEFAULT_INPUT, rules2026).messageText).not.toContain(
        clarification,
    );
});

test("MW parser validates decimal comma/point, bounds, and shared unclear-dot message", () => {
    expect(readLossMw("10")).toEqual({ value: 10 });
    expect(readLossMw("12,5")).toEqual({ value: 12.5 });
    expect(readLossMw("12.5")).toEqual({ value: 12.5 });
    expect(readLossMw("5000")).toEqual({ value: 5000 });
    expect(readLossMw("")).toEqual({ problem: "missing" });
    expect(readLossMw("abc")).toEqual({ problem: "notANumber" });
    expect(readLossMw("2.500")).toEqual({ problem: "dotUnclear" });
    expect(readLossMw("0")).toEqual({ problem: "nonPositive" });
    expect(readLossMw("-5")).toEqual({ problem: "nonPositive" });
    expect(readLossMw("5000,1")).toEqual({ problem: "tooLarge" });
    expect(MW_PROBLEMS.dotUnclear).toBe(dotUnclearText);
});

test("24h clock parser accepts colon, dot, compact digits, and single hour; rejects invalid times", () => {
    expect(parseClock("10:05")).toBe(10 * 60 + 5);
    expect(parseClock("10.05")).toBe(10 * 60 + 5);
    expect(parseClock("1005")).toBe(10 * 60 + 5);
    expect(parseClock("905")).toBe(9 * 60 + 5);
    expect(parseClock("9")).toBe(9 * 60);
    expect(parseClock("09")).toBe(9 * 60);
    expect(parseClock("0")).toBe(0);
    expect(parseClock("9:05")).toBe(9 * 60 + 5);
    expect(parseClock("9.05")).toBe(9 * 60 + 5);
    expect(parseClock("2359")).toBe(23 * 60 + 59);
    expect(parseClock(" 14.30 ")).toBe(14 * 60 + 30);

    expect(parseClock("")).toBeNull();
    expect(parseClock("   ")).toBeNull();
    expect(parseClock("abc")).toBeNull();
    expect(parseClock("24")).toBeNull();
    expect(parseClock("24:00")).toBeNull();
    expect(parseClock("10:60")).toBeNull();
    expect(parseClock("1060")).toBeNull();
    expect(parseClock("960")).toBeNull();
    expect(parseClock("10:5")).toBeNull();
    expect(parseClock("10:05 AM")).toBeNull();
    expect(parseClock("12345")).toBeNull();
    expect(parseClock("-9")).toBeNull();
});

test("outage route has valid redirects, sitemap, metadata, copy, and SSR parity without JS", async ({
    browser,
    baseURL,
    request,
}) => {
    const noSlash = await request.get("/tr/hesapla/ariza", {
        maxRedirects: 0,
    });
    expect(noSlash.status()).toBe(308);
    expect(new URL(noSlash.headers().location!, "http://x").pathname).toBe(
        outageRipplePath,
    );

    const switchEn = await request.get(`${outageRipplePath}?language=en`, {
        maxRedirects: 0,
    });
    expect(switchEn.status()).toBe(307);
    expect(new URL(switchEn.headers().location!, "http://x").pathname).toBe(
        "/",
    );

    const sitemap = await (await request.get("/sitemap.xml")).text();
    const entry = sitemap
        .split("<url>")
        .find((block) =>
            block.includes(
                `<loc>https://pyracast.app${outageRipplePath}</loc>`,
            ),
        );
    expect(entry).toContain(`<lastmod>${outageRippleUpdated}</lastmod>`);

    const context = await browser.newContext({
        baseURL,
        javaScriptEnabled: false,
        viewport: { width: 390, height: 844 },
    });
    try {
        const page = await context.newPage();
        const response = await page.goto(outageRipplePath);
        expect(response?.status()).toBe(200);
        expect(response?.headers()["x-robots-tag"]).toBeUndefined();
        expect(response?.headers()["content-security-policy"]).toContain(
            "style-src-elem 'self'",
        );
        const body = await response!.text();
        expect(gzipBytes(body)).toBeLessThanOrEqual(
            budget.instruments.htmlGzip,
        );

        await expect(page).toHaveTitle(`${outageRippleTitle} | Pyracast`);
        await expect(page.locator("html")).toHaveAttribute("lang", "tr");
        await expect(page.locator('link[rel="canonical"]')).toHaveAttribute(
            "href",
            `https://pyracast.app${outageRipplePath}`,
        );
        await expect(page.locator('meta[name="description"]')).toHaveAttribute(
            "content",
            outageRippleDescription,
        );
        await expect(page.locator("main h1")).toHaveText(
            "Arıza oldu. Kime, kaça kadar?",
        );

        await expect(
            page.getByRole("status", { name: "Bildirim kararı" }),
        ).toHaveText("Toplayıcınıza hemen bildirin.");
        await expect(page.locator("#yanit")).toContainText(
            "Santraliniz iletime bağlıysa zorunlu kaybı TEİAŞ'a siz bildirin; lisanssızsa üretim planını (KGÜP) ve kullanılabilir gücü (EAK) de siz verirsiniz.",
        );
        await expect(page.locator("#ariza-etkisi")).toContainText(
            "Sizin hesabınız",
        );

        // Rules bullets: TEİAŞ for all, unlicensed plant bullet (with aggregator/OSB/transmission exceptions), YEK-G bullet
        const rulesSection = page.locator("#dbp-ve-kapilar");
        await expect(rulesSection).toContainText(
            "Santral iletime bağlıysa, satışı kim yaparsa yapsın, zorunlu kaybı TEİAŞ'a da bildirin.",
        );
        await expect(rulesSection).toContainText(
            "Lisanssız santral: Dağıtıma bağlıysanız ilk on yılda satışı görevli tedarik şirketi yapar ve KGÜP/EAK'yi toplu bildirir; arızayı ona iletin. On yıl sonrası uygun tesisler toplayıcıyla çalışabilir (OSB mülkiyetindeki lisanssız tesisler hariç). İletime bağlıysanız zorunlu kaybı TEİAŞ'a bildirir, üretim planını (KGÜP) ve kullanılabilir gücü (EAK) de siz verirsiniz.",
        );
        await expect(rulesSection).toContainText(
            "Yenilenebilir enerji kaynak garantisi (YEK-G) kapsamındaki tesiste MW eşiği aranmaz.",
        );

        // Accessible table exists in SSR without JS
        const table = page.locator("#ariza-etkisi table");
        await expect(table).toBeAttached();
        await expect(table).toContainText("Saat");

        // Related KGÜP description
        await expect(
            page.locator('#ilgili-rehberler a[href="/tr/rehber/kgup/"]'),
        ).toContainText("Şu anda hangi saatin satışı ve planı açık, görün.");

        const jsonLd = await page
            .locator('script[type="application/ld+json"]')
            .textContent();
        const graph = JSON.parse(jsonLd || "{}")["@graph"] as {
            "@type": string;
        }[];
        expect(graph.some((n) => n["@type"] === "TechArticle")).toBe(true);
        expect(graph.some((n) => n["@type"] === "WebApplication")).toBe(true);
        expect(graph.some((n) => n["@type"] === "BreadcrumbList")).toBe(true);
    } finally {
        await context.close();
    }
});

test("interactive desktop flow: inputs, seller choice, validation, drag handles, SR table, copy and fallback", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2027-01-01T07:10:00Z") }); // 2027-01-01 10:10 Istanbul
    await page.addInitScript(() => {
        const list: string[] = [];
        (window as unknown as { __csp: string[] }).__csp = list;
        document.addEventListener("securitypolicyviolation", (event) => {
            list.push(`${event.violatedDirective}:${event.blockedURI}`);
        });
        let copied = "";
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: {
                writeText: (text: string) => {
                    copied = text;
                    return Promise.resolve();
                },
                readCopied: () => copied,
            },
        });
    });

    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(outageRipplePath);

    const mwInput = page.getByLabel("Kayıp güç");
    const daySelect = page.getByLabel("Başlangıç günü");
    const startInput = page.getByLabel("Başladı");
    const returnInput = page.getByLabel("Dönecek");
    const headline = page.getByRole("status", { name: "Bildirim kararı" });

    // Initial default state: live Istanbul minute (10:10 -> 14:10) with inline Örnek button
    await expect(page.locator("#ariza-etkisi")).toContainText(
        "Sizin hesabınız · 10:10 itibarıyla",
    );
    await expect(startInput).toHaveValue("10:10");
    await expect(returnInput).toHaveValue("14:10");
    await expect(headline).toHaveText("Toplayıcınıza hemen bildirin.");
    const messageDetails = page.locator("#ariza-etkisi details");
    await expect(messageDetails).toHaveAttribute("open", "");
    await expect(messageDetails.locator("pre")).not.toContainText("ÖRNEK");
    await expect(messageDetails.locator("button")).toHaveCount(0);

    // Clicking Örnek loads 10:05–14:05 sample and stays labelled
    await page.getByRole("button", { name: "Örnek", exact: true }).click();
    await expect(startInput).toHaveValue("10:05");
    await expect(returnInput).toHaveValue("14:05");
    await expect(messageDetails.locator("pre")).toContainText("ÖRNEK");

    const copyButton = page
        .locator("#yanit")
        .getByRole("button", { name: "Mesajı kopyala" });
    await expect(copyButton).toBeVisible();

    // Time inputs normalize on blur, arrow steps 5 min, invalid disables action
    await startInput.fill("9");
    await startInput.blur();
    await expect(startInput).toHaveValue("09:00");

    await startInput.fill("905");
    await startInput.blur();
    await expect(startInput).toHaveValue("09:05");

    await startInput.fill("10.05");
    await startInput.blur();
    await expect(startInput).toHaveValue("10:05");

    await startInput.focus();
    await startInput.press("ArrowUp");
    await expect(startInput).toHaveValue("10:10");
    await startInput.press("ArrowDown");
    await expect(startInput).toHaveValue("10:05");

    await startInput.fill("25:99");
    await startInput.blur();
    await expect(startInput).toHaveAttribute("aria-invalid", "true");
    await expect(page.locator("#ariza-etkisi")).toContainText(TIME_PROBLEM);
    await expect(copyButton).toBeDisabled();

    await startInput.fill("1005");
    await startInput.blur();
    await expect(startInput).toHaveAttribute("aria-invalid", "false");
    await expect(startInput).toHaveValue("10:05");

    // Validation: 0, unclear dot, >5000
    await mwInput.fill("0");
    await expect(mwInput).toHaveAttribute("aria-invalid", "true");
    await expect(page.locator("#ariza-etkisi")).toContainText(
        MW_PROBLEMS.nonPositive,
    );
    await expect(copyButton).toBeDisabled();

    await mwInput.fill("2.500");
    await expect(page.locator("#ariza-etkisi")).toContainText(
        MW_PROBLEMS.dotUnclear,
    );

    await mwInput.fill("5001");
    await expect(page.locator("#ariza-etkisi")).toContainText(
        MW_PROBLEMS.tooLarge,
    );

    // Valid decimal comma >= 30 MW switches to Sizin hesabınız · 10:10 itibarıyla
    await mwInput.fill("35,5");
    await expect(mwInput).toHaveAttribute("aria-invalid", "false");
    await expect(page.locator("#ariza-etkisi")).toContainText(
        "Sizin hesabınız · 10:10 itibarıyla",
    );
    await expect(messageDetails.locator("pre")).not.toContainText("ÖRNEK");
    await expect(messageDetails.locator("pre")).toContainText("35,5 MW");

    // Switch seller to Kendimiz on 2027-01-01 -> DBP line + own notes
    await page.getByRole("button", { name: "Kendimiz" }).click();
    await expect(headline).toHaveText(
        "Dâhilî Bilgi Platformu'na (DBP) girin, son 11:05.",
    );
    await expect(page.locator("#yanit")).toContainText("TEİAŞ'a bildirin");
    await expect(messageDetails.locator("pre")).toContainText("Arıza bilgisi");
    await expect(messageDetails.locator("pre")).toContainText(
        "DBP girişi: son 11:05; satış açıklamadan sonra düzeltilir",
    );

    // Return before start -> "yarın" label + tomorrow line
    await returnInput.fill("09:00");
    await expect(page.locator("#ariza-etkisi")).toContainText("yarın");
    await expect(page.locator("#ariza-etkisi")).not.toContainText("ertesi gün");
    await expect(page.locator("#yanit")).toContainText("Arıza yarına sarkıyor");

    // Late start 23:40 today, return 09:00 tomorrow -> SR table tells reader about tomorrow
    await daySelect.selectOption("2027-01-01");
    await startInput.fill("23:40");
    await returnInput.fill("09:00");
    await expect(page.locator("#ariza-etkisi table")).toContainText(
        "Bugün güneşli saat kalmadı; yarın için yukarıdaki satıra bakın.",
    );
    await expect(page.locator("#yanit")).not.toContainText(
        "satış ve plan değişmez",
    );

    // Dragging start handle sets start day back to today
    await daySelect.selectOption("2026-12-31");
    await expect(daySelect).toHaveValue("2026-12-31");
    const startSlider = page.getByRole("slider", { name: "Arıza başlangıcı" });
    await startSlider.focus();
    await startSlider.press("ArrowRight");
    await expect(daySelect).toHaveValue("2027-01-01");

    // "Şimdi" also resets start day to today and sets 10:10
    await daySelect.selectOption("2026-12-31");
    await page.getByRole("button", { name: "Şimdi" }).click();
    await expect(daySelect).toHaveValue("2027-01-01");
    await expect(startInput).toHaveValue("10:10");

    // Copy button + clipboard failure fallback
    await copyButton.click();
    const copyStatus = page.getByRole("status", { name: "Kopyalama durumu" });
    await expect(copyStatus).toHaveText("Mesaj kopyalandı.");
    const copiedText = await page.evaluate(() =>
        (
            navigator.clipboard as unknown as { readCopied: () => string }
        ).readCopied(),
    );
    expect(copiedText).toContain("35,5 MW");

    await page.evaluate(() => {
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: {
                writeText: () => Promise.reject(new Error("denied")),
            },
        });
    });
    await copyButton.click();
    await expect(copyStatus).toHaveText(
        "Kopyalanamadı. Metni seçip kopyalayın.",
    );
    await expect(
        page.getByRole("textbox", { name: "Kopyalanacak arıza mesajı" }),
    ).toBeVisible();

    const csp = await page.evaluate(
        () => (window as unknown as { __csp: string[] }).__csp,
    );
    expect(csp).toEqual([]);
    expect(await accessibilityViolations(page)).toEqual([]);
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
});

test.describe("fixed-clock regression: gates judged at askedAt, yesterday start day, midnight rollover, and live minute tick", () => {
    test("fault (a): at 11:20 on 30 Dec with fault 10:05–14:05, 12:00–13:00 is plan-only and 13:00–14:00 is first open sale", async ({
        page,
    }) => {
        await page.clock.install({ time: new Date("2026-12-30T08:20:00Z") });
        await page.setViewportSize({ width: 1440, height: 900 });
        await page.goto(outageRipplePath);

        // Load Örnek (10:05–14:05): asked at 10:05 until edited
        await page.getByRole("button", { name: "Örnek", exact: true }).click();
        await expect(page.locator("#yanit")).toContainText(
            "Satışı düzeltilebilen ilk saat 12:00–13:00, son 11:00.",
        );

        // Switching seller while in Örnek keeps sample labelled
        await page.getByRole("button", { name: "Kendimiz" }).click();
        await expect(page.locator("#ariza-etkisi details pre")).toContainText(
            "ÖRNEK",
        );
        await page.getByRole("button", { name: "Toplayıcı" }).click();
        await expect(page.locator("#ariza-etkisi details pre")).toContainText(
            "ÖRNEK",
        );

        // Editing MW switches to reader's own case at 11:20 (keeping 10:05–14:05)
        const mw = page.getByLabel("Kayıp güç");
        await mw.fill("");
        await mw.fill("10");

        await expect(page.locator("#ariza-etkisi")).toContainText(
            "Sizin hesabınız · 11:20 itibarıyla",
        );
        await expect(page.locator("#yanit")).toContainText(
            "Satışı düzeltilebilen ilk saat 13:00–14:00, son 12:00.",
        );
        const message = page.locator("#ariza-etkisi details pre");
        await expect(message).toContainText("30 Aralık 2026 11:20 itibarıyla:");
        await expect(message).toContainText(
            "Satış düzeltmesi açık: 13:00–14:00 (son 12:00), 14:00–15:00 (son 13:00)",
        );
        await expect(message).toContainText(
            "Yalnız plan açık: 12:00–13:00 (son 11:30)",
        );
        await expect(message).toContainText(
            "Kapandı: 10:00–11:00, 11:00–12:00",
        );
    });

    test("fault (b): at 00:30 on 31 Dec, fault 23:40 is dated 30 Dec (dün) and yesterday can be chosen", async ({
        page,
    }) => {
        await page.clock.install({ time: new Date("2026-12-30T21:30:00Z") });
        await page.setViewportSize({ width: 1440, height: 900 });
        await page.goto(outageRipplePath);

        const daySelect = page.getByLabel("Başlangıç günü");
        await expect(daySelect).toBeVisible();

        await page.getByLabel("Başladı").fill("23:40");
        await page.getByLabel("Dönecek").fill("09:00");

        await expect(daySelect).toHaveValue("2026-12-30");
        await expect(daySelect.locator("option:checked")).toHaveText("dün");
        await expect(page.locator("#ariza-etkisi")).toContainText("bugün");

        const message = page.locator("#ariza-etkisi details pre");
        await expect(message).toContainText("Başlangıç: 30 Aralık 2026 23:40");
        await expect(message).toContainText(
            "Beklenen dönüş: 31 Aralık 2026 09:00",
        );
        await expect(message).toContainText("31 Aralık 2026 00:30 itibarıyla:");

        // Reader can override start day explicitly to today and subsequent time edits keep it
        await daySelect.selectOption("2026-12-31");
        await page.getByLabel("Başladı").fill("23:45");
        await expect(daySelect).toHaveValue("2026-12-31");
        await expect(message).toContainText("Başlangıç: 31 Aralık 2026 23:45");
        await expect(message).toContainText(
            "Beklenen dönüş: 1 Ocak 2027 09:00",
        );
    });

    test("correcting an inferred past start clock keeps the start and return dates", async ({
        page,
    }) => {
        await page.clock.install({ time: new Date("2026-12-31T08:40:00Z") });
        await page.setViewportSize({ width: 1440, height: 900 });
        await page.goto(outageRipplePath);

        const daySelect = page.getByLabel("Başlangıç günü");
        const start = page.getByLabel("Başladı");
        const message = page.locator("#ariza-etkisi details pre");
        await page.getByRole("button", { name: "Örnek", exact: true }).click();
        await start.fill("23:50");
        await expect(daySelect).toHaveValue("2026-12-30");
        await expect(message).toContainText("Başlangıç: 30 Aralık 2026 23:50");
        await expect(message).toContainText(
            "Beklenen dönüş: 31 Aralık 2026 14:05",
        );

        await start.fill("23:35");
        await expect(daySelect).toHaveValue("2026-12-30");
        await expect(message).toContainText("Başlangıç: 30 Aralık 2026 23:35");
        await expect(message).toContainText(
            "Beklenen dönüş: 31 Aralık 2026 14:05",
        );

        await daySelect.selectOption("2026-12-31");
        await expect(message).toContainText("Başlangıç: 31 Aralık 2026 23:35");
        await expect(message).toContainText(
            "Beklenen dönüş: 1 Ocak 2027 14:05",
        );

        await page.clock.setSystemTime(new Date("2026-12-31T06:00:00Z"));
        await page.reload();
        await start.fill("");
        await start.pressSequentially("230");
        await start.blur();
        await expect(message).toContainText("Başlangıç: 31 Aralık 2026 02:30");

        await start.fill("23");
        await start.press("Enter");
        await expect(message).toContainText("Başlangıç: 30 Aralık 2026 23:00");
    });

    for (const field of ["Başladı", "Dönecek"]) {
        test(`partial ${field} keeps the previous message stale until completion, Enter or blur`, async ({
            page,
        }) => {
            await page.clock.setFixedTime(new Date("2026-12-31T06:00:00Z"));
            await page.goto(outageRipplePath);
            const input = page.getByLabel(field);
            const answer = page.locator("#yanit");
            const message = page.locator("#ariza-etkisi details pre");
            const copy = page.getByRole("button", { name: "Mesajı kopyala" });
            await expect(input).toBeEditable();
            const before = await message.innerText();
            await input.selectText();
            for (const digit of "123") {
                await input.pressSequentially(digit);
                await expect(answer).toHaveAttribute("data-stale", "true");
                await expect(message.locator("..")).toHaveAttribute(
                    "data-stale",
                    "true",
                );
                await expect(message).toHaveText(before);
                await expect(copy).toBeDisabled();
            }
            await expect(input).toHaveValue("123");
            await input.pressSequentially("4");
            await expect(message).toContainText("12:34");
            await expect(copy).toBeEnabled();
            for (const [raw, key, value] of [
                ["9", "Enter", "09:00"],
                ["14", "Tab", "14:00"],
                ["930", "Enter", "09:30"],
                ["9.35", "Tab", "09:35"],
            ] as const) {
                await input.selectText();
                await input.pressSequentially(raw);
                await expect(input).toHaveValue(raw);
                await expect(copy).toBeDisabled();
                await input.press(key);
                await expect(input).toHaveValue(value);
                await expect(message).toContainText(value);
                await expect(copy).toBeEnabled();
            }
            for (const raw of ["9:12", "10.23", "11:34"]) {
                await input.selectText();
                await input.pressSequentially(raw);
                await expect(message).toContainText(
                    raw.replace(".", ":").padStart(5, "0"),
                );
                await expect(copy).toBeEnabled();
            }
            await input.selectText();
            await input.pressSequentially("14");
            await copy.click({ force: true });
            await expect(input).toHaveValue("14:00");
            await expect(
                page.getByRole("status", { name: "Kopyalama durumu" }),
            ).toHaveAttribute("data-copy-state", "idle");
        });
    }

    for (const repair of [
        "equal",
        "Enter",
        "blur",
        "same digit",
        "later clock",
    ] as const) {
        test(`retained return must be later than start: ${repair}`, async ({
            page,
        }) => {
            await page.clock.install({
                time: new Date("2026-12-30T05:30:00Z"),
            });
            await page.goto(outageRipplePath);
            const start = page.getByLabel("Başladı");
            const end = page.getByLabel("Dönecek");
            const message = page.locator("#ariza-etkisi details pre");
            const copy = page.getByRole("button", { name: "Mesajı kopyala" });
            await start.fill("08:00");
            await end.fill("09:00");
            await expect(message).toContainText(
                "Beklenen dönüş: 30 Aralık 2026 09:00",
            );
            await page.clock.fastForward("24:00:00");
            await start.selectText();
            await start.pressSequentially(
                repair === "equal" ? "09:00" : "10:00",
            );
            await expect(end).toHaveAccessibleDescription(
                "Dönüş, başlangıçtan önce. Saatlerden birini düzeltin.",
            );
            await expect(copy).toBeDisabled();
            await expect(message.locator("..")).toHaveAttribute(
                "data-stale",
                "true",
            );
            await end.selectText();
            if (repair === "later clock") {
                await end.pressSequentially("10:30");
                await expect(message).toContainText(
                    "Beklenen dönüş: 30 Aralık 2026 10:30",
                );
            } else if (repair === "same digit") {
                await end.press("End");
                await end.press("Shift+ArrowLeft");
                await end.pressSequentially("0");
                await end.press("Tab");
            } else if (repair === "blur") {
                await end.pressSequentially("900");
                await end.blur();
            } else {
                await end.press("Enter");
            }
            if (repair !== "later clock")
                await expect(message).toContainText(
                    "Beklenen dönüş: 31 Aralık 2026 09:00",
                );
            await expect(end).toHaveAttribute("aria-invalid", "false");
            await expect(copy).toBeEnabled();
        });
    }

    test("a retained return before the corrected start blocks sharing until repaired", async ({
        page,
    }) => {
        await page.clock.install({ time: new Date("2026-12-30T05:30:00Z") });
        await page.setViewportSize({ width: 1440, height: 900 });
        await page.goto(outageRipplePath);

        const daySelect = page.getByLabel("Başlangıç günü");
        const start = page.getByLabel("Başladı");
        const end = page.getByLabel("Dönecek");
        const answer = page.locator("#yanit");
        const message = page.locator("#ariza-etkisi details pre");
        const copy = page.getByRole("button", { name: "Mesajı kopyala" });
        await daySelect.selectOption("2026-12-29");
        await daySelect.selectOption("2026-12-30");
        await start.fill("08:00");
        await end.fill("09:00");
        await expect(message).toContainText(
            "Beklenen dönüş: 30 Aralık 2026 09:00",
        );
        await expect(copy).toBeEnabled();

        await page.clock.fastForward("24:00:00");
        await expect(daySelect.locator("option:checked")).toHaveText("dün");
        await start.fill("10:00");
        await expect(message).toContainText("Başlangıç: 30 Aralık 2026 10:00");
        await expect(message).toContainText(
            "Beklenen dönüş: 30 Aralık 2026 09:00",
        );
        await expect(end).toHaveAccessibleDescription(
            "Dönüş, başlangıçtan önce. Saatlerden birini düzeltin.",
        );
        await expect(end).toHaveAttribute("aria-invalid", "true");
        await expect(answer).toHaveAttribute("data-stale", "true");
        await expect(copy).toBeDisabled();

        await end.fill("09:30");
        await expect(message).toContainText(
            "Beklenen dönüş: 31 Aralık 2026 09:30",
        );
        await expect(end).toHaveAttribute("aria-invalid", "false");
        await expect(answer).toHaveAttribute("data-stale", "false");
        await expect(copy).toBeEnabled();
    });

    test("page open across midnight keeps absolute start date and advances gates as minutes pass", async ({
        page,
    }) => {
        await page.clock.install({ time: new Date("2026-12-30T20:50:00Z") }); // 2026-12-30 23:50 Istanbul
        await page.setViewportSize({ width: 1440, height: 900 });
        await page.goto(outageRipplePath);

        const daySelect = page.getByLabel("Başlangıç günü");
        await page.getByRole("button", { name: "Şimdi" }).click();
        await page.getByLabel("Dönecek").fill("09:00");
        await expect(daySelect).toHaveValue("2026-12-30");
        await expect(daySelect.locator("option:checked")).toHaveText("bugün");
        await expect(page.locator("#ariza-etkisi")).toContainText(
            "Sizin hesabınız · 23:50 itibarıyla",
        );

        // Cross midnight into 31 Dec 00:10 -> start day stays 30 Dec and now reads "dün"
        await page.clock.fastForward("00:20:00");
        await expect(page.locator("#ariza-etkisi")).toContainText(
            "Sizin hesabınız · 00:10 itibarıyla",
        );
        await expect(page.locator("#ariza-etkisi")).toContainText(
            "Bugün, 31 Aralık 2026",
        );
        await expect(daySelect).toHaveValue("2026-12-30");
        await expect(daySelect.locator("option:checked")).toHaveText("dün");

        // The return entered for 31 Dec 09:00 stays there once it has passed.
        const message = page.locator("#ariza-etkisi details pre");
        await page.clock.fastForward("09:00:00");
        await expect(page.locator("#ariza-etkisi")).toContainText(
            "Sizin hesabınız · 09:10 itibarıyla",
        );
        await expect(message).toContainText(
            "Beklenen dönüş: 31 Aralık 2026 09:00",
        );
        await expect(message).toContainText(
            "Kapandı: 07:00–08:00, 08:00–09:00",
        );
        await expect(message).not.toContainText("yarına sarkıyor");
        // Correcting yesterday's start does not move it either.
        await page.getByLabel("Başladı").fill("23:35");
        await expect(message).toContainText("Başlangıç: 30 Aralık 2026 23:35");
        await expect(message).toContainText(
            "Beklenen dönüş: 31 Aralık 2026 09:00",
        );
        await page.getByLabel("Dönecek").fill("11:00");
        await expect(message).toContainText(
            "Beklenen dönüş: 31 Aralık 2026 11:00",
        );

        // Cross another midnight into 1 Jan 2027 -> older start date appears as extra option
        await page.clock.fastForward("24:00:00");
        await expect(daySelect).toHaveValue("2026-12-30");
        await expect(daySelect.locator("option:checked")).toHaveText(
            "30 Aralık 2026",
        );
        await expect(page.locator("#yanit")).toContainText(
            "Dönüş saati geçti; bugünün satışı ve planı değişmez.",
        );
    });

    test("live minute tick shuts 12:00–13:00 sale gate at 11:00 and flips DBP to passed at 11:05", async ({
        page,
    }) => {
        await page.clock.install({ time: new Date("2027-01-01T07:59:00Z") }); // 2027-01-01 10:59 Istanbul
        await page.setViewportSize({ width: 1440, height: 900 });
        await page.goto(outageRipplePath);

        await page.getByRole("button", { name: "Örnek", exact: true }).click();
        await page.getByLabel("Kayıp güç").fill("35");
        await page.getByRole("button", { name: "Kendimiz" }).click();

        await expect(
            page.getByRole("status", { name: "Bildirim kararı" }),
        ).toHaveText("Dâhilî Bilgi Platformu'na (DBP) girin, son 11:05.");
        await expect(page.locator("#yanit")).toContainText(
            "Satışı düzeltilebilen ilk saat 12:00–13:00, son 11:00.",
        );

        // 11:00 -> 12:00–13:00 sale gate shuts automatically
        await page.clock.fastForward("00:01:00");
        await expect(page.locator("#yanit")).toContainText(
            "Satışı düzeltilebilen ilk saat 13:00–14:00, son 12:00.",
        );

        // 11:05 -> DBP deadline passes automatically
        await page.clock.fastForward("00:05:00");
        await expect(
            page.getByRole("status", { name: "Bildirim kararı" }),
        ).toHaveText("Dâhilî Bilgi Platformu'na (DBP) hemen girin.");
        await expect(page.locator("#yanit")).toContainText(
            "Son saat 11:05 geçti.",
        );
    });
});

test.describe("phone 390x844 and 320px ergonomics, delayed share race guard, and above-the-fold answer", () => {
    test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

    test("answer and send button visible above fold; delayed rejecting share does not copy stale text after edit; zero overflow at 390 and 320", async ({
        page,
    }) => {
        await page.addInitScript(() => {
            const shared: unknown[] = [];
            (window as unknown as { __shared: unknown[] }).__shared = shared;
            let copied = "";
            let copyCalls = 0;
            Object.defineProperty(navigator, "clipboard", {
                configurable: true,
                value: {
                    writeText: (text: string) => {
                        copyCalls += 1;
                        copied = text;
                        return Promise.resolve();
                    },
                    readCopied: () => copied,
                    readCopyCalls: () => copyCalls,
                },
            });
            Object.defineProperty(navigator, "share", {
                configurable: true,
                value: (payload: unknown) => {
                    shared.push(payload);
                    return Promise.resolve();
                },
            });
            const realMatchMedia = window.matchMedia.bind(window);
            window.matchMedia = (query: string) => {
                if (query === "(pointer: coarse)") {
                    return {
                        ...realMatchMedia(query),
                        matches: true,
                        media: query,
                    };
                }
                return realMatchMedia(query);
            };
        });

        await page.goto(outageRipplePath);

        const headline = page.getByRole("status", { name: "Bildirim kararı" });
        const saleLine = page
            .locator("#yanit")
            .getByText(/Satışı düzeltilebilen ilk saat/);
        const sendBtn = page
            .locator("#yanit")
            .getByRole("button", { name: "Mesajı gönder" });
        await expect(headline).toBeVisible();
        await expect(saleLine).toBeVisible();
        await expect(sendBtn).toBeVisible();

        for (const [label, locator] of [
            ["headline", headline],
            ["saleLine", saleLine],
            ["sendBtn", sendBtn],
        ] as const) {
            const box = (await locator.boundingBox())!;
            expect(
                box.y + box.height,
                `${label} above 844px fold`,
            ).toBeLessThanOrEqual(844);
        }

        const start = page.getByLabel("Başladı");
        await start.selectText();
        await start.pressSequentially("23");
        await expect(sendBtn).toBeDisabled();
        await sendBtn.tap({ force: true });
        await expect(start).toHaveValue("23:00");
        await expect(
            page.getByRole("status", { name: "Kopyalama durumu" }),
        ).toHaveText("");

        // Tapping "Mesajı gönder" invokes Web Share with placeholder while loss MW is untouched
        await sendBtn.click();
        const shared = await page.evaluate(
            () =>
                (window as unknown as { __shared: { text: string }[] })
                    .__shared,
        );
        expect(shared).toHaveLength(1);
        expect(shared[0]!.text).toContain("Kayıp güç: [MW yazın]");
        expect(shared[0]!.text).not.toContain("Kayıp güç: 10 MW");

        // Delayed rejecting share: if reader edits before share fails, do NOT copy stale text; status stays idle
        await page.evaluate(() => {
            let rejectShare!: (reason: Error) => void;
            (
                window as unknown as { __rejectShare: (e: Error) => void }
            ).__rejectShare = (e: Error) => rejectShare(e);
            Object.defineProperty(navigator, "share", {
                configurable: true,
                value: () =>
                    new Promise<void>((_, reject) => {
                        rejectShare = reject;
                    }),
            });
        });
        await sendBtn.click();
        await page.getByLabel("Kayıp güç").fill("42");
        await page.evaluate(() => {
            (
                window as unknown as { __rejectShare: (e: Error) => void }
            ).__rejectShare(new Error("share failed"));
        });
        const copyStatus = page.getByRole("status", {
            name: "Kopyalama durumu",
        });
        await expect(copyStatus).toHaveAttribute("data-copy-state", "idle");
        await expect(copyStatus).toHaveText("");
        const callsAfterStaleReject = await page.evaluate(() =>
            (
                navigator.clipboard as unknown as {
                    readCopyCalls: () => number;
                }
            ).readCopyCalls(),
        );
        expect(callsAfterStaleReject).toBe(0);

        // When nothing changed before share rejects, it falls back to copying current text
        await sendBtn.click();
        await page.evaluate(() => {
            (
                window as unknown as { __rejectShare: (e: Error) => void }
            ).__rejectShare(new Error("share failed"));
        });
        await expect(copyStatus).toHaveText("Mesaj kopyalandı.");
        const fallbackCopied = await page.evaluate(() =>
            (
                navigator.clipboard as unknown as { readCopied: () => string }
            ).readCopied(),
        );
        expect(fallbackCopied).toContain("42 MW");

        // On phone, message details starts closed and opens on tap
        const details = page.locator("#ariza-etkisi details");
        await expect(details).not.toHaveAttribute("open", "");
        await details.locator("summary").click();
        await expect(details).toHaveAttribute("open", "");
        await expect(details.locator("pre")).toContainText("Arıza bildirimi");
        await expect(details.locator("button")).toHaveCount(0);

        // All interactive buttons and select inside the stage meet >= 44px height
        const minControlHeight = await page.evaluate(() => {
            const controls = [
                ...document.querySelectorAll(
                    "#ariza-etkisi button, #ariza-etkisi select",
                ),
            ];
            return Math.min(
                ...controls.map((b) => b.getBoundingClientRect().height),
            );
        });
        expect(minControlHeight).toBeGreaterThanOrEqual(44);

        // Zero overflow at 390 and 320, zero axe violations at 390
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
        expect(await accessibilityViolations(page)).toEqual([]);

        await page.setViewportSize({ width: 320, height: 844 });
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
    });
});

test("outage tool opens on live Istanbul clock, supports incumbent supplier, pre-2027 self-seller lead, and sample reset", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-12-30T12:53:00Z") }); // 15:53 TRT
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(outageRipplePath);

    // Opens on actual Istanbul minute (15:53 -> 19:53), not stale 10:05 Örnek
    await expect(page.getByLabel("Başladı")).toHaveValue("15:53");
    await expect(page.getByLabel("Dönecek")).toHaveValue("19:53");
    await expect(page.locator("#yanit")).toContainText(
        "Satışı düzeltilebilen ilk saat 17:00–18:00, son 16:00.",
    );

    // Send/copy button stays within 844 px at 390 px in daytime case for all three sellers
    const copyBtn = page.getByRole("button", {
        name: /Mesajı (kopyala|gönder)/,
    });
    for (const sellerName of [
        "Toplayıcı",
        "Kendimiz",
        "Görevli tedarik şirketi (lisanssız)",
    ]) {
        await page
            .getByRole("button", { name: sellerName, exact: true })
            .click();
        const btnBox = (await copyBtn.boundingBox())!;
        expect(
            btnBox.y + btnBox.height,
            `${sellerName} send/copy button above 844px fold at 390px`,
        ).toBeLessThanOrEqual(844);
    }
    await page.getByRole("button", { name: "Toplayıcı", exact: true }).click();

    // Minute tick closes 17:00 sale gate at 16:00 while pinning start/return 15:53->19:53
    await page.clock.fastForward("00:07:00"); // 16:00 TRT
    await expect(page.getByLabel("Başladı")).toHaveValue("15:53");
    await expect(page.getByLabel("Dönecek")).toHaveValue("19:53");
    await expect(page.locator("#yanit")).toContainText(
        "Bugün satışı düzeltilebilecek saat kalmadı.",
    );

    // Pre-2027 Kendimiz leads with installed-capacity 10 MW rule, not future DBP
    await page.getByRole("button", { name: "Kendimiz" }).click();
    await expect(
        page.getByRole("status", { name: "Bildirim kararı" }),
    ).toHaveText(
        "Kurulu gücünüz 10 MW veya üzerindeyse arızayı hemen bildirin.",
    );

    // Third seller: incumbent supplier suppresses market gates, DBP and imbalance cost link
    await page
        .getByRole("button", { name: "Görevli tedarik şirketi (lisanssız)" })
        .click();
    await expect(page.locator("#yanit")).not.toContainText("GİP");
    await expect(page.locator("#yanit")).not.toContainText("DBP");
    await expect(
        page.locator('#ariza-etkisi a[href*="/enerji-dengesizligi/"]'),
    ).toHaveCount(0);
    await expect(page.locator("#ariza-etkisi table")).not.toContainText("GİP");

    // Inline Örnek loads 10:05-14:05 on request, clears stale errors, and stays labelled across sellers
    await page.getByLabel("Kayıp güç").fill("0");
    await expect(page.getByLabel("Kayıp güç")).toHaveAttribute(
        "aria-invalid",
        "true",
    );
    await page.getByRole("button", { name: "Örnek", exact: true }).click();
    await expect(page.getByLabel("Kayıp güç")).toHaveAttribute(
        "aria-invalid",
        "false",
    );
    await expect(page.getByLabel("Başladı")).toHaveValue("10:05");
    await expect(page.getByLabel("Dönecek")).toHaveValue("14:05");
    await expect(page.locator("#ariza-etkisi pre")).toContainText("ÖRNEK");

    // Şimdi resets both clocks back to current 16:00 -> 20:00
    await page.getByRole("button", { name: "Şimdi" }).click();
    await expect(page.getByLabel("Başladı")).toHaveValue("16:00");
    await expect(page.getByLabel("Dönecek")).toHaveValue("20:00");
    await expect(page.locator("#ariza-etkisi pre")).not.toContainText("ÖRNEK");

    // Dec 31 23:58 -> Jan 1 03:58: midnight rollover & no backdated DBP deadline
    await page.clock.setSystemTime(new Date("2026-12-31T20:58:00Z")); // 23:58 TRT
    await page.reload();
    await expect(page.getByLabel("Başladı")).toHaveValue("23:58");
    await expect(page.getByLabel("Dönecek")).toHaveValue("03:58");
    await expect(page.locator("#ariza-etkisi")).toContainText("yarın");
    await page.getByRole("button", { name: "Kendimiz" }).click();
    await expect(
        page.getByRole("status", { name: "Bildirim kararı" }),
    ).toHaveText(
        "Kurulu gücünüz 10 MW veya üzerindeyse arızayı hemen bildirin.",
    );
    await expect(page.locator("#yanit")).toContainText(
        "geriye dönük süre doğmaz",
    );
});

test("first MW edit after midnight preserves opened window and post-midnight Örnek uses live today", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-12-31T20:58:00Z") }); // 2026-12-31 23:58 TRT
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(outageRipplePath);

    await expect(page.getByLabel("Başladı")).toHaveValue("23:58");
    await expect(page.getByLabel("Dönecek")).toHaveValue("03:58");

    // Advance past midnight to 1 Jan 2027 00:02 and edit ONLY MW as first action
    await page.clock.fastForward("00:04:00");
    await page.getByLabel("Kayıp güç").fill("30");

    await expect(page.getByLabel("Başladı")).toHaveValue("23:58");
    await expect(page.getByLabel("Dönecek")).toHaveValue("03:58");
    const pre = page.locator("#ariza-etkisi details pre");
    await expect(pre).toContainText("Başlangıç: 31 Aralık 2026 23:58");
    await expect(pre).toContainText("Beklenen dönüş: 1 Ocak 2027 03:58");
    await expect(pre).toContainText("1 Ocak 2027 00:02 itibarıyla:");
    await expect(pre).not.toContainText("Başlangıç: 1 Ocak 2027 00:02");
    await expect(pre).not.toContainText("01:02");

    await page.getByRole("button", { name: "Kendimiz", exact: true }).click();
    await expect(
        page.getByRole("status", { name: "Bildirim kararı" }),
    ).toHaveText(
        "Kurulu gücünüz 10 MW veya üzerindeyse arızayı hemen bildirin.",
    );
    await expect(page.locator("#yanit")).not.toContainText("01:02");

    // Clicking Örnek after midnight on 1 Jan 2027 must use 1 Jan 2027 and 2027 rules, not stale server day
    await page.getByRole("button", { name: "Örnek", exact: true }).click();
    await expect(
        page.getByLabel("Başlangıç günü").locator("option:checked"),
    ).toHaveText("bugün");
    await expect(page.locator("#ariza-etkisi")).toContainText(
        "Bugün, 1 Ocak 2027",
    );
    await expect(pre).toContainText("Başlangıç: 1 Ocak 2027 10:05");
    await expect(pre).toContainText("Beklenen dönüş: 1 Ocak 2027 14:05");
    await expect(
        page.getByRole("status", { name: "Bildirim kararı" }),
    ).toHaveText("DBP gerekip gerekmediğini kontrol edin.");
});

test("untouched live loss uses a placeholder across all sellers, avoids definite threshold verdict, and Örnek→Şimdi restores entered MW", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2027-01-01T13:45:00Z") }); // 2027-01-01 16:45 TRT
    await page.addInitScript(() => {
        let copied = "";
        const shared: { title: string; text: string }[] = [];
        (window as unknown as { __copied: () => string }).__copied = () =>
            copied;
        (
            window as unknown as { __shared: { title: string; text: string }[] }
        ).__shared = shared;
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: {
                writeText: (text: string) => {
                    copied = text;
                    return Promise.resolve();
                },
            },
        });
        Object.defineProperty(navigator, "share", {
            configurable: true,
            value: (payload: { title: string; text: string }) => {
                shared.push(payload);
                return Promise.resolve();
            },
        });
        const realMatchMedia = window.matchMedia.bind(window);
        window.matchMedia = (query: string) =>
            query === "(pointer: coarse)"
                ? { ...realMatchMedia(query), matches: true, media: query }
                : realMatchMedia(query);
    });
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(outageRipplePath);

    const mwInput = page.getByLabel("Kayıp güç");
    const pre = page.locator("#ariza-etkisi details pre");
    const headline = page.getByRole("status", { name: "Bildirim kararı" });
    const actionBtn = page
        .locator("#yanit")
        .getByRole("button", { name: /Mesajı (gönder|kopyala)/ });

    // Untouched live case across all 3 sellers: placeholder [MW yazın], never factual 10 MW
    for (const sellerName of [
        "Toplayıcı",
        "Kendimiz",
        "Görevli tedarik şirketi (lisanssız)",
    ]) {
        await page
            .getByRole("button", { name: sellerName, exact: true })
            .click();
        await expect(pre).toContainText("Kayıp güç: [MW yazın]");
        await expect(pre).not.toContainText("Kayıp güç: 10 MW");
        if (sellerName === "Kendimiz") {
            await expect(headline).toHaveText(
                "Kayıp gücü girin; DBP gerekip gerekmediğini kontrol edin.",
            );
            await expect(page.locator("#yanit")).not.toContainText(
                "eşiğinin altında",
            );
        }
        await actionBtn.click();
        const shared = await page.evaluate(
            () =>
                (
                    window as unknown as {
                        __shared: { title: string; text: string }[];
                    }
                ).__shared,
        );
        expect(shared.at(-1)!.text).toContain("Kayıp güç: [MW yazın]");
        expect(shared.at(-1)!.text).not.toContain("Kayıp güç: 10 MW");
    }

    // Switch to clipboard (non-coarse) for explicit 10 MW, explicit 30 MW, and Örnek → Şimdi restore
    await page.evaluate(() => {
        Object.defineProperty(navigator, "share", {
            configurable: true,
            value: undefined,
        });
    });
    await page.getByRole("button", { name: "Kendimiz", exact: true }).click();
    await mwInput.fill("10");
    await expect(pre).toContainText("Kayıp güç: 10 MW");
    await expect(page.locator("#yanit")).toContainText(
        "Tesis kaybı 30 MW eşiğinin altında.",
    );
    await actionBtn.click();
    expect(
        await page.evaluate(() =>
            (window as unknown as { __copied: () => string }).__copied(),
        ),
    ).toContain("Kayıp güç: 10 MW");

    await mwInput.fill("30");
    await expect(pre).toContainText("Kayıp güç: 30 MW");
    await expect(headline).toHaveText(
        "Dâhilî Bilgi Platformu'na (DBP) girin, son 17:45.",
    );

    // Örnek loads sample 10 MW without erasing the user's 30 MW; Şimdi restores 30 MW and live clocks
    await page.getByRole("button", { name: "Örnek", exact: true }).click();
    await expect(mwInput).toHaveValue("10");
    await expect(pre).toContainText("ÖRNEK");
    await expect(pre).toContainText("Kayıp güç: 10 MW");

    await page.getByRole("button", { name: "Şimdi", exact: true }).click();
    await expect(mwInput).toHaveValue("30");
    await expect(page.getByLabel("Başladı")).toHaveValue("16:45");
    await expect(page.getByLabel("Dönecek")).toHaveValue("20:45");
    await expect(headline).toHaveText(
        "Dâhilî Bilgi Platformu'na (DBP) girin, son 17:45.",
    );
    await expect(pre).not.toContainText("ÖRNEK");
    await expect(pre).toContainText("Kayıp güç: 30 MW");
    await actionBtn.click();
    const copiedAfterReturn = await page.evaluate(() =>
        (window as unknown as { __copied: () => string }).__copied(),
    );
    expect(copiedAfterReturn).toContain("Kayıp güç: 30 MW");
    expect(copiedAfterReturn).toContain("DBP girişi: son 17:45");
});

test("rejected loss blocks decision, preview, clipboard and native share across Örnek exits", async ({
    page,
}) => {
    await page.addInitScript(() => {
        let copied = "";
        const shared: { title: string; text: string }[] = [];
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: {
                writeText: (text: string) => {
                    copied = text;
                    return Promise.resolve();
                },
            },
        });
        Object.defineProperty(window, "__copied", {
            configurable: true,
            value: () => copied,
        });
        Object.defineProperty(window, "__shared", {
            configurable: true,
            value: shared,
        });
    });
    await page.clock.install({ time: new Date("2027-01-25T16:45:00+03:00") });
    await page.goto(outageRipplePath);

    const mwInput = page.getByLabel("Kayıp güç");
    const returnInput = page.getByLabel("Dönecek");
    const answer = page.locator("#yanit");
    const messageBody = page.locator("details pre").locator("..");
    const pre = page.locator("details pre");
    const copyBtn = page.getByRole("button", { name: "Mesajı kopyala" });

    // 1. Exact judge sequence: Kendimiz -> 30 -> 0 -> blur -> Örnek -> Dönecek 15:05
    await page.getByRole("button", { name: "Kendimiz", exact: true }).click();
    await mwInput.fill("30");
    await expect(pre).toContainText("Kayıp güç: 30 MW");
    await mwInput.fill("0");
    await mwInput.blur();
    await expect(mwInput).toHaveAttribute("aria-invalid", "true");
    await expect(answer).toHaveAttribute("data-stale", "true");
    await expect(messageBody).toHaveAttribute("data-stale", "true");
    await expect(copyBtn).toBeDisabled();
    await expect(pre).not.toContainText("Kayıp güç: 30 MW");

    await page.getByRole("button", { name: "Örnek", exact: true }).click();
    await expect(mwInput).toHaveValue("10");
    await expect(mwInput).toHaveAttribute("aria-invalid", "false");
    await expect(copyBtn).toBeEnabled();

    await returnInput.fill("15:05");
    await returnInput.blur();
    await expect(mwInput).toHaveValue("0");
    await expect(mwInput).toHaveAttribute("aria-invalid", "true");
    await expect(answer).toHaveAttribute("data-stale", "true");
    await expect(messageBody).toHaveAttribute("data-stale", "true");
    await expect(copyBtn).toBeDisabled();
    await expect(pre).not.toContainText("Kayıp güç: 30 MW");
    await expect(pre).not.toContainText("DBP girişi: son saat 11:05 geçti");
    expect(
        await page.evaluate(() =>
            (window as unknown as { __copied: () => string }).__copied(),
        ),
    ).toBe("");

    // 2. Exiting Örnek via Şimdi while invalid 0 is held also stays blocked until corrected
    await page.getByRole("button", { name: "Örnek", exact: true }).click();
    await page.getByRole("button", { name: "Şimdi", exact: true }).click();
    await expect(mwInput).toHaveValue("0");
    await expect(mwInput).toHaveAttribute("aria-invalid", "true");
    await expect(copyBtn).toBeDisabled();

    // 3. Same sequence on coarse pointer with native navigator.share
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.addInitScript(() => {
        const nativeMatchMedia = window.matchMedia.bind(window);
        window.matchMedia = (query: string) => {
            if (query === "(pointer: coarse)") {
                return {
                    matches: true,
                    media: query,
                    onchange: null,
                    addListener: () => {},
                    removeListener: () => {},
                    addEventListener: () => {},
                    removeEventListener: () => {},
                    dispatchEvent: () => false,
                } as MediaQueryList;
            }
            return nativeMatchMedia(query);
        };
        Object.defineProperty(navigator, "share", {
            configurable: true,
            value: (payload: { title: string; text: string }) => {
                (
                    window as unknown as {
                        __shared: { title: string; text: string }[];
                    }
                ).__shared.push(payload);
                return Promise.resolve();
            },
        });
    });
    await page.goto(outageRipplePath);
    const sendBtn = page.getByRole("button", { name: "Mesajı gönder" });
    await page.getByRole("button", { name: "Kendimiz", exact: true }).click();
    await mwInput.fill("30");
    await mwInput.fill("0");
    await mwInput.blur();
    await page.getByRole("button", { name: "Örnek", exact: true }).click();
    await returnInput.fill("15:05");
    await returnInput.blur();
    await expect(mwInput).toHaveValue("0");
    await expect(mwInput).toHaveAttribute("aria-invalid", "true");
    await expect(sendBtn).toBeDisabled();
    expect(
        await page.evaluate(
            () =>
                (
                    window as unknown as {
                        __shared: { title: string; text: string }[];
                    }
                ).__shared.length,
        ),
    ).toBe(0);

    // Correcting 0 -> 30 unblocks native share with 30 MW; clearing back to empty restores conditional mode
    await mwInput.fill("30");
    await expect(mwInput).toHaveAttribute("aria-invalid", "false");
    await expect(sendBtn).toBeEnabled();
    await sendBtn.click();
    const shared = await page.evaluate(
        () =>
            (
                window as unknown as {
                    __shared: { title: string; text: string }[];
                }
            ).__shared,
    );
    expect(shared.at(-1)!.text).toContain("Kayıp güç: 30 MW");
    await mwInput.fill("");
    await expect(mwInput).toHaveAttribute("aria-invalid", "false");
    await expect(sendBtn).toBeEnabled();
});
