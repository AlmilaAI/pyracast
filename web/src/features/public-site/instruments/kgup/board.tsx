"use client";

import { useState, useSyncExternalStore } from "react";
import { formatDay, shiftDay } from "@/lib/format/time";
import { ruleOnOrAfter, type MarketRuleBook } from "@/lib/market-rules";
import { CaseActions, useCaseFragment } from "../case-actions";
import { CaseChips } from "../case-chips";
import { ClockDigits } from "../clock-digits";
import { clock, deliveryHours, hourSpan } from "../gates";
import {
    dayMinutes,
    plants,
    showsSales,
    readView,
    resolveView,
    verdict,
    type Plant,
    type View,
} from "./schedule";
import { Timeline } from "./timeline";
import { Steps } from "./steps";

function subscribe(tick: () => void) {
    let timer: number;
    function refresh() {
        window.clearTimeout(timer);
        tick();
        timer = window.setTimeout(refresh, 60000 - (Date.now() % 60000));
    }
    refresh();
    document.addEventListener("visibilitychange", refresh);
    window.addEventListener("pageshow", refresh);
    return () => {
        window.clearTimeout(timer);
        document.removeEventListener("visibilitychange", refresh);
        window.removeEventListener("pageshow", refresh);
    };
}
const currentMinute = () => Math.floor(Date.now() / 60000);

const moments = [
    { id: 620, label: "10:20 · Arıza", hour: 11 },
    { id: 690, label: "11:30 · Bulut", hour: 13 },
    { id: 970 - dayMinutes, label: "16:10 · Yarın", hour: 12 },
];
const live = { mode: "live" } as const;

export function Board({
    initial,
    rules,
}: {
    initial: number;
    rules: MarketRuleBook;
}) {
    const fragment = useCaseFragment();
    const shared = readView(fragment);
    return (
        <Panel
            key={fragment?.toString()}
            rules={rules}
            initial={initial}
            shared={shared}
        />
    );
}

function Panel({
    shared,
    initial,
    rules,
}: {
    shared: ReturnType<typeof readView>;
    initial: number;
    rules: MarketRuleBook;
}) {
    const minute = useSyncExternalStore(
        subscribe,
        currentMinute,
        () => initial,
    );
    const now = new Date(minute * 60000);
    const [view, setView] = useState<View>(shared?.view ?? live);
    const [plant, setPlant] = useState<Plant>(shared?.plant ?? "licensed");
    const [showNight, setNight] = useState(false);
    const reading = resolveView(rules, now, view);
    if (!reading)
        return (
            <p>
                Bu tarihin piyasa saatleri doğrulanamadı.{" "}
                <button type="button" onClick={() => setView(live)}>
                    Şimdi
                </button>
            </p>
        );
    const {
        day,
        hour,
        at,
        today,
        tomorrow,
        automatic,
        delayed,
        frozen,
        sunny,
        plan,
        gates,
    } = reading;
    const { trade, update, next } = verdict(reading, plant);
    const sales = showsSales(plant);
    const night = showNight || !sunny.includes(hour);
    const delay = ruleOnOrAfter(rules, "market.dayAheadMaxDelay", today);
    const scenario = {
        mode: "example",
        day,
        hour,
        at,
        frozen,
        delayed,
    } as const;
    const date = formatDay("tr", at < 0 ? shiftDay(day, -1) : day);
    const delivery = formatDay("tr", day);
    const endTime = (end: number) =>
        (end < 0 && at >= 0
            ? "Önceki gün "
            : end >= 0 && at < 0
              ? "Ertesi gün "
              : "") + clock(end);
    const summary = [
        plants[plant] + " · " + date + " " + clock(at) + " TSİ",
        "Teslim · " + delivery + " " + hourSpan(hour),
        ...(delayed ? ["GÖP erteleme örneği"] : []),
        ...(sales
            ? [trade[0] + " · " + trade[1] + " · " + endTime(trade[2])]
            : []),
        update[0] +
            " · " +
            update[1] +
            (frozen ? "" : " · " + endTime(update[2])),
        next,
    ].join("\n");
    function pick(hour: number, frozen = false) {
        const selected = { day, hour, frozen };
        setView(
            view.mode === "live"
                ? { ...live, selected }
                : { ...view, ...selected },
        );
    }
    return (
        <>
            <div className="kgup-toolbar">
                <label className="kgup-control">
                    Santralim
                    <select
                        value={plant}
                        onChange={(event) =>
                            setPlant(event.target.value as Plant)
                        }
                    >
                        {Object.entries(plants).map(([id, label]) => (
                            <option key={id} value={id}>
                                {label}
                            </option>
                        ))}
                    </select>
                </label>
            </div>
            <div className="kgup-board">
                <div className="kgup-panel">
                    <div className="kgup-now">
                        <ClockDigits value={clock(at)} />
                        <button
                            className="kgup-control"
                            type="button"
                            aria-pressed={view.mode === "live"}
                            onClick={() => setView(live)}
                        >
                            Şimdi
                        </button>
                    </div>
                    <small>
                        {date} · TSİ{view.mode === "example" ? " · Örnek" : ""}
                    </small>
                    <div aria-live="polite" aria-atomic="true">
                        <noscript>
                            Lisanslı · Sayfa açıldığında {hourSpan(hour)}
                        </noscript>
                        {[...(sales ? [trade] : []), update].map(
                            ([label, status, end], index) => (
                                <div
                                    key={label}
                                    className="kgup-gate"
                                    data-plan={label === update[0]}
                                >
                                    <span>
                                        <b>
                                            {index === 0 && sales
                                                ? "Satış"
                                                : "Plan"}
                                        </b>
                                        <small>
                                            {plant === "distribution"
                                                ? "Tedarik şirketinizin planı"
                                                : label}
                                        </small>
                                    </span>
                                    <span>
                                        <b>{status}</b>
                                        <small>
                                            {label === update[0] &&
                                            plan.step === "frozen"
                                                ? "Talimat / kısıt"
                                                : endTime(end)}
                                        </small>
                                    </span>
                                </div>
                            ),
                        )}
                        <small className="kgup-delivering">
                            Teslim · {delivery} {hourSpan(hour)}
                        </small>
                        <p>{next}</p>
                    </div>
                    <CaseChips
                        className="kgup-tabs"
                        label="Teslim günü"
                        cases={[
                            { id: today, label: "Bugün" },
                            { id: tomorrow, label: "Yarın" },
                        ]}
                        selected={day}
                        onSelect={(day) => setView({ ...live, day })}
                    />
                    <label className="kgup-control">
                        {!automatic
                            ? "Teslim saati"
                            : plant === "distribution"
                              ? "İlk açık güneşli saat"
                              : "Düzeltebileceğiniz ilk güneşli saat"}
                        <select
                            value={hour}
                            onChange={(event) =>
                                pick(Number(event.target.value))
                            }
                        >
                            {deliveryHours.map((h) => (
                                <option key={h} value={h}>
                                    {hourSpan(h)}
                                </option>
                            ))}
                        </select>
                    </label>
                    <label className="kgup-control">
                        <input
                            type="checkbox"
                            disabled={at < gates.orders || plan.step === "shut"}
                            checked={frozen && plan.step === "frozen"}
                            onChange={(e) => pick(hour, e.target.checked)}
                        />
                        Bu saat için DGP talimatı veya kısıt var
                    </label>
                </div>
                <div>
                    <Timeline
                        reading={reading}
                        plant={plant}
                        night={night}
                        onHour={pick}
                        onTime={(at) => setView({ ...scenario, at })}
                    />
                    <div className="kgup-options">
                        <button
                            type="button"
                            className="kgup-control"
                            onClick={() => {
                                if (night && !sunny.includes(hour))
                                    pick(sunny[0]!);
                                setNight(!night);
                            }}
                        >
                            {night ? "Geceyi gizle" : "Geceyi göster"}
                        </button>
                        {delay && (
                            <label className="kgup-control">
                                <input
                                    type="checkbox"
                                    checked={delayed}
                                    onChange={(event) => {
                                        const eve = shiftDay(day, -1);
                                        setView({
                                            ...scenario,
                                            day:
                                                eve < delay.validFrom
                                                    ? shiftDay(
                                                          delay.validFrom,
                                                          1,
                                                      )
                                                    : day,
                                            delayed: event.target.checked,
                                            at: gates.plan - 1,
                                            frozen: false,
                                        });
                                    }}
                                />
                                GÖP +{delay.value} dk · 2027 örneği
                            </label>
                        )}
                    </div>
                    <small>
                        {delayed
                            ? "Kesin fiyat " +
                              clock(gates.results) +
                              " · KGÜP " +
                              clock(gates.plan)
                            : "Güneşli saatler Türkiye geneli için yaklaşık değerlerdir."}
                    </small>
                    <div className="kgup-presets">
                        {" "}
                        <CaseChips
                            label="Örnek anlar"
                            cases={moments}
                            selected={
                                view.mode === "example" &&
                                !delayed &&
                                !frozen &&
                                moments.some(
                                    (m) => m.id === at && m.hour === hour,
                                )
                                    ? at
                                    : NaN
                            }
                            onSelect={(id) => {
                                const moment = moments.find(
                                    (m) => m.id === id,
                                )!;
                                setView({
                                    mode: "example",
                                    day: id < 0 ? tomorrow : today,
                                    hour: moment.hour,
                                    at: id,
                                    delayed: false,
                                    frozen: false,
                                });
                            }}
                        />
                    </div>
                </div>
            </div>
            <Steps reading={reading} rules={rules} />
            <CaseActions
                fields={{
                    day,
                    hour,
                    at,
                    plant,
                    delayed: Number(delayed),
                    frozen: Number(frozen),
                }}
                title="KGÜP ve satış saatleri"
                summary={summary}
            />
        </>
    );
}
